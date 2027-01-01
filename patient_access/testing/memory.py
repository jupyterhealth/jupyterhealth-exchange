"""In-memory stores: the reference behaviour of every interface, for tests and quick experiments."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import SecretStr

from patient_access.core.interfaces import (
    DeliveryFailed,
    DeliveryProgress,
    JobGone,
    JobUnreadable,
    SpoolHandle,
    state_sha256,
)
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import (
    TERMINAL_STATUSES,
    AuthAttempt,
    BlobMeta,
    Connection,
    ConnectionStatus,
    Delivery,
    JheReceipt,
    Job,
    JobId,
    JobStatus,
    JsonObject,
    PendingUpload,
    Receipt,
    S3Receipt,
    SpoolIndex,
)
from patient_access.core.settings import BundleSettings, S3Settings
from patient_access.core.vocab import BackendName, FailureCause, FailureKind
from patient_access.destinations.layout import TemplateLayout
from patient_access.formatters import render_bundle
from patient_access.formatters.stream import Digest


def utcnow() -> datetime:
    return datetime.now(UTC)


class MemoryAttemptStore:
    """Keyed by the SHA-256 of the state, and holding each attempt without it, as a database
    store does: the state itself is nowhere in the store."""

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self.clock = clock
        self.attempts: dict[str, AuthAttempt] = {}
        self.used: set[str] = set()

    def create(self, attempt: AuthAttempt) -> None:
        self.attempts[state_sha256(attempt.state)] = attempt.model_copy(update={"state": ""})

    def consume(self, state: str) -> AuthAttempt:
        key = state_sha256(state)
        attempt = self.attempts.get(key)
        if attempt is None or key in self.used or attempt.expires_at <= self.clock():
            raise KeyError("sign-in attempt")
        self.used.add(key)
        return attempt.model_copy(update={"state": state})

    def sweep(self, older_than: timedelta) -> int:
        cutoff = self.clock() - older_than
        gone = [s for s, a in self.attempts.items() if a.expires_at < cutoff]
        for s in gone:
            del self.attempts[s]
        return len(gone)


class MemoryJobStore:
    """Stores jobs by value (a deep copy in, a deep copy out), like a database would."""

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self.clock = clock
        self._jobs: dict[JobId, Job] = {}
        self._leases: dict[JobId, tuple[str, datetime]] = {}
        self._owners: dict[JobId, str] = {}  # the last worker to claim each job, like the row's column
        self.crashes: dict[JobId, int] = {}
        self.unreadable: set[JobId] = set()  # jobs `get` refuses, as a row whose credentials no longer decrypt
        self._lock = threading.Lock()
        self.saves = 0

    def _copy(self, job: Job) -> Job:
        copy = job.model_copy(deep=True)
        copy.credentials = job.credentials.model_copy(deep=True)
        return copy

    def create(self, job: Job) -> Job:
        job = self._copy(job)
        job.id = job.id or uuid4().hex
        job.updated_at = self.clock()
        self._jobs[job.id] = job
        return self._copy(job)

    def get(self, job_id: JobId) -> Job:
        if job_id in self.unreadable:
            raise JobUnreadable(FailureCause.CONFIGURATION, "the pull's credentials can no longer be read")
        try:
            return self._copy(self._jobs[job_id])
        except KeyError:
            raise JobGone(job_id) from None

    def delete(self, job_id: JobId) -> None:
        """Drop the job as a cascade would, whoever holds it. Not part of the interface: for tests."""
        with self._lock:
            self._jobs.pop(job_id, None)
            self._leases.pop(job_id, None)
            self._owners.pop(job_id, None)

    def save(self, job: Job, lease: Lease) -> None:
        with self._lock:
            if job.id not in self._jobs:
                raise JobGone(job.id)
            if self._owners.get(job.id) != lease.worker:
                raise LeaseLost(job.id)
            self.saves += 1
            job.updated_at = self.clock()
            self._jobs[job.id] = self._copy(job)

    def lease_for(self, job_id: JobId, worker: str = "test", lease: timedelta = timedelta(minutes=10)) -> Lease:
        """Claim a job and return its lease: for tests that drive the pipeline without a runner."""
        if not self.claim(job_id, worker, lease):
            raise AssertionError(f"job {job_id} could not be claimed by {worker}")
        return Lease(job_id=job_id, worker=worker)

    def _leased_elsewhere(self, job_id: JobId, worker: str) -> bool:
        lease = self._leases.get(job_id)
        return lease is not None and lease[0] != worker and lease[1] > self.clock()

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in TERMINAL_STATUSES or self._leased_elsewhere(job_id, worker):
                return False
            self._leases[job_id] = (worker, self.clock() + lease)
            self._owners[job_id] = worker
            return True

    def claim_next(self, worker: str, lease: timedelta, exclude: frozenset[JobId] = frozenset()) -> JobId | None:
        with self._lock:
            now = self.clock()
            for job in sorted(self._jobs.values(), key=lambda j: j.created_at):
                if job.id in exclude or not job.runnable_at(now) or self._leased_elsewhere(job.id, worker):
                    continue
                self._leases[job.id] = (worker, now + lease)
                self._owners[job.id] = worker
                return job.id
            return None

    def renew(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        with self._lock:
            held = self._leases.get(job_id)
            if held is None or held[0] != worker:
                return False
            self._leases[job_id] = (worker, self.clock() + lease)
            return True

    def release(self, job_id: JobId, worker: str) -> None:
        with self._lock:
            held = self._leases.get(job_id)
            if held is not None and held[0] == worker:
                del self._leases[job_id]
                self._owners.pop(job_id, None)

    def record_crash(self, lease: Lease) -> int:
        with self._lock:
            if self._owners.get(lease.job_id) != lease.worker:
                raise LeaseLost(lease.job_id)
            self.crashes[lease.job_id] = self.crashes.get(lease.job_id, 0) + 1
            return self.crashes[lease.job_id]

    def fail_unloaded(self, lease: Lease, failure: str, cause: FailureCause) -> None:
        with self._lock:
            if self._owners.get(lease.job_id) != lease.worker:
                raise LeaseLost(lease.job_id)
            job = self._jobs[lease.job_id]
            job.status, job.failure = JobStatus.FAILED, failure
            job.failure_kind, job.failure_cause = FailureKind.CONTACT_STUDY, cause
            job.erase()
            job.retry_at = None
            job.finished_at = self.clock()
            self.unreadable.discard(lease.job_id)

    def for_patient(self, patient_id: int, data_source_id: int | None = None, limit: int = 20) -> list[Job]:
        """A patient's jobs, newest first, for one data source when given."""
        found = [
            j
            for j in sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            if j.participant.patient_id == patient_id
            and (data_source_id is None or j.participant.data_source_id == data_source_id)
        ]
        return [self._copy(j) for j in found[:limit]]

    def live_spool_refs(self) -> frozenset[str]:
        return frozenset(j.spool_ref for j in self._jobs.values() if j.spool_ref and not j.status.terminal)


