"""The interfaces the engine depends on; implementations live one layer out.

A pull runs in five phases:

    1. open      JHE authenticates the patient                                  (JHE code)
    2. pick      the patient chooses where to connect                           (JHE code)
    3. authorize SMART launch, callback, token exchange, job created           AuthAttemptStore, JobStore,
                                                                               JobDispatcher
    4. fetch     every granted type and its documents into the working directory  Spool, SpoolHandle, BlobWriter
    5. deliver   the working directory handed to each storage backend          StorageBackend, DeliveryProgress

Phases 1-3 run in the web process (`flow.py`); 4-5 run in a worker (`pipeline.run_job`). Two
interfaces exist for a reason beyond testing: `JobStore` and `AuthAttemptStore` keep job state in
the database, where a later task queue can find it, and `JobDispatcher` is the one seam a task
queue replaces. `StorageBackend` is the list the RFC asks for: JHE's own store and S3, each on or
off per deployment. The in-memory implementations in `patient_access.testing.memory` are the
reference behaviour and what lets the engine's tests run without a database.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import SecretStr

from .lease import Lease
from .models import (
    AuthAttempt,
    BlobMeta,
    Connection,
    Delivery,
    Job,
    JobId,
    JsonObject,
    Participant,
    PendingUpload,
    Receipt,
    SpoolIndex,
)
from .vocab import BackendName, FailureCause


def state_sha256(state: str) -> str:
    """What a store keeps in place of the OAuth `state`: its SHA-256, in hex."""
    return hashlib.sha256(state.encode()).hexdigest()


class AuthAttemptStore(Protocol):
    """Phase 3's pending authorizations, found by the OAuth `state`. The state is a live secret
    until the callback spends it, so an implementation keeps only its SHA-256 (`state_sha256`),
    never the value, and encrypts the PKCE verifier at rest."""

    def create(self, attempt: AuthAttempt) -> None: ...

    def consume(self, state: str) -> AuthAttempt:
        """The callback's single read. Marks the attempt used, so a replayed callback finds
        nothing, and returns it with the caller's `state` put back. Raises KeyError, without the
        value, when the state is unknown, expired or already used, or when the attempt can no
        longer be read (its verifier no longer decrypts): the patient starts again."""
        ...

    def sweep(self, older_than: timedelta) -> int:
        """Delete attempts that expired longer ago than `older_than`. Returns how many."""
        ...


class JobStore(Protocol):
    """Where jobs live from the callback to the end of delivery. The pipeline saves after every
    step, so a worker that dies leaves an honest row to resume from. Claiming is here too: a
    lease on the row is what stops the thread and the cron sweep running the same job, and every
    write by a worker is fenced by its lease (see `lease.py`)."""

    def create(self, job: Job) -> Job:
        """Persist a new job and return it with its id assigned."""
        ...

    def get(self, job_id: JobId) -> Job:
        """Raises JobGone (a KeyError) when there is no such job, and JobUnreadable when the job
        is there but can no longer be loaded."""
        ...

    def save(self, job: Job, lease: Lease) -> None:
        """Write the whole record back, credentials included (encrypted), only while `lease`'s
        worker still owns the row. Raises LeaseLost otherwise, and JobGone when the row was
        deleted."""
        ...

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        """Lease one named job, only if it is not terminal and not leased by someone else."""
        ...

    def claim_next(self, worker: str, lease: timedelta, exclude: frozenset[JobId] = frozenset()) -> JobId | None:
        """Lease the oldest runnable job not in `exclude`: not terminal, not leased by a live
        worker, and not waiting for its `retry_at` (see `Job.runnable_at`)."""
        ...

    def renew(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        """Extend a lease this worker holds. False when it no longer holds it."""
        ...

    def release(self, job_id: JobId, worker: str) -> None: ...

    def record_crash(self, lease: Lease) -> int:
        """Count a run that raised out of the pipeline; returns the count. Works on the row's own
        columns, so it holds even when the job body cannot be loaded."""
        ...

    def fail_unloaded(self, lease: Lease, failure: str, cause: FailureCause) -> None:
        """End a job that cannot be run (it keeps crashing, or it can no longer be loaded):
        terminal with `cause`, erased as any ended pull is, without loading the job (which may be
        what is broken). The sweep deletes its working directory."""
        ...

    def live_spool_refs(self) -> frozenset[str]:
        """Working directories of jobs that are not terminal: the ones the sweep must keep."""
        ...


class ConnectionStore(Protocol):
    """Refresh tokens and what they are for, from the callback until the EHR refuses the token,
    the participant withdraws, or a newer connection replaces it. Implementations encrypt the
    token at rest. Every write is a targeted, conditional update rather than a whole-record save,
    so a worker renewing a token can never undo a withdrawal written at the same moment. A
    participant is named by its `patient_id`."""

    def create(self, connection: Connection) -> Connection:
        """Persist a new connection and return it with its id assigned. Any other usable
        connection of the same patient to the same endpoint is ended (replaced: its token is
        dropped, not revoked, since the EHR may tie it to the same grant)."""
        ...

    def get(self, connection_id: str) -> Connection:
        """Raises KeyError."""
        ...

    def renewed(self, connection_id: str, refresh_token: SecretStr | None, now: datetime) -> None:
        """Record a refresh: a rotated token replaces the old one; None keeps the old one. Only
        while the connection is active."""
        ...

    def end(self, connection_id: str, reason: str, revoke: bool, now: datetime) -> None:
        """Stop using the connection. With `revoke` and a token held, it waits as ENDING for the
        sweep to revoke the token at the EHR; otherwise the token is dropped at once (ENDED)."""
        ...

    def active_for(self, patient_id: int) -> list[Connection]:
        """A patient's usable connections: for the host to check each against its consent."""
        ...

    def schedule_retry(self, connection_id: str, job_id: JobId, at: datetime, max_retries: int) -> int | None:
        """Ask for a repeat pull at `at` after `job_id` failed, if the connection is usable and
        fewer than `max_retries` have been started since the last success. Returns the retry's
        number (1-based), or None when none was scheduled."""
        ...

    def succeeded(self, connection_id: str, job_id: JobId) -> None:
        """A pull on the connection delivered: the retry count starts again."""
        ...

    def claim_due(self, now: datetime) -> Connection | None:
        """Take one usable connection whose repeat pull is due, clearing the due time in the same
        step so no other sweep takes it. None when there is none."""
        ...

    def ending(self) -> list[Connection]:
        """Connections waiting for their token to be revoked."""
        ...

    def revoked(self, connection_id: str, now: datetime) -> None:
        """The token was revoked (or cannot be): drop it, ENDED."""
        ...


