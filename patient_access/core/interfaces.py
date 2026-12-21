"""The interfaces the engine depends on; implementations live one layer out.

A pull runs in five phases:

    1. open      JHE authenticates the patient                                  (JHE code)
    2. pick      the patient chooses where to connect                           (JHE code)
    3. authorize SMART launch, callback, token exchange, job created           AuthAttemptStore, JobStore,
                                                                               JobDispatcher
    4. fetch     every granted type and its documents into the working directory  Spool, SpoolHandle, BlobWriter
    5. deliver   the working directory handed to each storage backend          (the pipeline)

Phases 1-3 run in the web process (`flow.py`); 4-5 run in a worker. Two interfaces exist for a
reason beyond testing: `JobStore` and `AuthAttemptStore` keep job state in the database, where a
later task queue can find it, and `JobDispatcher` is the one seam a task queue replaces. The
in-memory implementations in `patient_access.testing.memory` are the reference behaviour and
what lets the engine's tests run without a database.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Protocol

from .lease import Lease
from .models import AuthAttempt, BlobMeta, Job, JobId, JsonObject, SpoolIndex


class AuthAttemptStore(Protocol):
    """Phase 3's pending authorizations, keyed by the OAuth `state`. Implementations encrypt the
    PKCE verifier at rest."""

    def create(self, attempt: AuthAttempt) -> None: ...

    def consume(self, state: str) -> AuthAttempt:
        """The callback's single read. Marks the attempt used, so a replayed callback finds
        nothing. Raises KeyError when the state is unknown, expired or already used."""
        ...

    def sweep(self, older_than: timedelta) -> int:
        """Delete attempts that expired longer ago than `older_than`. Returns how many."""
        ...


class JobStore(Protocol):
    """Where jobs live from the callback to the end of delivery. The pipeline saves after every
    step, so a worker that dies leaves an honest row to resume from. Claiming is here too: a
    lease on the row is what stops two workers running the same job, and every write by a
    worker is fenced by its lease (see `lease.py`). What a runner needs beyond that (the next
    runnable job, renewing and releasing a lease, counting crashes) comes with the runner."""

    def create(self, job: Job) -> Job:
        """Persist a new job and return it with its id assigned."""
        ...

    def get(self, job_id: JobId) -> Job:
        """Raises KeyError."""
        ...

    def save(self, job: Job, lease: Lease) -> None:
        """Write the whole record back, credentials included (encrypted), only while `lease`'s
        worker still owns the row. Raises LeaseLost otherwise."""
        ...

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        """Lease one named job, only if it is not terminal and not leased by someone else."""
        ...

    def live_spool_refs(self) -> frozenset[str]:
        """Working directories of jobs that are not terminal: the ones the sweep must keep."""
        ...


class BlobWriter(Protocol):
    """One attachment being written into the working directory, streamed. Nothing is visible
    until `commit`; `abort` (or never committing) leaves nothing behind."""

    def write(self, chunk: bytes) -> None: ...

    @property
    def size(self) -> int:
        """Plaintext bytes written so far."""
        ...

    def commit(self, *, content_type: str, referenced_by: str, source_url: str | None) -> BlobMeta:
        """Make the blob durable and visible; the spool computed size and SHA-256 as it went."""
        ...

    def abort(self) -> None: ...


class SpoolHandle(Protocol):
    """One job's working directory, open. Resources are appended per type and read back in
    order; blobs are the documents the fetch downloaded. Everything is encrypted with the job's
    key, which lives on the job row and is cleared when the job ends."""

    ref: str

    def append(self, resource_type: str, resource: JsonObject) -> int:
        """Add one resource under its type. Returns the bytes written. Durable after `flush`."""
        ...

    def flush(self, resource_type: str) -> None:
        """Make the type durable: called before an outcome saying "ok" is saved."""
        ...

    def reset_type(self, resource_type: str) -> None:
        """Drop what an unfinished attempt wrote for this type, so it can be refetched."""
        ...

    def open_blob(self, blob_id: str) -> BlobWriter: ...

    def has_blob(self, blob_id: str) -> bool: ...

    def blob_meta(self, blob_id: str) -> BlobMeta | None:
        """A committed blob's metadata as of now (not a snapshot), or None."""
        ...

    def iter_type(self, resource_type: str) -> Iterator[JsonObject]: ...

    def iter_blob(self, blob_id: str) -> Iterator[bytes]:
        """A committed blob's plaintext, in chunks. Raises KeyError for an unknown id."""
        ...

    def put_server_text(self, label: str, text: str | None) -> None:
        """Keep what the server said about one row of the query table (its OperationOutcome text
        on a failure), by the row's label. It stays here, with the patient's data, and never on
        the job record or in a log; a storage backend that delivers the whole pull may carry it.
        None forgets the text for that label."""
        ...

    def server_text(self, label: str) -> str | None: ...

    def index(self) -> SpoolIndex: ...

    def close(self) -> None: ...


class Spool(Protocol):
    def open(self, ref: str, key: bytes) -> SpoolHandle:
        """Create the working directory `ref`, or reopen it. `key` is the job's 32-byte key."""
        ...

    def delete(self, ref: str) -> None:
        """Remove a working directory. Tolerates one that is already gone."""
        ...

    def sweep(self, keep: frozenset[str], older_than: timedelta) -> list[str]:
        """Delete working directories not in `keep` and older than `older_than`. Returns what was deleted."""
        ...


class JobDispatcher(Protocol):
    """Hands a new job to whatever runs the worker side. Must return quickly. A lost dispatch is
    recoverable: the row is the real queue and the cron sweep claims it. A task queue is a
    second implementation of this."""

    def dispatch(self, job_id: JobId) -> None: ...