class MemoryConnectionStore:
    """Stores connections by value, with the same conditional writes as the ORM store."""

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self.clock = clock
        self._rows: dict[str, Connection] = {}
        self._lock = threading.Lock()

    def _copy(self, conn: Connection) -> Connection:
        copy = conn.model_copy(deep=True)
        copy.refresh_token = conn.refresh_token  # excluded from dumps, so copied by hand
        return copy

    def _drop(self, conn: Connection, reason: str, now: datetime) -> None:
        conn.status, conn.refresh_token, conn.revoke = ConnectionStatus.ENDED, None, False
        conn.ended_reason, conn.ended_at, conn.next_retry_at, conn.updated_at = reason, now, None, now
        conn.source = conn.source.model_copy(update={"ehr_patient_id": None})

    def create(self, connection: Connection) -> Connection:
        with self._lock:
            now = self.clock()
            for other in self._rows.values():
                if (
                    other.status is ConnectionStatus.ACTIVE
                    and other.participant.patient_id == connection.participant.patient_id
                    and other.source.endpoint_id == connection.source.endpoint_id
                ):
                    self._drop(other, "replaced by a newer connection", now)
            conn = self._copy(connection)
            conn.id = conn.id or uuid4().hex
            conn.updated_at = now
            self._rows[conn.id] = conn
            return self._copy(conn)

    def get(self, connection_id: str) -> Connection:
        return self._copy(self._rows[connection_id])

    def renewed(self, connection_id: str, refresh_token: SecretStr | None, now: datetime) -> None:
        with self._lock:
            conn = self._rows.get(connection_id)
            if conn is not None and conn.status is ConnectionStatus.ACTIVE:
                conn.refresh_token = refresh_token or conn.refresh_token
                conn.updated_at = now

    def end(self, connection_id: str, reason: str, revoke: bool, now: datetime) -> None:
        with self._lock:
            conn = self._rows.get(connection_id)
            if conn is None or conn.status is not ConnectionStatus.ACTIVE:
                return
            if revoke and conn.refresh_token is not None:
                conn.status, conn.revoke, conn.next_retry_at = ConnectionStatus.ENDING, True, None
                conn.ended_reason, conn.ended_at, conn.updated_at = reason, now, now
            else:
                self._drop(conn, reason, now)

    def active_for(self, patient_id: int) -> list[Connection]:
        return [self._copy(c) for c in self._rows.values() if c.participant.patient_id == patient_id and c.usable]

    def schedule_retry(self, connection_id: str, job_id: JobId, at: datetime, max_retries: int) -> int | None:
        with self._lock:
            conn = self._rows.get(connection_id)
            if conn is None or not conn.usable or conn.retries >= max_retries:
                return None
            conn.retries += 1
            conn.next_retry_at, conn.last_job_id, conn.updated_at = at, job_id, self.clock()
            return conn.retries

    def succeeded(self, connection_id: str, job_id: JobId) -> None:
        with self._lock:
            conn = self._rows.get(connection_id)
            if conn is not None:
                conn.retries, conn.next_retry_at, conn.last_job_id = 0, None, job_id

    def claim_due(self, now: datetime) -> Connection | None:
        with self._lock:
            due = sorted(
                (c for c in self._rows.values() if c.usable and c.next_retry_at is not None and c.next_retry_at <= now),
                key=lambda c: c.next_retry_at or now,
            )
            if not due:
                return None
            due[0].next_retry_at = None
            return self._copy(due[0])

    def ending(self) -> list[Connection]:
        return [self._copy(c) for c in self._rows.values() if c.status is ConnectionStatus.ENDING]

    def revoked(self, connection_id: str, now: datetime) -> None:
        with self._lock:
            conn = self._rows.get(connection_id)
            if conn is not None and conn.status is ConnectionStatus.ENDING:
                conn.status, conn.refresh_token, conn.updated_at = ConnectionStatus.ENDED, None, now
                conn.source = conn.source.model_copy(update={"ehr_patient_id": None})


