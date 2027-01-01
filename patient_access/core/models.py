"""The values the engine speaks. JHE translates its own rows into these at the edge.

Two kinds of model, chosen deliberately:

- **Values** (frozen): what a pull is for and where it comes from (`Participant`, `Selection`,
  `Source`, `AuthAttempt`, `TokenResponse`, document records). Built once, never changed; a
  different value is a new instance.
- **Progress records** (mutable): `Job` and the outcomes on it. The fetch reports progress as it
  goes and the job is saved after every step so a worker that dies leaves an honest row; a
  mutable record saved in place is the simplest faithful model of that.

FHIR resources themselves stay JSON objects (`JsonObject`): validating every resource against a
FHIR model would be slow and would reject vendor quirks we must pass through untouched.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from .vocab import AuthMethodName, BackendName, FailureCause, FailureKind, ScopeVersion, TypeChoice

JobId = str
JsonObject = dict[str, Any]
"""A FHIR resource or other JSON object, passed through as parsed (the one deliberate dict)."""


class Value(BaseModel):
    """Base for immutable values."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Record(BaseModel):
    """Base for mutable progress records. Assignments are validated, so a wrong value is caught
    where it is written, not when the row is next loaded."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


# --- who and where ---------------------------------------------------------------------------


PARTICIPANT_PROVIDER = "jhe_patient_token"
"""How JHE established who the participant is, recorded in the bundle's provenance: the patient's
own bearer token. One value, since JHE has one way of knowing."""


class Participant(Value):
    """Who a pull is for, in JHE's terms: the patient, the data source the pull is for, and the
    FhirSource the records are recorded under. `study_ids` are the studies the patient consented
    this data source to when the pull was created. The bundle's provenance and a storage
    backend's key layout read these by name (`fields`)."""

    patient_id: int
    data_source_id: int
    fhir_source_id: int
    fhir_source_uri: str
    study_ids: tuple[int, ...] = ()

    @property
    def ref(self) -> str:
        """JHE's stable identifier for the person: the Patient pk, as the bundle records it."""
        return str(self.patient_id)

    def fields(self) -> dict[str, int | str | tuple[int, ...]]:
        """The fields by name, in declaration order: what the bundle and a key layout read."""
        return {
            "patient_id": self.patient_id,
            "data_source_id": self.data_source_id,
            "fhir_source_id": self.fhir_source_id,
            "fhir_source_uri": self.fhir_source_uri,
            "study_ids": self.study_ids,
        }


class Endpoint(Value):
    """A FHIR server a brand connects through (the SMART `iss`). `vendor` is JHE's name for the
    vendor row the endpoint belongs to."""

    id: str
    iss: str
    vendor: str
    fhir_version: str | None = None


class Brand(Value):
    """The patient-recognisable organisation (a User-access Brands `Organization`)."""

    id: str
    name: str
    endpoint: Endpoint
    npi: str | None = None


class Facility(Value):
    """A care location under a brand: what the patient searches by."""

    id: str
    name: str
    address: str
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None


class Selection(Value):
    """What the patient picked: a brand, at a facility when it has any. `id` is opaque to the engine."""

    id: str
    brand: Brand
    facility: Facility | None = None

    @property
    def endpoint(self) -> Endpoint:
        return self.brand.endpoint

    @property
    def name(self) -> str:
        return self.facility.name if self.facility else self.brand.name


# --- phase 3: upstream OAuth -------------------------------------------------------------------


class AuthAttempt(Value):
    """Server-side state across the EHR redirect. The selection is stored as a value so a
    directory re-import between launch and callback cannot strand the attempt.

    `callback_cookie_sha256` is the SHA-256 of the cookie the launch set in the patient's
    browser; the callback acts only for a browser that presents it. The cookie's value itself is
    never stored. The FhirSource does not exist yet at launch, so the attempt names the patient
    and the data source only."""

    state: str
    code_verifier: SecretStr
    patient_id: int
    data_source_id: int
    callback_cookie_sha256: str
    selection: Selection
    scopes: tuple[str, ...]
    scopes_declined: tuple[str, ...] = ()
    redirect_uri: str
    token_endpoint: str
    created_at: datetime
    expires_at: datetime
    scope_version: ScopeVersion
    pkce_advertised: bool = True
    type_choice: TypeChoice = TypeChoice.HOST
    # How the launch chose to authenticate at the token endpoint; the exchange does the same.
    auth_method: AuthMethodName = AuthMethodName.PUBLIC
    key_id: str | None = None  # private_key_jwt: the kid of the key that signs


