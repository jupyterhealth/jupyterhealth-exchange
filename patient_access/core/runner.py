"""JobRunner: claim, lease, run, release, so the web thread and the cron sweep never run the same
job at once, and anything a dead process dropped is picked up again.

The lease is short and kept alive by a heartbeat while the job runs. A process that dies however
it dies (SIGKILL, OOM, a machine stop, the dev server's reloader child) stops renewing, the lease
expires within `lease`, and the next sweep resumes the job by phase. Graceful exits also release
at once (`release_all`, registered with atexit by JHE). Workers share nothing but the row, so the
lease is the only coordination; `lease.py` says how writes are fenced by it.

The fetched files are on the disk of the process that fetched them, so that process also runs
the delivery retries: when a run ends with a delivery due another attempt, the runner keeps the
lease and waits for it (`_hold`), in the web thread and in the sweep alike. A job handed to a
different worker instead (this process died or shut down) finds no files there and fetches again
while the hospital's token lives. The wait for settings that cannot be used is open-ended and is
not held: that job is released and the sweep comes back to it.

A wait that ends early (the lease was lost, or the process is shutting down) leaves the files
where they are: after a restart in the same container the next run can still use them. Only a
job deleted during the wait has its working directory deleted, as the pipeline does for a job
deleted while it runs: nobody will run it again. The runner finds that out when the heartbeat
ends the wait, or when the retry starts and there is no row to load (the pipeline has not
opened the directory by then, so it is not the one to delete it).

A run that raises out of the pipeline is a crash. Crashes are counted on the row, and a job that
crashes `MAX_CRASHES` times is ended, so one broken job can never block the others: a sweep also
visits each runnable job at most once.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from datetime import UTC, datetime, timedelta

from .interfaces import AuthAttemptStore, JobGone, JobStore, JobUnreadable, Spool, job_gone
from .lease import Lease, LeaseLost
from .log import lease_log, log, log_failure
from .models import Job, JobId, RunOutcome
from .vocab import FailureCause

DEFAULT_LEASE = timedelta(seconds=60)
SPOOL_MAX_AGE = timedelta(hours=6)  # an unreferenced working directory this old is deleted
ATTEMPT_MAX_AGE = timedelta(days=1)  # expired auth attempts are deleted after this
MAX_CRASHES = 3  # runs that raised out of the pipeline before the job is ended
HOLD_CHECK = timedelta(seconds=1)  # how often a job held for a delivery retry checks its lease
SWEEP_WORKERS = 4  # jobs one sweep runs at once
SWEEP_POLL = timedelta(seconds=10)  # how often a sweep that is still running looks for newly due jobs
CLEAN_EVERY = timedelta(hours=1)  # the web process's timer for deleting unreferenced working directories


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{threading.get_ident()}"


def utcnow() -> datetime:
    return datetime.now(UTC)


LAPSE_MARGIN = 1 / 6  # of the lease: a worker gives up this much before the database would


class _Heartbeat:
    """Renews one lease every `period / 3` until stopped. A renewal that fails (the database
    unreachable) is retried, and the lease is cancelled a margin before it would really lapse
    (never after: a stale worker must be stopped before a new owner can start, since the two
    may share a working directory), or as soon as the row turns out to belong to another worker."""

    def __init__(
        self,
        jobs: JobStore,
        lease: Lease,
        period: timedelta,
        on_thread_exit: Callable[[], None],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop,
            args=(jobs, lease, period, on_thread_exit, monotonic),
            name=f"pa-lease-{lease.job_id[:8]}",
            daemon=True,
        )

    def _loop(
        self,
        jobs: JobStore,
        lease: Lease,
        period: timedelta,
        on_thread_exit: Callable[[], None],
        monotonic: Callable[[], float],
    ) -> None:
        log = lease_log(lease.job_id)
        seconds = period.total_seconds()
        give_up_after = seconds * (1 - LAPSE_MARGIN)
        renewed_at = monotonic()
        wait = seconds / 3
        try:
            while not self._stop.wait(wait):
                try:
                    held = jobs.renew(lease.job_id, lease.worker, period)
                except Exception as e:  # noqa: BLE001 - retried below until the margin
                    unrenewed = monotonic() - renewed_at
                    if unrenewed >= give_up_after:
                        log_failure(log, "lease could not be renewed in time; stopping", e)
                        lease.cancel()
                        return
                    log.warning("lease renewal failed (%s); retrying", type(e).__name__)
                    on_thread_exit()  # drop a broken connection, so the retry opens a fresh one
                    wait = min(seconds / 3, give_up_after - unrenewed)  # wake at the margin, not past it
                    continue
                wait = seconds / 3
                if not held:
                    log.warning("lease no longer held (another worker has the job, or it was deleted); stopping")
                    lease.cancel()
                    return
                renewed_at = monotonic()
        finally:
            on_thread_exit()

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


class JobRunner:
    def __init__(
        self,
        jobs: JobStore,
        spool: Spool,
        run_job: Callable[[Lease], RunOutcome],
        lease: timedelta = DEFAULT_LEASE,
        on_thread_exit: Callable[[], None] = lambda: None,
        worker: Callable[[], str] = worker_id,
        clock: Callable[[], datetime] = utcnow,
        wait: Callable[[float], bool] | None = None,
    ) -> None:
        """`spool`: where `run_job` keeps a job's files, for deleting those of a job that was
        deleted while the runner held it between delivery attempts. `on_thread_exit`: cleanup
        for a thread the runner started (Django: close the thread's database connection).
        `clock` and `wait` are for that hold: `wait(seconds)` sleeps and returns True when the
        process is shutting down."""
        self.jobs = jobs
        self.spool = spool
        self.run_job = run_job
        self.lease = lease
        self.on_thread_exit = on_thread_exit
        self.worker = worker
        self.clock = clock
        self._active: dict[JobId, Lease] = {}
        self._lock = threading.Lock()
        self._shutdown = threading.Event()
        self._wait = wait or self._shutdown.wait

    def _run_leased(self, lease: Lease) -> None:
        log = lease_log(lease.job_id)
        with self._lock:
            self._active[lease.job_id] = lease
        held: Job | None = None  # the job as its last run left it, while its files are kept for a retry
        try:
            with _Heartbeat(self.jobs, lease, self.lease, self.on_thread_exit):
                while (outcome := self.run_job(lease)).delivery_retry_at is not None:
                    held = outcome.job
                    log.info("a delivery failed; keeping the job and its files until the retry")
                    if not self._hold(lease, outcome.delivery_retry_at):
                        self._leave_hold(lease, held)
                        break
        except LeaseLost:
            log.warning("lease lost while running; another worker has the job")
        except JobGone:
            log.warning("the pull was deleted while it ran; stopped")
            if held is not None:  # deleted during the wait, and found out by the retry
                self._delete_files(held)
        except JobUnreadable as e:
            log.error("the job cannot be loaded (%s); ending it", e.cause.value)
            self._end(lease, str(e), e.cause)
        except Exception as e:  # noqa: BLE001 - a crash: counted, and the job ended after MAX_CRASHES
            log_failure(log, "run failed", e)
            self._count_crash(lease)
        finally:
            with self._lock:
                self._active.pop(lease.job_id, None)
            self.jobs.release(lease.job_id, lease.worker)

    def _hold(self, lease: Lease, until: datetime) -> bool:
        """Keep the job between two delivery attempts: the lease stays (the heartbeat renews it)
        and so do the fetched files, which only this process's disk has. True when `until` came
        and the retry should run here; False when the lease was cancelled or the process is
        shutting down first."""
        while (remaining := (until - self.clock()).total_seconds()) > 0:
            if lease.cancelled or self._wait(min(remaining, HOLD_CHECK.total_seconds())):
                return False
        return not (lease.cancelled or self._shutdown.is_set())

    def _leave_hold(self, lease: Lease, job: Job) -> None:
        """A hold that ended before the retry was due. The files stay for whoever runs the job
        next, unless the lease went because the job was deleted: then nobody will, no step of
        the pipeline is coming to find that out, and the directory is this worker's to delete."""
        log = lease_log(lease.job_id)
        if not (lease.cancelled and job_gone(self.jobs, lease.job_id)):
            log.info("stopped waiting for the delivery retry; the sweep takes the job from here")
            return
        log.warning("the pull was deleted while it waited for a delivery retry")
        self._delete_files(job)

    def _delete_files(self, job: Job) -> None:
        """Delete the working directory of a deleted job this runner was keeping. Never raises:
        a directory that stays is deleted by age, and a deleted job is not a crash."""
        log = lease_log(job.id)
        log.info("deleting the deleted pull's working directory")
        try:
            self.spool.delete(job.spool_ref or job.id)
        except Exception as e:  # noqa: BLE001 - the cleanup deletes it by age instead
            log_failure(log, "the working directory could not be deleted", e)

    def _end(self, lease: Lease, failure: str, cause: FailureCause) -> None:
        log = lease_log(lease.job_id)
        try:
            self.jobs.fail_unloaded(lease, failure, cause)
        except LeaseLost:
            log.warning("lease lost before the job could be ended")
        except Exception as e:  # noqa: BLE001 - the next sweep finds it again
            log_failure(log, "the job could not be ended", e)

    def _count_crash(self, lease: Lease) -> None:
        log = lease_log(lease.job_id)
        try:
            crashes = self.jobs.record_crash(lease)
            if crashes >= MAX_CRASHES:
                self.jobs.fail_unloaded(
                    lease, f"stopped after {crashes} runs that failed unexpectedly", FailureCause.JHE
                )
                log.error("ended after %d crashes", crashes)
        except LeaseLost:
            log.warning("lease lost before the crash was recorded")
        except Exception as e:  # noqa: BLE001 - the next sweep counts it again
            log_failure(log, "crash could not be recorded", e)

    def run(self, job_id: JobId) -> bool:
        """Run one named job if it can be claimed. False when it is leased elsewhere or terminal."""
        worker = self.worker()
        if not self.jobs.claim(job_id, worker, self.lease):
            lease_log(job_id).info("not claimed (leased elsewhere or terminal)")
            return False
        self._run_leased(Lease(job_id=job_id, worker=worker))
        return True

    def _run_in_pool(self, lease: Lease) -> None:
        try:
            self._run_leased(lease)
        except Exception as e:  # noqa: BLE001 - nothing reads a pool thread's exception
            log_failure(lease_log(lease.job_id), "run could not be closed out", e)
        finally:
            self.on_thread_exit()

    def drain(self, workers: int = SWEEP_WORKERS, poll: timedelta = SWEEP_POLL) -> int:
        """Run every runnable job, up to `workers` at once, each in a thread of its own. While
        any is still running (a job held for a delivery retry keeps its slot for minutes), look
        every `poll` for jobs that have become runnable and put them in the free slots. Returns
        how many ran. A job is visited at most once, so one that stays runnable (it failed, or
        is waiting on something) can never hold up the jobs behind it."""
        worker = self.worker()
        seen: frozenset[JobId] = frozenset()
        running: set[Future[None]] = set()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pa-sweep") as pool:
            while True:
                running = {f for f in running if not f.done()}
                while len(running) < workers and not self._shutdown.is_set():
                    job_id = self.jobs.claim_next(worker, self.lease, seen)
                    if job_id is None:
                        break
                    seen |= {job_id}
                    running.add(pool.submit(self._run_in_pool, Lease(job_id=job_id, worker=worker)))
                if not running:
                    return len(seen)
                futures_wait(running, timeout=poll.total_seconds(), return_when=FIRST_COMPLETED)

    def release_all(self) -> None:
        """For graceful shutdown: end every hold, stop every running job at its next step, and
        release every lease this process holds, so another worker can take the jobs at once."""
        self._shutdown.set()
        with self._lock:
            active = list(self._active.values())
            self._active.clear()
        for lease in active:
            lease.cancel()
            try:
                self.jobs.release(lease.job_id, lease.worker)
            except Exception as e:  # noqa: BLE001 - best effort at shutdown
                log_failure(lease_log(lease.job_id), "lease release at exit failed", e)


def sweep(
    jobs: JobStore,
    spool: Spool,
    attempts: AuthAttemptStore | None = None,
    spool_max_age: timedelta = SPOOL_MAX_AGE,
    attempt_max_age: timedelta = ATTEMPT_MAX_AGE,
) -> tuple[list[str], int]:
    """Garbage collection: working directories no live job refers to, and long-expired auth attempts."""
    gone = spool.sweep(jobs.live_spool_refs(), spool_max_age)
    swept = attempts.sweep(attempt_max_age) if attempts is not None else 0
    return gone, swept


class SpoolCleaner:
    """Deletes this process's working directories that no live job refers to. A directory is on
    the disk of the process that fetched into it, so every process that runs pulls cleans its
    own: the sweep command each time it runs, the web process after each pull and on a timer
    (a directory left by a pull another worker finished is found only by age)."""

    def __init__(
        self,
        jobs: JobStore,
        spool: Spool,
        max_age: timedelta = SPOOL_MAX_AGE,
        every: timedelta = CLEAN_EVERY,
        on_thread_exit: Callable[[], None] = lambda: None,
    ) -> None:
        self.jobs = jobs
        self.spool = spool
        self.max_age = max_age
        self.every = every
        self.on_thread_exit = on_thread_exit
        self._lock = threading.Lock()
        self._started = False
        self._stop = threading.Event()

    def clean(self) -> list[str]:
        """Delete what no live job refers to. Never raises: cleanup must not fail a pull."""
        try:
            gone = self.spool.sweep(self.jobs.live_spool_refs(), self.max_age)
        except Exception as e:  # noqa: BLE001 - tried again after the next pull, or by the timer
            log_failure(log, "working directory cleanup failed", e)
            return []
        if gone:
            log.info("deleted %d unreferenced working director(ies)", len(gone))
        return gone

    def start(self) -> None:
        """Start the timer, once. For the first pull, not for startup: building the runner
        starts no thread and touches no database."""
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._loop, name="pa-spool-cleaner", daemon=True).start()

    def _loop(self) -> None:
        while not self._stop.wait(self.every.total_seconds()):
            self.clean()
            self.on_thread_exit()

    def stop(self) -> None:
        self._stop.set()