class MemoryBlobWriter:
    def __init__(self, handle: MemorySpoolHandle, blob_id: str) -> None:
        self.handle, self.blob_id = handle, blob_id
        self._buf = bytearray()
        self.done = False

    @property
    def size(self) -> int:
        return len(self._buf)

    def write(self, chunk: bytes) -> None:
        self._buf += chunk

    def commit(self, *, content_type: str, referenced_by: str, source_url: str | None) -> BlobMeta:
        meta = BlobMeta(
            content_type=content_type,
            size=len(self._buf),
            sha256=hashlib.sha256(self._buf).hexdigest(),
            referenced_by=referenced_by,
            source_url=source_url,
        )
        self.handle.blobs[self.blob_id] = (bytes(self._buf), meta)
        self.done = True
        return meta

    def abort(self) -> None:
        self.done = True


class MemorySpoolHandle:
    def __init__(self, ref: str) -> None:
        self.ref = ref
        self.types: dict[str, list[JsonObject]] = {}
        self.blobs: dict[str, tuple[bytes, BlobMeta]] = {}
        self.server_texts: dict[str, str] = {}

    def append(self, resource_type: str, resource: JsonObject) -> int:
        self.types.setdefault(resource_type, []).append(resource)
        return len(str(resource))

    def flush(self, resource_type: str) -> None:
        pass

    def reset_type(self, resource_type: str) -> None:
        self.types.pop(resource_type, None)

    def open_blob(self, blob_id: str) -> MemoryBlobWriter:
        return MemoryBlobWriter(self, blob_id)

    def has_blob(self, blob_id: str) -> bool:
        return blob_id in self.blobs

    def blob_meta(self, blob_id: str) -> BlobMeta | None:
        held = self.blobs.get(blob_id)
        return held[1] if held else None

    def iter_type(self, resource_type: str) -> Iterator[JsonObject]:
        yield from (dict(r) for r in self.types.get(resource_type, []))

    def iter_blob(self, blob_id: str) -> Iterator[bytes]:
        data = self.blobs[blob_id][0]
        for i in range(0, len(data), 7):  # odd-sized chunks, to exercise the base64 carry
            yield data[i : i + 7]

    def put_server_text(self, label: str, text: str | None) -> None:
        if text is None:
            self.server_texts.pop(label, None)
        else:
            self.server_texts[label] = text

    def server_text(self, label: str) -> str | None:
        return self.server_texts.get(label)

    def index(self) -> SpoolIndex:
        return SpoolIndex(
            types={t: len(rs) for t, rs in self.types.items()},
            blobs={k: meta for k, (_, meta) in self.blobs.items()},
        )

    def close(self) -> None:
        pass


