"""In-memory stores: the reference behaviour of every interface, for tests and quick experiments."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import (
    TERMINAL_STATUSES,
    AuthAttempt,
    BlobMeta,
    Job,
    JobId,
    JsonObject,
    SpoolIndex,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


class MemoryAttemptStore:
    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self.clock = clock
        self.attempts: dict[str, AuthAttempt] = {}
        self.used: set[str] = set()

    def create(self, attempt: AuthAttempt) -> None:
        self.attempts[attempt.state] = attempt

    def consume(self, state: str) -> AuthAttempt:
        attempt = self.attempts.get(state)
        if attempt is None or state in self.used or attempt.expires_at <= self.clock():
            raise KeyError(state)
        self.used.add(state)
        return attempt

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
        return self._copy(self._jobs[job_id])

    def save(self, job: Job, lease: Lease) -> None:
        with self._lock:
            if job.id not in self._jobs:
                raise KeyError(job.id)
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
