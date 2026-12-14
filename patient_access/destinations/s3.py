"""The S3 destination: the rendered bundle stored as one object in the deployment's bucket.

`S3Sink` puts a byte stream in the bucket. `S3Backend` is the storage backend the pipeline
drives: it renders the pull as a document Bundle and hands the stream to the sink.

The client is built per delivery from the settings snapshot (credentials are runtime settings,
so it cannot be built at boot), through a `client_factory` tests replace. The key comes from the
layout template in the same snapshot. The stream's SHA-256 goes into the receipt: S3's own
checksum of a multipart object is a checksum of part checksums, so ours is the integrity record
a reader verifies.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime

from botocore.exceptions import BotoCoreError, ClientError

from patient_access.core.interfaces import DeliveryFailed, DeliveryProgress, SpoolHandle
from patient_access.core.models import Delivery, Job, PendingUpload, S3Receipt
from patient_access.core.settings import BundleSettings, S3Settings, SseMode
from patient_access.core.vocab import BackendName, FailureCause
from patient_access.formatters import render_bundle
from patient_access.formatters.stream import Digest

from .layout import LayoutError, TemplateLayout
from .multipart import DEFAULT_PART, MultipartUploader, S3Client, TooManyParts

FHIR_JSON = "application/fhir+json"
NO_SUCH_UPLOAD = "NoSuchUpload"

log = logging.getLogger(__name__)

ClientFactory = Callable[[S3Settings], S3Client]


def boto3_client(settings: S3Settings) -> S3Client:
    """The default factory. No keys: boto3's default chain (the compute's IAM role on AWS).
    Path-style addressing for a custom endpoint (MinIO, Silo); AWS itself prefers virtual-hosted."""
    import boto3
    from botocore.config import Config

    client: S3Client = boto3.client(
        "s3",
        endpoint_url=settings.endpoint_url,
        region_name=settings.region,
        aws_access_key_id=settings.access_key_id,
        aws_secret_access_key=settings.secret_access_key.get_secret_value() if settings.secret_access_key else None,
        config=Config(
            s3={"addressing_style": "path" if settings.endpoint_url else "auto"},
            retries={"max_attempts": 5, "mode": "standard"},
        ),
    )
    return client


def client_error_name(e: ClientError) -> str:
    """What the store answered, for the operator: the exception's type and S3's error code
    (`AccessDenied`, `NoSuchBucket`, a MinIO `XMinioStorageFull`). The code is one of a fixed
    vocabulary; the message beside it, which can name the key, stays out."""
    error = e.response.get("Error") or {}
    code = error.get("Code")
    return f"ClientError {code}" if isinstance(code, str) and code else "ClientError"


def sse_arguments(settings: S3Settings) -> Mapping[str, str]:
    if settings.encryption is SseMode.BUCKET_DEFAULT:
        return {}
    args = {"ServerSideEncryption": settings.encryption.value}
    if settings.encryption is SseMode.KMS and settings.kms_key_id:
        args["SSEKMSKeyId"] = settings.kms_key_id
    return args


class S3Sink:
    def __init__(self, client_factory: ClientFactory = boto3_client, part_size: int = DEFAULT_PART) -> None:
        self.client_factory = client_factory
        self.part_size = part_size

    def put(self, job: Job, chunks: Iterable[bytes], settings: S3Settings, progress: DeliveryProgress) -> S3Receipt:
        key = TemplateLayout(settings.layout).render(job)
        uploader = MultipartUploader(
            self.client_factory(settings),
            bucket=settings.bucket,
            key=key,
            content_type=FHIR_JSON,
            sse=sse_arguments(settings),
            part_size=self.part_size,
        )
        upload = PendingUpload(bucket=settings.bucket, key=key, upload_id=uploader.start())
        digest = Digest(chunks)
        try:
            # Recorded first, inside the try: if recording fails, the upload is still aborted.
            progress.started(upload)
            parts = uploader.upload(digest)
            etag, version = uploader.complete()
        except BaseException:
            # The original error is what the caller sees. An abort that fails is logged and the
            # upload stays recorded on the job, so the next attempt aborts it; only an abort
            # that succeeded clears the record.
            try:
                uploader.abort()
            except Exception as abort_error:  # noqa: BLE001 - must not replace the original error
                log.warning("abort of an upload failed (%s); left for the next attempt", type(abort_error).__name__)
            else:
                try:
                    progress.ended(upload)
                except Exception as record_error:  # noqa: BLE001 - likewise; the record stays, harmlessly
                    log.warning(
                        "an aborted upload stays recorded (%s); the next attempt aborts it again",
                        type(record_error).__name__,
                    )
            raise
        progress.ended(upload)
        return S3Receipt(
            bucket=settings.bucket,
            key=key,
            etag=etag.strip('"'),
            version_id=version,
            bytes=digest.size,
            sha256=digest.sha256,
            parts=parts,
        )

    def abort(self, upload: PendingUpload, settings: S3Settings) -> None:
        client = self.client_factory(settings)
        try:
            client.abort_multipart_upload(Bucket=upload.bucket, Key=upload.key, UploadId=upload.upload_id)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != NO_SUCH_UPLOAD:  # already gone is the goal
                raise


class S3Backend:
    """The pull as one document Bundle in the bucket. Built per attempt from that attempt's
    settings. What a delivery failure is (the bucket refused us; a layout that cannot be
    rendered) is said with a `FailureCause`; the pipeline retries either kind."""

    name = BackendName.S3

    def __init__(
        self,
        settings: S3Settings,
        bundle: BundleSettings,
        clock: Callable[[], datetime],
        sink: S3Sink | None = None,
    ) -> None:
        self.settings = settings
        self.bundle = bundle
        self.clock = clock
        self.sink = sink or S3Sink()

    def deliver(self, job: Job, spool: SpoolHandle, progress: DeliveryProgress) -> S3Receipt:
        try:
            chunks = render_bundle(job, spool, self.bundle, self.clock())
            return self.sink.put(job, chunks, self.settings, progress)
        except LayoutError as e:
            raise DeliveryFailed(FailureCause.CONFIGURATION, type(e).__name__) from e
        except ClientError as e:
            raise DeliveryFailed(FailureCause.STORAGE_BACKEND, client_error_name(e)) from e
        except (BotoCoreError, TooManyParts, OSError) as e:
            raise DeliveryFailed(FailureCause.STORAGE_BACKEND, type(e).__name__) from e

    def clean_up(self, delivery: Delivery) -> None:
        """Abort every upload an earlier attempt left open; the ones that cannot be aborted now
        stay recorded for the next attempt (the bucket's lifecycle rule is the backstop)."""
        left: list[PendingUpload] = []
        for upload in delivery.pending_uploads:
            try:
                self.sink.abort(upload, self.settings)
            except Exception as e:  # noqa: BLE001 - best effort; kept for the next attempt
                log.warning("could not abort an earlier upload: %s", type(e).__name__)
                left.append(upload)
        delivery.pending_uploads = left