class MemorySpool:
    def __init__(self) -> None:
        self.handles: dict[str, MemorySpoolHandle] = {}

    def open(self, ref: str, key: bytes) -> MemorySpoolHandle:
        return self.handles.setdefault(ref, MemorySpoolHandle(ref))

    def delete(self, ref: str) -> None:
        self.handles.pop(ref, None)

    def sweep(self, keep: frozenset[str], older_than: timedelta) -> list[str]:
        gone = [r for r in self.handles if r not in keep]
        for r in gone:
            del self.handles[r]
        return gone


class MemoryBackend:
    """A storage backend that keeps what it was given. As S3 it renders the bundle and stores
    the bytes under the layout's key; as JHE it counts the resources. `fail_times` failures first,
    each a `DeliveryFailed` with `fail_cause`."""

    def __init__(
        self,
        name: BackendName = BackendName.S3,
        fail_times: int = 0,
        fail_cause: FailureCause = FailureCause.STORAGE_BACKEND,
        s3: S3Settings | None = None,
        bundle: BundleSettings | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.name = name
        self.fail_times = fail_times
        self.fail_cause = fail_cause
        self.s3 = s3 or S3Settings(bucket="pulls")
        self.bundle = bundle or BundleSettings()
        self.clock = clock
        self.objects: dict[str, bytes] = {}
        self.deliveries: list[Job] = []
        self.aborted: list[PendingUpload] = []
        self.cleaned: int = 0

    def deliver(self, job: Job, spool: SpoolHandle, progress: DeliveryProgress) -> Receipt:
        if self.fail_times:
            self.fail_times -= 1
            raise DeliveryFailed(self.fail_cause, "simulated outage")
        self.deliveries.append(job.model_copy(deep=True))
        if self.name is BackendName.JHE:
            index = spool.index()
            return JheReceipt(
                fhir_source_id=job.participant.fhir_source_id,
                created=sum(index.types.values()),
                updated=0,
                unchanged=0,
                rejected=0,
            )
        key = TemplateLayout(self.s3.layout).render(job)
        upload = PendingUpload(bucket=self.s3.bucket, key=key, upload_id=f"upload-{len(self.objects)}")
        progress.started(upload)
        digest = Digest(render_bundle(job, spool, self.bundle, self.clock()))
        self.objects[key] = b"".join(digest)
        progress.ended(upload)
        return S3Receipt(bucket=self.s3.bucket, key=key, etag="etag", bytes=digest.size, sha256=digest.sha256, parts=1)

    def clean_up(self, delivery: Delivery) -> None:
        self.cleaned += 1
        self.aborted += delivery.pending_uploads
        delivery.pending_uploads = []