class JobGone(KeyError):
    """The job's row no longer exists: it was deleted, with its patient or by an operator, while
    a worker held it. The worker stops and deletes the job's working directory."""


def job_gone(jobs: JobStore, job_id: JobId) -> bool:
    """Whether the job is known to be deleted: the one case in which a worker that has lost its
    lease may delete the job's working directory. A lease lost to another worker leaves the row
    there, and that worker may be using the directory; a store that cannot say (it is
    unreachable, or the row cannot be loaded) is not a deleted job either."""
    try:
        jobs.get(job_id)
    except JobGone:
        return True
    except Exception:  # noqa: BLE001 - not known to be deleted: the directory is left alone
        return False
    return False


class JobUnreadable(Exception):
    """The job is there but cannot be loaded, for a reason another run would not change (JHE:
    its credentials no longer decrypt with any configured key). The runner ends the job with
    `cause` and the message, which is fixed text for the operator."""

    def __init__(self, cause: FailureCause, message: str) -> None:
        super().__init__(message)
        self.cause = cause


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


class DeliveryProgress(Protocol):
    """How a destination tells the pipeline about an upload in flight, so it is recorded on the
    job and aborted if the process dies before completing it. The destination never touches the
    job store."""

    def started(self, upload: PendingUpload) -> None: ...

    def ended(self, upload: PendingUpload) -> None:
        """The upload completed or was aborted: nothing is left to clean up."""
        ...

    def check(self) -> None:
        """Raises `LeaseLost` once this worker no longer owns the job, as when the job was deleted
        with its patient. A destination that writes many records calls it between them, so it stops
        writing for a job that is gone instead of finishing the whole pull first."""
        ...


class DeliveryFailed(Exception):
    """A backend could not store the pull. `cause` says why, for the operator; the message is
    the exception's type or a fixed phrase, never anything a server or a record said. The
    pipeline retries the delivery, up to its cap."""

    def __init__(self, cause: FailureCause, message: str) -> None:
        super().__init__(message)
        self.cause = cause


class StorageBackend(Protocol):
    """One place a pull is delivered to. Built for each attempt from the settings read at the
    start of that attempt, so a changed bucket or a flipped switch takes effect on the next run."""

    @property
    def name(self) -> BackendName: ...

    def deliver(self, job: Job, spool: SpoolHandle, progress: DeliveryProgress) -> Receipt:
        """Deliver the whole pull. Safe to call again after a failure. Raises `DeliveryFailed`
        for a store that cannot be written or settings that cannot be used; anything else that
        escapes is a bug and is counted as JHE's."""
        ...

    def clean_up(self, delivery: Delivery) -> None:
        """Remove what an earlier attempt of this delivery left open (S3: abort its multipart
        uploads). Best effort: what cannot be removed now stays recorded for the next attempt."""
        ...


# S3 keeps the patient's documents (as Binary entries of the bundle); JHE's own store takes the
# resources only. The fetch downloads documents only when a backend on the job keeps them.
KEEPS_DOCUMENTS: frozenset[BackendName] = frozenset({BackendName.S3})


class ConsentWithdrawn(Exception):
    """The patient no longer shares with any study for this data source: nothing more is
    delivered, and the pull ends. The message is safe to show the patient."""


ConsentCheck = Callable[[Job], Participant]
"""Called just before each backend's delivery. Returns the participant as it stands now (the
studies the patient still consents to), which the bundle then records; raises
`ConsentWithdrawn` to end the pull without delivering. JHE reads its consent tables here."""


class JobDispatcher(Protocol):
    """Hands a new job to whatever runs the worker side. Must return quickly. A lost dispatch is
    recoverable: the row is the real queue and the cron sweep claims it. A task queue is a
    second implementation of this."""

    def dispatch(self, job_id: JobId) -> None: ...