class TokenResponse(Value):
    access_token: SecretStr
    expires_at: datetime
    scopes_granted: tuple[str, ...]
    patient: str
    refresh_token: SecretStr | None = None  # when the EHR issued one (offline access)


class RenewedToken(Value):
    """A refresh grant's answer. `refresh_token` is set when the EHR rotated it (Epic may; Oracle
    Health does not), and the old one is then spent."""

    access_token: SecretStr
    expires_at: datetime
    refresh_token: SecretStr | None = None


# --- the job ---------------------------------------------------------------------------------


class JobStatus(StrEnum):
    QUEUED = "queued"
    FETCHING = "fetching"
    FETCHED = "fetched"
    DELIVERING = "delivering"
    RETRYING = "retrying"  # a delivery failed and will be retried from the working directory
    DONE = "done"
    FAILED = "failed"  # nothing more will happen; working directory deleted

    @property
    def terminal(self) -> bool:
        return self in (JobStatus.DONE, JobStatus.FAILED)


TERMINAL_STATUSES: frozenset[JobStatus] = frozenset(s for s in JobStatus if s.terminal)


class OutcomeStatus(StrEnum):
    PENDING = "pending"
    OK = "ok"
    ERROR = "error"
    SKIPPED = "skipped"
    NOT_REQUESTED = "not_requested"  # the patient left the type unchecked
    NOT_GRANTED = "not_granted"  # requested; the EHR withheld the scope

    @property
    def withheld(self) -> bool:
        return self in (OutcomeStatus.NOT_REQUESTED, OutcomeStatus.NOT_GRANTED)

    @property
    def settled(self) -> bool:
        return self in (OutcomeStatus.OK, OutcomeStatus.SKIPPED) or self.withheld


class Source(Value):
    """Where the data comes from, fixed when the token arrives. Carries the endpoint's fields as
    values so the worker can look settings up again without a directory row that may be gone."""

    vendor: str
    iss: str
    endpoint_id: str
    fhir_version: str | None = None
    brand_id: str
    brand_name: str
    brand_npi: str | None = None
    facility_id: str | None = None
    facility_name: str | None = None
    # The hospital's own id for the patient. Held while the pull runs; erased when it ends.
    ehr_patient_id: str | None
    scopes_requested: tuple[str, ...]
    scopes_granted: tuple[str, ...]
    scopes_declined: tuple[str, ...] = ()
    auth_method: AuthMethodName = AuthMethodName.PUBLIC
    key_id: str | None = None  # private_key_jwt: the kid the launch signed with
    pkce_advertised: bool = True  # whether discovery listed S256 (we send PKCE regardless)
    type_choice: TypeChoice = TypeChoice.HOST  # who chose the record types: our checklist or the EHR

    @classmethod
    def of(cls, attempt: AuthAttempt, token: TokenResponse) -> Source:
        endpoint = attempt.selection.endpoint
        return cls(
            vendor=endpoint.vendor,
            iss=endpoint.iss,
            endpoint_id=endpoint.id,
            fhir_version=endpoint.fhir_version,
            brand_id=attempt.selection.brand.id,
            brand_name=attempt.selection.brand.name,
            brand_npi=attempt.selection.brand.npi,
            facility_id=attempt.selection.facility.id if attempt.selection.facility else None,
            facility_name=attempt.selection.facility.name if attempt.selection.facility else None,
            ehr_patient_id=token.patient,
            scopes_requested=attempt.scopes,
            scopes_granted=token.scopes_granted,
            scopes_declined=attempt.scopes_declined,
            auth_method=attempt.auth_method,
            key_id=attempt.key_id,
            pkce_advertised=attempt.pkce_advertised,
            type_choice=attempt.type_choice,
        )

    @property
    def endpoint(self) -> Endpoint:
        return Endpoint(id=self.endpoint_id, iss=self.iss, vendor=self.vendor, fhir_version=self.fhir_version)

    @property
    def id(self) -> str:
        """A stable, path-safe identifier for the health system: the brand's NPI when known,
        else the vendor plus a hash of the FHIR base URL."""
        if self.brand_npi:
            return f"npi-{self.brand_npi}"
        digest = hashlib.sha256(self.iss.rstrip("/").encode()).hexdigest()[:12]
        return f"{self.vendor}-{digest}"


