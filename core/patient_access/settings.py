"""The pull's runtime settings: `JheSetting` rows under `patient_access.`, registered with the
settings registry so a bad value is refused when an operator saves it, and read by each job
attempt, so an operator's fix is picked up by the next attempt: what every pull needs at its
start (`read_patient_access_settings`), the S3 rows when a delivery to S3 is attempted
(`read_s3_settings`).

Two rows turn the storage backends on and off: `patient_access.jhe.enabled` (default on: every
install but a bucket-only one writes into JHE's own store) and `patient_access.s3.enabled`
(default off). The switches decide which backends a new pull gets (`enabled_backends`) and
nothing about a pull already started: it delivers to the backends it recorded. So the S3 rows
matter to every pull that delivers to S3, whatever the switch says by then, and to no other
pull. Every key has a default except the bucket.

A pull that cannot be delivered is not started: `backends_for_new_pull` refuses when no backend
is on, or when S3 is on and its rows cannot be read, before anyone signs in at a hospital.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from pydantic import SecretStr, ValidationError

from core.services.jhe_settings import SettingSpec, SettingValueType, get_setting
from patient_access.core.models import Delivery, Job, Participant, Source
from patient_access.core.settings import (
    DEFAULT_EXTENSION_BASE_URL,
    DEFAULT_LAYOUT,
    MAX_ATTACHMENT_SIZE,
    BundleSettings,
    DocumentCaps,
    PatientAccessSettings,
    S3Settings,
    SseMode,
)
from patient_access.core.vocab import BackendName
from patient_access.destinations.layout import LayoutError, TemplateLayout

PREFIX = "patient_access"
HOST_NAME = "jupyterhealth-exchange"  # recorded beside the engine in the bundle's provenance

_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_REGION = re.compile(r"^[a-z0-9-]{2,32}$")
_CAPS = DocumentCaps()
# A JheSetting int is a 32-bit column, so a row can only lower the total cap from its default.
_MAX_INT = 2**31 - 1


def _text(key: str) -> str | None:
    value = get_setting(f"{PREFIX}.{key}")
    return value.strip() or None if isinstance(value, str) else None


def _int(key: str, default: int) -> int:
    value = get_setting(f"{PREFIX}.{key}")
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _bool(key: str, default: bool) -> bool:
    value = get_setting(f"{PREFIX}.{key}")
    return value if isinstance(value, bool) else default


def enabled_backends() -> tuple[BackendName, ...]:
    """The backends turned on, in delivery order: JHE's own store first, then S3."""
    on = []
    if _bool("jhe.enabled", True):
        on.append(BackendName.JHE)
    if _bool("s3.enabled", False):
        on.append(BackendName.S3)
    return tuple(on)


def read_s3_settings() -> S3Settings:
    """The S3 rows as they stand now, whether or not S3 is switched on: for a delivery to S3.
    Raises ValueError (the bucket is not set, or a row holds a value its own check would
    refuse) or pydantic's ValidationError (a cross-key rule)."""
    bucket = _text("s3.bucket")
    if bucket is None:
        raise ValueError(f"{PREFIX}.s3.bucket is not set")
    encryption = _text("s3.encryption") or SseMode.S3.value
    try:
        _validate_encryption(encryption)
    except ValueError as e:
        raise ValueError(f"{PREFIX}.s3.encryption {e}") from None
    secret = _text("s3.secret_access_key")
    return S3Settings(
        bucket=bucket,
        endpoint_url=_text("s3.endpoint_url"),
        region=_text("s3.region"),
        access_key_id=_text("s3.access_key_id"),
        secret_access_key=SecretStr(secret) if secret else None,
        encryption=SseMode(encryption),
        kms_key_id=_text("s3.kms_key_id"),
        layout=_text("s3.layout") or DEFAULT_LAYOUT,
    )


def _s3_problem(error: ValidationError) -> str:
    """What is wrong with the S3 rows, by setting name: a rule across keys is the rows together.
    The rule's own text only, never a value (pydantic's full message quotes its input)."""
    problems = (
        (".".join(str(part) for part in e["loc"]), e["msg"].removeprefix("Value error, ")) for e in error.errors()
    )
    return "; ".join(
        f"{PREFIX}.s3.{field}: {rule}" if field else f"the {PREFIX}.s3 settings cannot be used together: {rule}"
        for field, rule in problems
    )


