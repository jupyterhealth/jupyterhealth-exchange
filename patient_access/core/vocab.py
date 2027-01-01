"""Fixed vocabularies shared by the models and the modules that act on them.

They live here, importing nothing, so `models` can type its fields with them without importing
the modules that use the models (`source_settings`, `puller`).
"""

from __future__ import annotations

from enum import StrEnum


class AuthMethodName(StrEnum):
    """How this client authenticates at the token endpoint. Recorded on every pull, and on its
    connection, so a refresh authenticates the way the launch did."""

    PUBLIC = "public"
    CLIENT_SECRET_BASIC = "client_secret_basic"
    CLIENT_SECRET_POST = "client_secret_post"
    PRIVATE_KEY_JWT = "private_key_jwt"


class ScopeVersion(StrEnum):
    V1 = "v1"  # patient/X.read
    V2 = "v2"  # patient/X.rs


class FailureKind(StrEnum):
    """What a failed job asks of the patient. Decides the patient-facing copy (JHE maps each kind
    to its own words) and whether anything will happen without them."""

    RETRY_LATER = "retry_later"  # ours or the hospital's side was unavailable; retried automatically
    RECONNECT = "reconnect"  # the hospital's authorization ended or was refused; sign in again
    CONTACT_STUDY = "contact_study"  # retries are exhausted, or the service cannot proceed
    CONSENT_WITHDRAWN = "consent_withdrawn"  # the patient withdrew consent; nothing to do


class FailureCause(StrEnum):
    """Why a pull, or one delivery of it, failed: for the operator. Separate from `FailureKind`,
    which picks the patient's wording. A fixed list, so an operator can filter on it."""

    HOSPITAL = "hospital"  # discovery or the fetch failed; the hospital stopped answering
    AUTHORIZATION = "authorization"  # the token expired or was refused before the fetch finished
    STORAGE_BACKEND = "storage_backend"  # S3 or JHE's store could not be written after its retries
    CONFIGURATION = "configuration"  # no backend enabled, no bucket, a vendor row changed mid-pull, a bad layout
    JHE = "jhe"  # a bug or a crash in JHE itself; the crash cap ended the job
    CONSENT_WITHDRAWN = "consent_withdrawn"  # the patient stopped sharing before delivery


class BackendName(StrEnum):
    """The storage backends a pull can be delivered to. A job records the ones enabled when it
    was created, in delivery order."""

    JHE = "jhe"
    S3 = "s3"


class Keep(StrEnum):
    """Which resources of an answer a query row keeps, when not all of them."""

    CCDA = "ccda"  # DocumentReferences for a C-CDA


class TypeChoice(StrEnum):
    """Where the patient chooses which record types to share.

    HOST: JHE shows its own checklist and narrows the requested scopes to the ticked types.
    EHR: the vendor's authorization screen asks per type itself, from the app registration, and
    ignores the narrowing (Epic, observed 2026-11-04: every registered category is listed, ticked,
    whatever the request asked for). JHE should not ask twice: it requests every type and the
    patient's choice shows up as scopes the EHR did not grant.
    """

    HOST = "host"
    EHR = "ehr"