class TypeOutcome(Record):
    """Phase 4's result for one row of the vendor's query table. Every row appears, so the
    receipt says what was withheld as well as what was fetched.

    `error` is always fixed text of ours: an HTTP status, an exception's type, a reason code.
    What the server itself said about a failure is kept in the working directory
    (`SpoolHandle.put_server_text`), never on this record, which is stored in JHE's database."""

    label: str
    resource_type: str
    query: str
    status: OutcomeStatus = OutcomeStatus.PENDING
    count: int = 0
    pages: int = 0
    bytes: int = 0
    error: str | None = None
    capped: bool = False
    seconds: float = 0.0
    note: str | None = None  # a fixed remark on an ok outcome

    def reset(self) -> None:
        self.status, self.count, self.pages, self.bytes = OutcomeStatus.PENDING, 0, 0, 0
        self.error, self.capped, self.seconds, self.note = None, False, 0.0, None


# --- documents -------------------------------------------------------------------------------


class DocumentSource(StrEnum):
    """Where a candidate document was found."""

    DOCUMENT_REFERENCE = "DocumentReference.content"
    DIAGNOSTIC_REPORT = "DiagnosticReport.presentedForm"

    @property
    def resource_type(self) -> str:
        return self.value.split(".")[0]


class DocumentResult(StrEnum):
    STORED = "stored"
    SKIPPED = "skipped"


class SkipReason(StrEnum):
    COUNT_CAP = "count_cap"
    SIZE_CAP_EACH = "size_cap_each"
    SIZE_CAP_TOTAL = "size_cap_total"
    BINARY_JSON_CAP = "binary_json_cap"  # a FHIR Binary answer over the (lower) buffered cap
    NO_CONTENT = "no_content"  # neither data nor url
    BAD_INLINE_DATA = "bad_inline_data"
    URL_REFUSED = "url_refused"  # the URL policy refused it; `detail` names why (client.UrlRefusal)
    HTTP_ERROR = "http_error"
    NETWORK = "network"
    UNREADABLE_BINARY = "unreadable_binary"
    TOKEN_EXPIRED = "token_expired"
    TOO_SLOW = "too_slow"  # the download ran past max_seconds_each
    SPOOL_CORRUPT = "spool_corrupt"  # the stored copy failed to decrypt or match its digest


class DocumentRecord(Value):
    """One candidate attachment and what happened to it. Kept on the job and written into the
    bundle's provenance, so a coordinator can see which note is missing and why."""

    blob_id: str
    source: DocumentSource
    referenced_by: str  # "DocumentReference/123"
    attachment_index: int
    content_type: str | None
    result: DocumentResult
    reason: SkipReason | None = None
    detail: str | None = None  # e.g. the HTTP status; never response text
    size: int | None = None
    sha256: str | None = None


class DocumentSummary(Value):
    """What is left of the document records once the pull has ended: the counts."""

    stored: int
    skipped: dict[SkipReason, int]
    bytes: int


