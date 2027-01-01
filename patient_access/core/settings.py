"""Runtime settings the engine reads: the document caps, the S3 destination, the bundle's labels.

The engine never reads a settings store itself. JHE reads its `JheSetting` rows and hands the
values in: what every pull needs at the start of an attempt, a backend's own settings when a
delivery to it is attempted. A bad value fails that attempt, and the next one picks up a fix.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator

from .models import Value

DEFAULT_LAYOUT = "{attrs.patient_id}/{attrs.fhir_source_id}"  # the prefix; the pull's own part is appended
DEFAULT_EXTENSION_BASE_URL = "https://jupyterhealth.org/fhir/StructureDefinition/"

KiB = 1024
MiB = 1024 * KiB
GiB = 1024 * MiB

MAX_ATTACHMENT_SIZE = 2**31 - 1
"""FHIR R4's `Attachment.size` is an unsignedInt and a `valueInteger` is 32-bit signed: one
document may be at most this many bytes, or a bundle carrying it is not valid R4."""


class SseMode(StrEnum):
    """Server-side encryption requested on every object."""

    S3 = "AES256"
    KMS = "aws:kms"
    # No header: the bucket's own default encryption applies (on AWS every bucket encrypts with
    # at least SSE-S3). For S3-compatible stores that refuse an explicit header without a KMS, like
    # the local dev store.
    BUCKET_DEFAULT = "bucket-default"


class S3Settings(Value):
    bucket: str = Field(min_length=3, max_length=63)
    endpoint_url: str | None = None  # an S3-compatible store; None for AWS itself
    region: str | None = None
    # Both None: boto3's default chain (the compute's IAM role on AWS).
    access_key_id: str | None = None
    secret_access_key: SecretStr | None = None
    encryption: SseMode = SseMode.S3
    kms_key_id: str | None = None
    layout: str = DEFAULT_LAYOUT

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.kms_key_id and self.encryption is not SseMode.KMS:
            raise ValueError("a KMS key id needs encryption aws:kms")
        if (self.access_key_id is None) != (self.secret_access_key is None):
            raise ValueError("set both the access key id and the secret access key, or neither")
        return self


class DocumentCaps(Value):
    """How much document content a pull may carry. Set very high by default: a site that stores
    documents wants all of them, and the streaming write keeps memory flat at any size."""

    max_count: int = Field(default=10_000, ge=0)
    max_bytes_each: int = Field(default=MAX_ATTACHMENT_SIZE, ge=0, le=MAX_ATTACHMENT_SIZE)
    max_total_bytes: int = Field(default=20 * GiB, ge=0)
    # A server that answers with a FHIR Binary JSON instead of raw bytes is parsed in memory, so
    # that path has its own, lower cap.
    max_binary_json_bytes: int = Field(default=16 * MiB, ge=0)
    # One document's download may take at most this long, however slowly the server sends it
    # (a read timeout alone never ends a server that drips a byte at a time).
    max_seconds_each: float = Field(default=6000.0, gt=0)  # 10x for slow EHRs; temporary


class BundleSettings(Value):
    """How the delivered document Bundle is labelled."""

    # The namespace of the bundle's custom extensions; a site that publishes its own profiles
    # sets its own.
    extension_base_url: str = DEFAULT_EXTENSION_BASE_URL
    # The delivering application, recorded beside this engine in the bundle's provenance.
    host_name: str | None = None
    host_version: str | None = None

    @field_validator("extension_base_url")
    @classmethod
    def _base_url(cls, v: str) -> str:
        if not v.startswith("https://") or not v.endswith("/"):
            raise ValueError("must be an absolute https URL ending in /")
        return v


class PatientAccessSettings(Value):
    """The snapshot a worker reads at the start of an attempt: what every pull needs, whichever
    backends it delivers to. JHE assembles it from its `JheSetting` rows.

    Which backends are on is not here: a job records its backends when it is created, and the
    switches only decide what a new job gets. A backend's own settings (`S3Settings`) are not
    here either: they are read when a delivery to that backend is attempted, so settings one
    backend cannot use fail that backend's deliveries and nothing else."""

    documents: DocumentCaps = DocumentCaps()
    bundle: BundleSettings = BundleSettings()