def backends_for_new_pull() -> tuple[BackendName, ...]:
    """The backends a pull started now gets: `enabled_backends()`, once it is known that the
    pull could be delivered as far as the settings rows say. Raises ValueError naming the
    setting when no backend is on, or when S3 is on and its rows cannot be read: a pull
    started then would sign in at the hospital and download the whole record before its
    delivery failed. Reads the rows only; whether the bucket takes a write is for
    `patient_access_check`."""
    backends = enabled_backends()
    if not backends:
        raise ValueError(f"no storage backend is enabled: set {PREFIX}.jhe.enabled or {PREFIX}.s3.enabled")
    if BackendName.S3 in backends:
        try:
            read_s3_settings()
        except ValidationError as e:
            raise ValueError(_s3_problem(e)) from None
    return backends


def read_patient_access_settings() -> PatientAccessSettings:
    """The snapshot a worker reads at the start of an attempt: what every pull needs. Not the
    switches and not the S3 rows, so neither can stall a pull they do not concern. Raises
    pydantic's ValidationError for a value a pull cannot run with."""
    return PatientAccessSettings(
        documents=DocumentCaps(
            max_count=_int("documents.max_count", _CAPS.max_count),
            max_bytes_each=_int("documents.max_bytes_each", _CAPS.max_bytes_each),
            max_total_bytes=_int("documents.max_total_bytes", _CAPS.max_total_bytes),
        ),
        bundle=BundleSettings(
            extension_base_url=_text("fhir.extension_base_url") or DEFAULT_EXTENSION_BASE_URL,
            host_name=HOST_NAME,
            host_version=settings.JHE_VERSION,
        ),
    )


# --- validation at save time -----------------------------------------------------------------


def _fixture_job() -> Job:
    """A pull with every field the layout may name, for dry-rendering a template."""
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    return Job(
        id="0123456789abcdef0123456789abcdef",
        participant=Participant(
            patient_id=40001,
            data_source_id=3,
            fhir_source_id=7,
            fhir_source_uri="https://jupyterhealth.org/fhir/fhir-source/7",
            study_ids=(1,),
        ),
        source=Source(
            vendor="Epic Production",
            iss="https://fhir.example.org/api/FHIR/R4",
            endpoint_id="1",
            brand_id="1",
            brand_name="Example Health",
            facility_id="1",
            facility_name="Example Clinic",
            ehr_patient_id="eXAMPLE",
            scopes_requested=(),
            scopes_granted=(),
        ),
        deliveries=[Delivery(backend=BackendName.S3)],
        created_at=now,
        token_expires_at=now + timedelta(hours=1),
    )


def validate_layout(value: Any) -> None:
    if not isinstance(value, str):
        raise ValueError("must be text")
    try:
        TemplateLayout(value).render(_fixture_job())
    except LayoutError as e:
        raise ValueError(str(e)) from None


def _validate_bucket(value: Any) -> None:
    if not isinstance(value, str) or not _BUCKET.match(value):
        raise ValueError("must be an S3 bucket name: 3-63 lowercase letters, digits, dots and hyphens")


def _validate_optional_url(value: Any) -> None:
    """The bundles (PHI) and signed requests go to this endpoint: https, except in development
    (DEBUG) where the local store is plain http."""
    scheme = r"https?" if settings.DEBUG else r"https"
    if value and not (isinstance(value, str) and re.match(rf"^{scheme}://[^\s/]+", value)):
        raise ValueError(
            "must be an https URL, or empty for AWS itself" + ("" if settings.DEBUG else " (http only in development)")
        )


def _validate_region(value: Any) -> None:
    if value and not (isinstance(value, str) and _REGION.match(value)):
        raise ValueError("must be a region name such as us-east-1, or empty")


def _validate_encryption(value: Any) -> None:
    if value not in {m.value for m in SseMode}:
        raise ValueError(f"must be one of {', '.join(m.value for m in SseMode)}")