class DocumentOutcome(Record):
    """The documents pass: one record per candidate while the pull runs. Each record names a
    hospital resource id, so when the pull ends the records are replaced by their counts
    (`erase`); the bundle, which lists them, has been written by then."""

    status: OutcomeStatus = OutcomeStatus.PENDING
    records: list[DocumentRecord] = Field(default_factory=list)
    summary: DocumentSummary | None = None  # set by `erase`, in place of the records
    error: str | None = None
    seconds: float = 0.0
    capped: bool = False  # a count or size cap refused at least one document
    _positions: dict[str, int] | None = PrivateAttr(default=None)

    @property
    def stored(self) -> list[DocumentRecord]:
        return [r for r in self.records if r.result is DocumentResult.STORED]

    @property
    def skipped(self) -> Counter[SkipReason]:
        return Counter(r.reason for r in self.records if r.reason is not None)

    @property
    def bytes(self) -> int:
        return sum(r.size or 0 for r in self.stored)

    def erase(self) -> None:
        """Replace the records by their counts. For the end of a pull."""
        self.summary = DocumentSummary(stored=len(self.stored), skipped=dict(self.skipped), bytes=self.bytes)
        self.records = []
        self._positions = None

    def record(self, rec: DocumentRecord) -> None:
        """Add or replace the record for a blob id (a resumed pass replaces its earlier record).
        Constant time: the pass records up to the count cap (10,000) one by one."""
        if self._positions is None:
            self._positions = {r.blob_id: i for i, r in enumerate(self.records)}
        at = self._positions.get(rec.blob_id)
        if at is None:
            self._positions[rec.blob_id] = len(self.records)
            self.records.append(rec)
        else:
            self.records[at] = rec

    def forget(self, blob_ids: frozenset[str]) -> None:
        """Drop the records for these blobs (their content was lost and will be fetched again)."""
        self.records = [r for r in self.records if r.blob_id not in blob_ids]
        self._positions = None


# --- delivery --------------------------------------------------------------------------------


class PendingUpload(Value):
    """A multipart upload that was started and not yet completed or aborted. Recorded on the
    job so a resumed or failed job aborts it: orphan parts are billed until aborted."""

    bucket: str
    key: str
    upload_id: str


class S3Receipt(Value):
    """One object in the deployment's bucket: the whole pull as a document Bundle."""

    backend: Literal[BackendName.S3] = BackendName.S3
    bucket: str
    key: str
    etag: str
    version_id: str | None = None
    bytes: int
    sha256: str
    parts: int

    @property
    def location(self) -> str:
        return f"s3://{self.bucket}/{self.key}"


class ReferenceCounts(Value):
    """What JHE's reference pass did after the import (`index_fhir_source_refs`)."""

    rows_indexed: int
    refs_rewritten: int
    refs_not_found: int


class JheReceipt(Value):
    """The pull's resources written to JHE's own store under one FhirSource, by count."""

    backend: Literal[BackendName.JHE] = BackendName.JHE
    fhir_source_id: int
    created: int
    updated: int
    unchanged: int
    rejected: int
    rejected_by_type: dict[str, int] = Field(default_factory=dict)
    references: ReferenceCounts | None = None


Receipt = Annotated[S3Receipt | JheReceipt, Field(discriminator="backend")]


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERING = "delivering"
    RETRYING = "retrying"  # failed; another attempt follows
    DONE = "done"
    FAILED = "failed"  # nothing more will be tried

    @property
    def settled(self) -> bool:
        return self in (DeliveryStatus.DONE, DeliveryStatus.FAILED)


class Delivery(Record):
    """One backend's share of a pull. Every backend on the job is required; each is retried on
    its own, and one that is done is never run again (nothing is rolled back)."""

    backend: BackendName
    status: DeliveryStatus = DeliveryStatus.PENDING
    attempts: int = 0
    receipt: Receipt | None = None
    failure: str | None = None  # fixed text for the operator: the exception's type, never its message
    failure_cause: FailureCause | None = None
    # Every upload started and not yet completed or aborted. A list, not one slot: when an abort
    # fails, the next attempt's upload must not overwrite the record of the earlier one.
    pending_uploads: list[PendingUpload] = Field(default_factory=list)
    started_at: datetime | None = None
    finished_at: datetime | None = None


# --- the job record --------------------------------------------------------------------------


class Credentials(Record):
    """A job's secrets: the EHR access token and the working directory's key. Encrypted at rest
    by the job store, excluded from every dump of the job, and cleared when the job reaches a
    terminal state (which crypto-shreds anything the working directory left behind)."""

    ehr_access_token: SecretStr | None = None
    spool_key: SecretStr | None = None

    def clear(self) -> None:
        self.ehr_access_token = None
        self.spool_key = None


JOB_SCHEMA_VERSION: Literal[1] = 1
"""The version of the job's JSON shape. Bumped on an incompatible change, so a loader can tell an
old row from a corrupt one."""


