"""run_job: the worker side of a pull, resumable by phase.

    QUEUED / FETCHING               fetch every granted type, and its documents if a backend keeps
                                    them, into the working directory
    FETCHED / DELIVERING / RETRYING deliver to each backend on the job that is not yet done
    DONE / FAILED                   terminal: credentials cleared, working directory deleted, the
                                    hospital's patient id and the document list erased

The job is saved after every step, every save fenced by the worker's lease. A retry after a
delivery failure starts at `fetched` and never touches the EHR again: the worker that fetched
keeps the job between attempts (`RunOutcome.delivery_retry_at`; the runner waits), since the
working directory is on its disk. A resumed run whose working directory was lost (another
machine, a redeploy) refetches while the token lives and fails honestly when it does not. A pull is all or nothing at the fetch: when the EHR's authorization
ends before every granted type and document was fetched, the job fails and asks the patient to
connect again, rather than delivering part of the record. Delivery is per backend: every backend
on the job is required, each is retried on its own (three attempts, a minute then five minutes
apart), one that is done is never run again, and nothing is rolled back. Scheduling and claiming
are not its concern: the runner calls it under a lease, and `LeaseLost` from any save stops it
without another write. A job whose row was deleted mid-run (`JobGone`) stops the same way, and
its working directory is deleted.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import requests
from pydantic import SecretStr, ValidationError

from .client import FhirClient, UrlPolicy
from .connections import Connections
from .documents.run import fetch_documents
from .interfaces import (
    KEEPS_DOCUMENTS,
    ConsentCheck,
    ConsentWithdrawn,
    DeliveryFailed,
    JobGone,
    JobStore,
    Spool,
    SpoolHandle,
    StorageBackend,
    job_gone,
)
from .lease import Lease, LeaseLost
from .log import JobLog, Phase, job_log, log_failure
from .models import (
    Delivery,
    DeliveryStatus,
    DocumentResult,
    Job,
    JobStatus,
    OutcomeStatus,
    PendingUpload,
    RunOutcome,
    SkipReason,
    Source,
)
from .puller import FetchAborted, fetch_resources
from .settings import PatientAccessSettings
from .source_settings import SourceSettings
from .vocab import BackendName, FailureCause, FailureKind

AUTHORIZATION_ENDED = "The authorization ended before all your records were downloaded. Please connect again."
COULD_NOT_DELIVER = "We could not deliver your records. Please contact your study team."

# A delivery that fails is tried again after these waits, so an operator has time to fix a bucket
# policy; one more failure after the last wait ends it. Three attempts in all.
RETRY_WAITS: tuple[timedelta, ...] = (timedelta(minutes=1), timedelta(minutes=5))
MAX_DELIVERY_ATTEMPTS = len(RETRY_WAITS) + 1


def utcnow() -> datetime:
    return datetime.now(UTC)


SettingsProvider = Callable[[], PatientAccessSettings]
"""The settings every pull needs, as they stand now; read once per attempt (JHE: from its
`JheSetting` rows). A backend's own settings are read by the `BackendFactory`, only for a job
that delivers to it."""
SourceSettingsProvider = Callable[[Source], SourceSettings]
"""The vendor's registration and query table for a pull's source (JHE: from its EhrVendor row by
the source's vendor name). Raises KeyError when the vendor is no longer set up."""
BackendFactory = Callable[[BackendName, PatientAccessSettings], StorageBackend]
"""A backend built for one attempt of one delivery, from that attempt's settings and the
backend's own, read now. Raising (the backend's settings cannot be used) fails that attempt of
that delivery, cause `configuration`; the job's other deliveries are not touched."""


@dataclass(frozen=True)
class Deps:
    """The worker's collaborators. A frozen dataclass, not a pydantic model: it holds Protocols
    and callables, there is nothing to validate or serialise."""

    jobs: JobStore
    spool: Spool
    settings_provider: SettingsProvider
    source_settings: SourceSettingsProvider
    backends: BackendFactory
    consent: ConsentCheck
    url_policy: UrlPolicy  # the host's choice, resolver included; the engine has no default
    clock: Callable[[], datetime] = utcnow
    http: requests.Session | None = None  # None: one per fetch, with the profile's retries
    connections: Connections | None = None  # None: tokens are not renewed and failed pulls not repeated


def run_job(lease: Lease, deps: Deps) -> RunOutcome:
    job = deps.jobs.get(lease.job_id)
    if job.status.terminal:
        return RunOutcome(job=job)
    job.runs += 1
    log = job_log(job, Phase.RUN)
    try:
        settings = deps.settings_provider()
    except (ValidationError, ValueError, KeyError) as e:
        # Nothing is lost: the next run reads the settings again, after the longest wait.
        _wait(job, deps, lease, f"settings not usable: {type(e).__name__}", FailureCause.CONFIGURATION)
        log.error("settings not usable (%s); will retry", type(e).__name__)
        return RunOutcome(job=job)
    if job.credentials.spool_key is None:
        job.credentials.spool_key = SecretStr(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
    handle = deps.spool.open(
        job.spool_ref or job.id, base64.urlsafe_b64decode(job.credentials.spool_key.get_secret_value())
    )
    deleted = False
    try:
        job.spool_ref = handle.ref
        job.retry_at = None
        deps.jobs.save(job, lease)
        _run_phases(job, handle, settings, deps, lease, log)
    except JobGone:
        deleted = True
        raise
    except LeaseLost:
        # Lost to another worker, who may be using this directory, or the row was deleted and
        # the heartbeat saw it first: only then is the directory this worker's to delete.
        deleted = job_gone(deps.jobs, job.id)
        if deleted:
            raise JobGone(job.id) from None
        raise
    finally:
        handle.close()
        if deleted:
            log.warning("the pull was deleted; deleting its working directory")
            deps.spool.delete(handle.ref)
    # Still retrying after a whole run: a delivery failed and is due another attempt. The
    # runner keeps the job until then, so the retry finds the files this run fetched.
    retrying = job.status is JobStatus.RETRYING
    return RunOutcome(job=job, delivery_retry_at=job.retry_at if retrying else None)


def _run_phases(
    job: Job, handle: SpoolHandle, settings: PatientAccessSettings, deps: Deps, lease: Lease, log: JobLog
) -> None:
    if job.runs > 1 and not _spool_intact(job, handle, deps, lease, log):
        return
    if job.retry_of is not None and job.status is JobStatus.QUEUED and not _still_consented(job, deps, lease, log):
        return
    if job.status in (JobStatus.QUEUED, JobStatus.FETCHING):
        _fetch(job, handle, settings, deps, lease)
    lease.check()
    if job.status in (JobStatus.FETCHED, JobStatus.DELIVERING, JobStatus.RETRYING):
        _deliver(job, handle, settings, deps, lease)


def _wait(job: Job, deps: Deps, lease: Lease, failure: str, cause: FailureCause) -> None:
    """Leave the job as it is, to be picked up again after the longest retry wait."""
    job.failure, job.failure_kind, job.failure_cause = failure, FailureKind.RETRY_LATER, cause
    job.retry_at = deps.clock() + RETRY_WAITS[-1]
    deps.jobs.save(job, lease)


def _spool_intact(job: Job, handle: SpoolHandle, deps: Deps, lease: Lease, log: JobLog) -> bool:
    """On resume, never trust the row's "ok" marks over the working directory: a machine that died
    may have taken a local-disk directory with it. Lost types are refetched while the token
    lives; once it has expired the job fails rather than delivering a silently incomplete pull."""
    expected: dict[str, int] = {}
    for o in job.outcomes:
        if o.status is OutcomeStatus.OK:
            expected[o.resource_type] = expected.get(o.resource_type, 0) + o.count
    held = handle.index()
    lost = sorted(t for t, n in expected.items() if n and held.types.get(t, 0) != n)
    lost_blobs = frozenset(r.blob_id for r in job.documents.stored if r.blob_id not in held.blobs)
    if not lost and not lost_blobs:
        return True
    if _token(job, deps, lease) is not None:
        log.warning("working directory lost for %d types and %d documents; refetching", len(lost), len(lost_blobs))
        job.status = JobStatus.FETCHING
        for o in job.outcomes:
            if o.resource_type in lost:
                o.reset()
        for t in lost:
            handle.reset_type(t)
        if lost_blobs:
            job.documents.forget(lost_blobs)
            job.documents.status = OutcomeStatus.PENDING
        deps.jobs.save(job, lease)
        return True
    _fail_terminal(
        job,
        deps,
        lease,
        "The downloaded records were lost before they could be delivered and the authorization has expired. "
        "Please connect again.",
        FailureKind.RECONNECT,
        FailureCause.AUTHORIZATION,
    )
    return False


def _still_consented(job: Job, deps: Deps, lease: Lease, log: JobLog) -> bool:
    """A repeat pull asks the consent check before it touches the EHR, not only before delivery:
    a participant who withdrew since the failed pull is not fetched at all."""
    try:
        job.participant = deps.consent(job)
    except ConsentWithdrawn as e:
        _consent_withdrawn(job, deps, lease, log, str(e))
        return False
    except LeaseLost:
        raise
    except Exception as e:  # noqa: BLE001 - undecided: the check runs again before delivery
        log_failure(log, "consent check before a repeat pull failed", e)
    return True


def _renew(job: Job, deps: Deps, lease: Lease) -> SecretStr | None:
    """A new access token from the job's connection, saved on the job. None without one."""
    if deps.connections is None or job.connection_id is None:
        return None
    renewed = deps.connections.renew(job.connection_id)
    if renewed is None:
        return None
    job.credentials.ehr_access_token, job.token_expires_at = renewed.access_token, renewed.expires_at
    deps.jobs.save(job, lease)
    job_log(job, Phase.FETCH).info("access token renewed")
    return renewed.access_token


def _token(job: Job, deps: Deps, lease: Lease) -> SecretStr | None:
    """The job's access token while it lives, else a renewed one, else None."""
    if job.token_live(deps.clock()):
        return job.credentials.ehr_access_token
    return _renew(job, deps, lease)


def _renewed_pair(job: Job, deps: Deps, lease: Lease) -> tuple[SecretStr, datetime] | None:
    token = _renew(job, deps, lease)
    return (token, job.token_expires_at) if token is not None and job.token_expires_at is not None else None


def _fetch(job: Job, handle: SpoolHandle, settings: PatientAccessSettings, deps: Deps, lease: Lease) -> None:
    log = job_log(job, Phase.FETCH)
    token = _token(job, deps, lease) if job.source.ehr_patient_id is not None else None
    if token is None:
        _fail_terminal(job, deps, lease, AUTHORIZATION_ENDED, FailureKind.RECONNECT, FailureCause.AUTHORIZATION)
        return
    try:
        source_settings = deps.source_settings(job.source)
    except KeyError:
        _fail_terminal(
            job,
            deps,
            lease,
            f"{job.source.brand_name} is not available for connection any more.",
            FailureKind.CONTACT_STUDY,
            FailureCause.CONFIGURATION,
            retry=False,
        )
        return
    job.status = JobStatus.FETCHING
    deps.jobs.save(job, lease)
    client = FhirClient(
        job.source.iss,
        token,
        source_settings.fetch,
        job.token_expires_at,
        deps.clock,
        deps.http,
        lease,
        policy=deps.url_policy,
        renew=(lambda: _renewed_pair(job, deps, lease)) if deps.connections and job.connection_id else None,
    )
    save = lambda: deps.jobs.save(job, lease)  # noqa: E731 - a closure over the job, passed down
    try:
        complete = fetch_resources(job, handle, source_settings, client, save, log)
        if not complete:
            job.documents.status = OutcomeStatus.ERROR
            job.documents.error = "authorization ended before documents were fetched"
        elif not any(b in KEEPS_DOCUMENTS for b in job.backends):
            # Fetch follows storage: no backend on this job keeps documents, so none are downloaded.
            job.documents.status = OutcomeStatus.SKIPPED
        elif job.documents.status is not OutcomeStatus.OK:
            complete = fetch_documents(
                job, handle, source_settings.fetch.documents, settings.documents, client, save, log
            )
    except LeaseLost:
        raise
    except FetchAborted as e:
        _fail_terminal(job, deps, lease, str(e), FailureKind.RECONNECT, FailureCause.AUTHORIZATION)
        return
    except Exception as e:  # noqa: BLE001 - a bug or an outage; do not retry the EHR
        log_failure(log, "fetch failed", e)
        _fail_terminal(
            job, deps, lease, "The download failed. Please connect again.", FailureKind.RECONNECT, FailureCause.JHE
        )
        return
    if not complete:
        # All or nothing: part of a record delivered as if it were the whole would mislead.
        _fail_terminal(job, deps, lease, AUTHORIZATION_ENDED, FailureKind.RECONNECT, FailureCause.AUTHORIZATION)
        return
    # The token stays (encrypted) until the job finishes: if the working directory is lost before
    # delivery, a live token means a refetch instead of asking the patient to sign in again.
    job.status = JobStatus.FETCHED
    deps.jobs.save(job, lease)
    log.info("fetched %d resources in %d requests", sum(o.count for o in job.outcomes), client.requests)


class _Progress:
    """A destination's report of an upload in flight, recorded on the delivery so a dead
    process's upload is aborted by the next run."""

    def __init__(self, job: Job, delivery: Delivery, deps: Deps, lease: Lease) -> None:
        self.job, self.delivery, self.deps, self.lease = job, delivery, deps, lease

    def started(self, upload: PendingUpload) -> None:
        self.delivery.pending_uploads.append(upload)
        self.deps.jobs.save(self.job, self.lease)

    def ended(self, upload: PendingUpload) -> None:
        self.delivery.pending_uploads = [u for u in self.delivery.pending_uploads if u != upload]
        self.deps.jobs.save(self.job, self.lease)

    def check(self) -> None:
        self.lease.check()


def _deliver(job: Job, handle: SpoolHandle, settings: PatientAccessSettings, deps: Deps, lease: Lease) -> None:
    log = job_log(job, Phase.DELIVER)
    job.status, job.failure, job.failure_kind, job.failure_cause = JobStatus.DELIVERING, None, None, None
    deps.jobs.save(job, lease)
    pending = [d for d in job.deliveries if not d.status.settled]
    if not pending:
        _settle(job, deps, lease, log)
        return
    if any(d.backend in KEEPS_DOCUMENTS for d in pending):
        _verify_documents(job, handle, log)
        deps.jobs.save(job, lease)
    for delivery in pending:
        lease.check()
        # Counted before the consent check and the backend's settings, so a failure there
        # counts towards the limit too.
        delivery.attempts += 1
        try:
            job.participant = deps.consent(job)
        except ConsentWithdrawn as e:
            _consent_withdrawn(job, deps, lease, log, str(e))
            return
        except LeaseLost:
            raise
        except Exception as e:  # noqa: BLE001 - a check that cannot decide counts as a failed attempt
            _attempt_failed(job, delivery, deps, lease, log, FailureCause.JHE, e)
            continue
        try:
            backend = deps.backends(delivery.backend, settings)
        except Exception as e:  # noqa: BLE001 - settings this backend cannot use
            _attempt_failed(job, delivery, deps, lease, log, FailureCause.CONFIGURATION, e)
            continue
        backend.clean_up(delivery)
        delivery.status, delivery.failure, delivery.failure_cause = DeliveryStatus.DELIVERING, None, None
        delivery.started_at = delivery.started_at or deps.clock()
        deps.jobs.save(job, lease)
        try:
            receipt = backend.deliver(job, handle, _Progress(job, delivery, deps, lease))
        except LeaseLost:
            raise
        except DeliveryFailed as e:
            _attempt_failed(job, delivery, deps, lease, log, e.cause, e)
            continue
        except Exception as e:  # noqa: BLE001 - the working directory still has the data; retry later
            _attempt_failed(job, delivery, deps, lease, log, FailureCause.JHE, e)
            continue
        delivery.status, delivery.receipt, delivery.finished_at = DeliveryStatus.DONE, receipt, deps.clock()
        deps.jobs.save(job, lease)
        log.info("delivered to %s", delivery.backend.value)
    _settle(job, deps, lease, log)


def _verify_documents(job: Job, handle: SpoolHandle, log: JobLog) -> None:
    """Read every stored document back before rendering: one that no longer decrypts or matches
    its digest is recorded as skipped and left out, instead of failing the whole delivery halfway
    through the stream (where nothing can be taken back). Costs a second read of the documents."""
    for r in list(job.documents.stored):
        digest, size = hashlib.sha256(), 0
        try:
            for chunk in handle.iter_blob(r.blob_id):
                digest.update(chunk)
                size += len(chunk)
            intact = digest.hexdigest() == r.sha256 and size == r.size
        except Exception:  # noqa: BLE001 - any failure to read it back is the same verdict
            intact = False
        if not intact:
            job.documents.record(
                r.model_copy(update={"result": DocumentResult.SKIPPED, "reason": SkipReason.SPOOL_CORRUPT})
            )
            log.warning("a stored document failed verification and is left out (%s)", r.source.value)


def _attempt_failed(
    job: Job, delivery: Delivery, deps: Deps, lease: Lease, log: JobLog, cause: FailureCause, e: Exception
) -> None:
    """One backend's attempt failed: the delivery retries, or ends after the last attempt. What is
    recorded and logged is a `DeliveryFailed`'s message, which a backend builds from an
    exception's type or a store's fixed error code and never from what a server or a record
    said; for any other exception, its type only, since its message may quote a record."""
    what = str(e) if isinstance(e, DeliveryFailed) else type(e).__name__
    attempts = delivery.attempts
    log.error("%s delivery attempt %d failed: %s (%s)", delivery.backend.value, attempts, what, cause.value)
    delivery.failure_cause = cause
    if attempts >= MAX_DELIVERY_ATTEMPTS:
        delivery.status, delivery.finished_at = DeliveryStatus.FAILED, deps.clock()
        delivery.failure = f"delivery failed after {attempts} attempts ({what})"
    else:
        delivery.status = DeliveryStatus.RETRYING
        delivery.failure = f"delivery failed, will retry ({what})"
    deps.jobs.save(job, lease)


def _consent_withdrawn(job: Job, deps: Deps, lease: Lease, log: JobLog, message: str) -> None:
    """Nothing more is delivered. What an earlier backend already holds stays: nothing is rolled back."""
    now = deps.clock()
    for d in job.deliveries:
        if not d.status.settled:
            d.status, d.finished_at = DeliveryStatus.FAILED, now
            d.failure, d.failure_cause = "not delivered: consent withdrawn", FailureCause.CONSENT_WITHDRAWN
    _fail_terminal(job, deps, lease, message, FailureKind.CONSENT_WITHDRAWN, FailureCause.CONSENT_WITHDRAWN)


def _settle(job: Job, deps: Deps, lease: Lease, log: JobLog) -> None:
    """The job's status follows from its deliveries: all done is done; any failed for good is
    failed; otherwise it is retrying, and waits for the retry that is due soonest."""
    failed = [d for d in job.deliveries if d.status is DeliveryStatus.FAILED]
    retrying = [d for d in job.deliveries if d.status is DeliveryStatus.RETRYING]
    if failed:
        first = failed[0]
        _fail_terminal(
            job, deps, lease, COULD_NOT_DELIVER, FailureKind.CONTACT_STUDY, first.failure_cause or FailureCause.JHE
        )
        return
    if not retrying:
        job.status = JobStatus.DONE
        log.info("done: delivered to %s", ", ".join(d.backend.value for d in job.deliveries))
        _finish(job, deps, lease)
        if deps.connections is not None:
            deps.connections.after_success(job)
        return
    first = retrying[0]
    wait = RETRY_WAITS[min(max(d.attempts for d in retrying), len(RETRY_WAITS)) - 1]
    job.status, job.failure_kind, job.failure_cause = JobStatus.RETRYING, FailureKind.RETRY_LATER, first.failure_cause
    job.failure = f"{first.backend.value}: {first.failure}"
    job.retry_at = deps.clock() + wait
    deps.jobs.save(job, lease)
    log.warning("retrying %s in %d s", ", ".join(d.backend.value for d in retrying), int(wait.total_seconds()))


def _fail_terminal(
    job: Job, deps: Deps, lease: Lease, reason: str, kind: FailureKind, cause: FailureCause, *, retry: bool = True
) -> None:
    """End the job. With a connection, a failure a repeat pull may fix schedules one, and the
    patient is then told it will be tried again (RETRY_LATER); `retry=False` when it cannot."""
    lease.check()  # a worker that lost the lease must not schedule a retry for the new owner's job
    if deps.connections is not None and deps.connections.after_failure(job, kind, retry):
        reason, kind = f"{reason} (a repeat pull is scheduled)", FailureKind.RETRY_LATER
    job.status, job.failure, job.failure_kind, job.failure_cause = JobStatus.FAILED, reason, kind, cause
    job_log(job, Phase.END).warning("failed (%s, %s)", kind.value, cause.value)
    _finish(job, deps, lease)


def _finish(job: Job, deps: Deps, lease: Lease) -> None:
    """Terminal. Erased: the credentials (which crypto-shreds anything the working directory left
    behind), the hospital's patient id, the document list (its counts stay) and the working
    directory, once deleted. The fenced save comes first: a worker that lost the lease must not
    delete the directory the new owner is using. A directory whose delete fails is unreferenced
    from then on, and the sweep removes it."""
    spool_ref, job.spool_ref = job.spool_ref, None
    job.erase()
    job.retry_at = None
    job.finished_at = deps.clock()
    deps.jobs.save(job, lease)
    if spool_ref:
        deps.spool.delete(spool_ref)
