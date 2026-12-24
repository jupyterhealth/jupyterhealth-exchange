"""Runtime settings the engine reads: the document caps, the S3 destination, the bundle's labels.

The engine never reads a settings store itself. JHE reads its `JheSetting` rows once at the start
of an attempt and hands the values in, so a bad value fails the attempt in its first second and
the next attempt picks up a fix.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator

from .models import Value
from .vocab import BackendName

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
    max_seconds_each: float = Field(default=600.0, gt=0)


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
    """The snapshot a worker reads at the start of an attempt: which backends are on, and what
    each needs. JHE assembles it from its `JheSetting` rows."""

    backends: tuple[BackendName, ...]  # enabled, in delivery order; at least one
    documents: DocumentCaps = DocumentCaps()
    bundle: BundleSettings = BundleSettings()
    s3: S3Settings | None = None  # required when S3 is among the backends

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if not self.backends:
            raise ValueError("no storage backend is enabled")
        if len(set(self.backends)) != len(self.backends):
            raise ValueError("a backend is listed twice")
        if BackendName.S3 in self.backends and self.s3 is None:
            raise ValueError("the S3 backend is enabled but has no settings")
        return self