class Job(Record):
    schema_version: Literal[1] = JOB_SCHEMA_VERSION
    id: JobId
    participant: Participant
    source: Source
    status: JobStatus = JobStatus.QUEUED
    credentials: Credentials = Field(default_factory=Credentials, exclude=True)
    token_expires_at: datetime | None = None
    outcomes: list[TypeOutcome] = Field(default_factory=list)
    documents: DocumentOutcome = Field(default_factory=DocumentOutcome)
    # The backends enabled when the job was created, in delivery order, each with its progress.
    deliveries: list[Delivery] = Field(default_factory=list)
    spool_ref: str | None = None
    connection_id: str | None = None  # the stored authorization that can renew the token, if any
    retry_of: JobId | None = None  # a repeat pull, started by the sweep after this job failed
    failure: str | None = None  # what went wrong, for the operator (JHE words it for patients)
    failure_kind: FailureKind | None = None
    failure_cause: FailureCause | None = None
    retry_at: datetime | None = None  # not before this does a worker pick the job up again
    runs: int = 0  # how many times a worker has picked the job up
    created_at: datetime
    updated_at: datetime | None = None
    finished_at: datetime | None = None

    def token_live(self, now: datetime) -> bool:
        return self.credentials.ehr_access_token is not None and (
            self.token_expires_at is None or self.token_expires_at > now
        )

    @property
    def backends(self) -> tuple[BackendName, ...]:
        return tuple(d.backend for d in self.deliveries)

    def delivery(self, backend: BackendName) -> Delivery:
        """Raises KeyError when the backend is not on this job."""
        for d in self.deliveries:
            if d.backend is backend:
                return d
        raise KeyError(backend)

    def runnable_at(self, now: datetime) -> bool:
        return not self.status.terminal and (self.retry_at is None or self.retry_at <= now)

    def erase(self) -> None:
        """What a pull does not keep once it has ended, however it ended: the credentials, the
        token's expiry, the hospital's patient id and the document records (their counts stay)."""
        self.credentials.clear()
        self.token_expires_at = None
        self.source = self.source.model_copy(update={"ehr_patient_id": None})
        self.documents.erase()


# --- connections -------------------------------------------------------------------------------


class ConnectionStatus(StrEnum):
    ACTIVE = "active"  # holds a refresh token that may still work
    ENDING = "ending"  # ended; the token is kept only until the sweep has revoked it at the EHR
    ENDED = "ended"  # no token any more


class Connection(Record):
    """An authorization that outlives one access token: the refresh token the EHR issued at the
    callback, kept (encrypted, excluded from dumps) so a pull can renew its access token, and a
    pull that failed can be run again without the patient. Never scheduled otherwise: a repeat
    pull happens only after a failed one. Kept until the EHR refuses the token, the participant
    withdraws, or a newer connection to the same endpoint replaces it.

    `source` is the pull's, the hospital's patient id included: a repeat pull needs it after the
    failed pull has erased its own copy. It goes when the connection ends."""

    id: str
    participant: Participant
    source: Source
    status: ConnectionStatus = ConnectionStatus.ACTIVE
    refresh_token: SecretStr | None = Field(default=None, exclude=True)
    revoke: bool = False  # ENDING: whether the token is to be revoked at the EHR, or only dropped
    ended_reason: str | None = None
    retries: int = 0  # repeat pulls started since the last one that succeeded
    next_retry_at: datetime | None = None  # a repeat pull is due then
    last_job_id: JobId | None = None
    created_at: datetime
    updated_at: datetime | None = None
    ended_at: datetime | None = None

    @property
    def usable(self) -> bool:
        return self.status is ConnectionStatus.ACTIVE and self.refresh_token is not None


class RunOutcome(Value):
    """What one run left, for the runner: the job, and when a failed delivery is due its next
    attempt. `delivery_retry_at` is None when the job ended, or waits on something another attempt
    by the same worker would not change (settings that cannot be used)."""

    job: Job
    delivery_retry_at: datetime | None = None


# --- the working directory -------------------------------------------------------------------


class BlobMeta(Value):
    content_type: str
    size: int
    sha256: str
    referenced_by: str
    source_url: str | None = None


class SpoolIndex(Value):
    """What a working directory holds: a count per resource type and every committed blob's metadata."""

    types: Mapping[str, int] = Field(default_factory=dict)
    blobs: Mapping[str, BlobMeta] = Field(default_factory=dict)
    bytes: int = 0