def _validate_count(value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("must be a whole number of 0 or more")


def _validate_document_size(value: Any) -> None:
    _validate_count(value)
    if value > MAX_ATTACHMENT_SIZE:
        raise ValueError(f"must be at most {MAX_ATTACHMENT_SIZE} (FHIR R4 sizes are 32-bit)")


def _validate_extension_base_url(value: Any) -> None:
    try:
        BundleSettings(extension_base_url=value)
    except ValidationError:
        raise ValueError("must be an absolute https URL ending in /") from None


_STRING, _INT, _BOOL = SettingValueType.STRING, SettingValueType.INT, SettingValueType.BOOL
_UPA = "USCDI Patient Access"

SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key=f"{PREFIX}.jhe.enabled",
        value_type=_BOOL,
        help_text=f"{_UPA}: deliver every pull into JHE's own FHIR store, under the patient's FhirSource. On unless set.",
        example="true",
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.enabled",
        value_type=_BOOL,
        help_text=f"{_UPA}: deliver every pull to the S3 bucket as one FHIR document Bundle. Off unless set.",
        example="false",
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.bucket",
        value_type=_STRING,
        help_text=f"{_UPA}: the S3 bucket pulls are delivered to (one per deployment). Needed when S3 is on.",
        example="study-ehr-pulls",
        validator=_validate_bucket,
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.endpoint_url",
        value_type=_STRING,
        help_text=f"{_UPA}: an S3-compatible endpoint; leave empty for AWS itself.",
        example="https://s3.example.org",
        validator=_validate_optional_url,
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.region",
        value_type=_STRING,
        help_text=f"{_UPA}: the bucket's region; leave empty for the default.",
        example="us-east-1",
        validator=_validate_region,
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.access_key_id",
        value_type=_STRING,
        help_text=f"{_UPA}: access key id; leave both keys empty to use the machine's IAM role.",
        example="AKIAEXAMPLE",
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.secret_access_key",
        value_type=_STRING,
        help_text=f"{_UPA}: secret access key; leave both keys empty to use the machine's IAM role.",
        example="(secret)",
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.encryption",
        value_type=_STRING,
        help_text=(
            f"{_UPA}: server-side encryption requested for every object: AES256, aws:kms, or bucket-default "
            "(no header; the bucket's own default encryption applies). Use bucket-default only with a bucket "
            "that encrypts by default (every AWS bucket does): on an S3-compatible store without default "
            "encryption it stores the bundles unencrypted."
        ),
        example="AES256",
        validator=_validate_encryption,
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.kms_key_id",
        value_type=_STRING,
        help_text=f"{_UPA}: the KMS key for aws:kms encryption; leave empty for the bucket's default key.",
        example="arn:aws:kms:us-east-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab",
    ),
    SettingSpec(
        key=f"{PREFIX}.s3.layout",
        value_type=_STRING,
        help_text=(
            f"{_UPA}: the object key's prefix, as a template; JHE appends the pull's start time and job id, "
            "then bundle.json, so no two pulls share a key. Fields, and no others: {attrs.patient_id}, "
            "{attrs.data_source_id}, {attrs.fhir_source_id}, {attrs.fhir_source_uri}, {participant.ref}, "
            "{participant.provider}, {source.id}, {source.vendor}, {source.brand_id}, {source.brand_name}, "
            "{source.facility_id}. The hospital's own patient id is not available: keys are written to "
            "access logs. Empty: the default."
        ),
        example=DEFAULT_LAYOUT,
        validator=validate_layout,
    ),
    SettingSpec(
        key=f"{PREFIX}.documents.max_count",
        value_type=_INT,
        help_text=f"{_UPA}: the most documents one pull downloads.",
        example=str(_CAPS.max_count),
        validator=_validate_count,
    ),
    SettingSpec(
        key=f"{PREFIX}.documents.max_bytes_each",
        value_type=_INT,
        help_text=(
            f"{_UPA}: the largest single document downloaded, in bytes; at most {MAX_ATTACHMENT_SIZE} "
            "(FHIR R4 sizes are 32-bit)."
        ),
        example=str(_CAPS.max_bytes_each),
        validator=_validate_document_size,
    ),
    SettingSpec(
        key=f"{PREFIX}.documents.max_total_bytes",
        value_type=_INT,
        help_text=(
            f"{_UPA}: the most document bytes one pull downloads. The default, {_CAPS.max_total_bytes} "
            f"(20 GiB), is more than a row can hold ({_MAX_INT}), so a row can only lower it."
        ),
        example=str(_MAX_INT),
        validator=_validate_count,
    ),
    SettingSpec(
        key=f"{PREFIX}.fhir.extension_base_url",
        value_type=_STRING,
        help_text=(
            f"{_UPA}: the namespace of the delivered bundle's custom FHIR extensions (provenance and fetch "
            "outcomes). A site that publishes its own profiles sets its own."
        ),
        example=DEFAULT_EXTENSION_BASE_URL,
        validator=_validate_extension_base_url,
    ),
)
