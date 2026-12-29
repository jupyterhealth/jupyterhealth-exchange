"""The runner's lease: claim, heartbeat, release, crashes, the sweep."""

import threading
import time
from datetime import timedelta

import pytest

from patient_access.core.interfaces import JobGone
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import JobStatus, RunOutcome
from patient_access.core.runner import LAPSE_MARGIN, MAX_CRASHES, JobRunner, SpoolCleaner, _Heartbeat, sweep
from patient_access.core.vocab import FailureCause, FailureKind
from patient_access.dispatch.thread import ThreadDispatcher
from patient_access.testing.memory import MemoryAttemptStore, MemoryJobStore, MemorySpool

from .helpers import Clock, job


def ran(jobs, lease, status=None):
    """What a run hands the runner: the job as stored, moved to `status` first when given."""
    j = jobs.get(lease.job_id)
    if status is not None:
        j.status = status
        jobs.save(j, lease)
    return RunOutcome(job=j)


def test_a_leased_job_cannot_be_claimed_by_another_worker():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    assert jobs.claim(j.id, "a", timedelta(seconds=60))
    assert not jobs.claim(j.id, "b", timedelta(seconds=60))
    assert jobs.claim_next("b", timedelta(seconds=60)) is None
    jobs.release(j.id, "a")
    assert jobs.claim_next("b", timedelta(seconds=60)) == j.id


def test_an_expired_lease_is_free_again():
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    jobs.claim(j.id, "dead", timedelta(seconds=60))
    clock.advance(seconds=61)
    assert jobs.claim_next("sweep", timedelta(seconds=60)) == j.id


def test_a_job_waiting_for_its_retry_is_not_claimed_before_then():
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    lease = jobs.lease_for(j.id, "w")
    held = jobs.get(j.id)
    held.status, held.retry_at = JobStatus.RETRYING, clock() + timedelta(minutes=5)
    jobs.save(held, lease)
    jobs.release(j.id, "w")
    assert jobs.claim_next("sweep", timedelta(seconds=60)) is None
    clock.advance(minutes=5)
    assert jobs.claim_next("sweep", timedelta(seconds=60)) == j.id


def test_claim_next_skips_the_jobs_it_is_told_to():
    jobs = MemoryJobStore(Clock())
    first, second = jobs.create(job("j1")), jobs.create(job("j2"))
    assert jobs.claim_next("w", timedelta(seconds=60), frozenset({first.id})) == second.id


def test_a_stale_save_cannot_overwrite_the_new_owner():
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    stale = jobs.lease_for(j.id, "web", timedelta(seconds=60))
    clock.advance(seconds=61)
    fresh = jobs.lease_for(j.id, "cron", timedelta(seconds=60))
    done = jobs.get(j.id)
    done.status = JobStatus.DONE
    jobs.save(done, fresh)
    late = jobs.get(j.id)
    late.status = JobStatus.FAILED
    with pytest.raises(LeaseLost):
        jobs.save(late, stale)
    assert jobs.get(j.id).status is JobStatus.DONE


def test_run_releases_the_lease_and_counts_a_crash_when_the_job_raises():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())

    def explode(lease):
        raise RuntimeError("bug")

    runner = JobRunner(jobs, MemorySpool(), explode, lease=timedelta(seconds=60), worker=lambda: "w")
    assert runner.run(j.id)
    assert jobs.crashes[j.id] == 1
    assert jobs.claim(j.id, "other", timedelta(seconds=60))


def test_a_job_that_keeps_crashing_is_ended_as_jhes_fault_with_its_credentials_cleared():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())

    def explode(lease):
        raise ValueError("the row no longer validates")

    runner = JobRunner(jobs, MemorySpool(), explode, worker=lambda: "w")
    for _ in range(MAX_CRASHES):
        runner.run(j.id)
    ended = jobs.get(j.id)
    assert ended.status is JobStatus.FAILED and ended.failure_kind is FailureKind.CONTACT_STUDY
    assert ended.failure_cause is FailureCause.JHE
    assert ended.credentials.ehr_access_token is None
    assert not runner.run(j.id)  # terminal: never claimed again


def test_one_crashing_job_never_holds_up_the_others():
    """The oldest job raises every time; the sweep still reaches the job behind it, and after
    MAX_CRASHES sweeps the broken one is ended."""
    jobs = MemoryJobStore(Clock())
    poison, victim = jobs.create(job("j1")), jobs.create(job("j2"))
    visited = []

    def run(lease):
        visited.append(lease.job_id)
        if lease.job_id == poison.id:
            raise KeyError("blob")
        return ran(jobs, lease, JobStatus.DONE)

    runner = JobRunner(jobs, MemorySpool(), run)
    assert runner.drain() == 2  # each once
    assert jobs.get(victim.id).status is JobStatus.DONE
    for _ in range(MAX_CRASHES - 1):
        runner.drain()
    assert jobs.get(poison.id).status is JobStatus.FAILED
    assert runner.drain() == 0 and visited.count(poison.id) == MAX_CRASHES


def test_the_heartbeat_renews_the_lease_while_the_job_runs():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    renewed = threading.Event()
    original = jobs.renew

    def renew(job_id, worker, lease):
        renewed.set()
        return original(job_id, worker, lease)

    jobs.renew = renew

    def slow(lease):
        assert renewed.wait(timeout=5)
        return ran(jobs, lease)

    runner = JobRunner(jobs, MemorySpool(), slow, lease=timedelta(seconds=0.3), worker=lambda: "w")
    assert runner.run(j.id) and renewed.is_set()


def _beat(renew, period):
    """A heartbeat over a store whose renew is `renew`, on a fresh lease."""

    class Store:
        pass

    store = Store()
    store.renew = renew
    lease = Lease(job_id="j1", worker="w")
    return _Heartbeat(store, lease, period, lambda: None), lease


def test_the_heartbeat_cancels_at_once_when_the_row_has_a_new_owner():
    beat, lease = _beat(lambda *a: False, timedelta(seconds=0.15))
    with beat:
        deadline = time.monotonic() + 2
        while not lease.cancelled and time.monotonic() < deadline:
            time.sleep(0.01)
    assert lease.cancelled


def test_the_heartbeat_retries_a_failing_renewal_and_gives_up_a_margin_before_the_lease_lapses():
    """A worker that cannot renew must stop before the database frees the lease, never after: a
    new owner may share its working directory. With a 1.2 s lease the renewals come at 0.4 and
    0.8 s and the margin is at 1.0 s."""
    failures = []

    def unreachable(*args):
        failures.append(time.monotonic())
        raise ConnectionError("database down")

    period = timedelta(seconds=1.2)
    beat, lease = _beat(unreachable, period)
    started = time.monotonic()
    with beat:
        while not lease.cancelled and time.monotonic() < started + 3:
            time.sleep(0.005)
    cancelled_after = time.monotonic() - started
    assert lease.cancelled
    assert len(failures) >= 2  # retried, not given up on the first failure
    assert period.total_seconds() * (1 - LAPSE_MARGIN) - 0.05 <= cancelled_after < period.total_seconds()


def test_drain_runs_every_runnable_job_once():
    jobs = MemoryJobStore(Clock())
    ids = [jobs.create(job(f"j{i}")).id for i in range(3)]
    visited = []

    def finish(lease):
        visited.append(lease.job_id)
        return ran(jobs, lease, JobStatus.DONE)

    assert JobRunner(jobs, MemorySpool(), finish).drain() == 3 and sorted(visited) == sorted(ids)


def test_drain_visits_a_job_that_stays_runnable_once():
    jobs = MemoryJobStore(Clock())
    jobs.create(job())
    runner = JobRunner(jobs, MemorySpool(), lambda lease: ran(jobs, lease))
    assert runner.drain() == 1 and jobs.crashes == {}


def test_release_all_frees_what_the_process_holds():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    started, finish = threading.Event(), threading.Event()

    def blocking(lease):
        started.set()
        finish.wait(timeout=5)
        return ran(jobs, lease)

    runner = JobRunner(jobs, MemorySpool(), blocking, worker=lambda: "web")
    ThreadDispatcher(runner.run).dispatch(j.id)
    assert started.wait(timeout=5)
    runner.release_all()
    assert jobs.claim(j.id, "sweep", timedelta(seconds=60))
    finish.set()


def test_sweep_deletes_unreferenced_working_directories_and_old_attempts():
    jobs, spool = MemoryJobStore(Clock()), MemorySpool()
    live = jobs.create(job())
    live.spool_ref = "live"
    jobs.save(live, jobs.lease_for(live.id))
    spool.open("live", b"k" * 32)
    spool.open("orphan", b"k" * 32)
    gone, swept = sweep(jobs, spool, MemoryAttemptStore())
    assert gone == ["orphan"] and swept == 0


def test_two_workers_on_one_job_at_once_run_it_exactly_once():
    """The lease is the only shared structure: whichever claims first runs, the other is told no."""
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    gate = threading.Event()
    workers = []

    def slow(lease):
        workers.append(lease.worker)
        gate.wait(2)
        return ran(jobs, lease)

    results = {}

    def run_as(name):
        results[name] = JobRunner(jobs, MemorySpool(), slow, lease=timedelta(seconds=60), worker=lambda: name).run(j.id)

    threads = [threading.Thread(target=run_as, args=(name,)) for name in ("a", "b")]
    for t in threads:
        t.start()
    time.sleep(0.1)
    gate.set()
    for t in threads:
        t.join(timeout=5)
    assert sorted(results.values()) == [False, True] and len(workers) == 1


def test_runner_lines_carry_the_job_id_for_structured_handlers(caplog):
    """Every line the runner writes goes through JobLog: the job id in `extra` and the message."""
    import logging

    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())

    def explode(lease):
        raise RuntimeError("bug")

    with caplog.at_level(logging.INFO, logger="patient_access"):
        JobRunner(jobs, MemorySpool(), explode, lease=timedelta(seconds=60), worker=lambda: "w").run(j.id)
    lines = [r for r in caplog.records if r.name.startswith("patient_access")]
    assert lines
    assert all(getattr(r, "job_id", None) == j.id for r in lines)
    assert all(r.getMessage().startswith(f"job {j.id} [lease]") for r in lines)


# --- the hold between delivery attempts ------------------------------------------------------


def retrying(jobs, clock, runs, attempts=1, wait=timedelta(minutes=1)):
    """A run that fails its delivery `attempts` times, then delivers: each failure leaves the
    job retrying, due after `wait`, as the pipeline does."""

    def run(lease):
        runs.append(lease.worker)
        j = jobs.get(lease.job_id)
        failed = len(runs) <= attempts
        j.status = JobStatus.RETRYING if failed else JobStatus.DONE
        j.retry_at = clock() + wait if failed else None
        jobs.save(j, lease)
        return RunOutcome(job=j, delivery_retry_at=j.retry_at)

    return run


def test_a_job_whose_delivery_failed_is_kept_and_retried_by_the_same_worker_when_due():
    """The files are on this worker's disk: it keeps the lease through the wait and runs the
    retry itself, until the job is no longer waiting on a delivery."""
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    runs, waited, others = [], [], []

    def wait(seconds):
        waited.append(seconds)
        clock.advance(seconds=seconds)
        # Another worker looking for work, each time the wait wakes: at the last one the retry
        # is due, and only the lease keeps the job from it.
        others.append(jobs.claim_next("sweep", timedelta(seconds=60)))
        return False

    runner = JobRunner(
        jobs,
        MemorySpool(),
        retrying(jobs, clock, runs, attempts=2),
        lease=timedelta(hours=1),
        worker=lambda: "web",
        clock=clock,
        wait=wait,
    )
    assert runner.run(j.id)
    assert runs == ["web", "web", "web"] and jobs.get(j.id).status is JobStatus.DONE
    assert sum(waited) == pytest.approx(120) and max(waited) <= 1  # two waits of a minute, in short checks
    assert others and set(others) == {None}
    assert jobs.claim_next("sweep", timedelta(seconds=60)) is None  # done, and released


def test_shutdown_during_the_wait_releases_the_lease_and_does_not_run_the_job_again():
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    runs = []
    runner = JobRunner(
        jobs, MemorySpool(), retrying(jobs, clock, runs, wait=timedelta(minutes=5)), worker=lambda: "web", clock=clock
    )
    thread = threading.Thread(target=runner.run, args=(j.id,))
    thread.start()
    deadline = time.monotonic() + 5
    while not runs and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not jobs.claim(j.id, "sweep", timedelta(seconds=60))  # held while it waits
    runner.release_all()
    thread.join(timeout=5)
    assert not thread.is_alive() and runs == ["web"]
    held = jobs.get(j.id)
    assert held.status is JobStatus.RETRYING and held.retry_at == clock() + timedelta(minutes=5)
    assert jobs.claim(j.id, "sweep", timedelta(seconds=60))  # the sweep takes it from here


def test_a_lease_lost_during_the_wait_ends_it_without_another_run():
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    runs, leases = [], []
    inner = retrying(jobs, clock, runs)

    def run(lease):
        leases.append(lease)
        return inner(lease)

    def wait(seconds):
        leases[0].cancel()  # what the heartbeat does when the row has a new owner
        return False

    runner = JobRunner(jobs, MemorySpool(), run, lease=timedelta(hours=1), clock=clock, wait=wait)
    assert runner.run(j.id) and len(runs) == 1


FOLDER = "files-of-the-first-run"


def held_with_files(during, lease=timedelta(seconds=60), gone_at_retry=False):
    """One job whose run fetched into a folder and left a delivery to retry in five minutes,
    kept by its runner. `during(jobs, runner, lease)` is each wake of the wait, and what it
    returns is what the wait returns: True for a process shutting down. Returns the store, the
    spool, the job's id and the leases of the runs. A second run is the test's failure, unless
    `gone_at_retry`: then it finds no row to load, as the pipeline would."""
    clock = Clock()
    jobs, spool = MemoryJobStore(clock), MemorySpool()
    j = jobs.create(job())
    runs = []

    def run(lease):
        runs.append(lease)
        assert len(runs) == 1 or gone_at_retry
        held = jobs.get(lease.job_id)
        held.spool_ref = spool.open(FOLDER, b"").ref
        held.status, held.retry_at = JobStatus.RETRYING, clock() + timedelta(minutes=5)
        jobs.save(held, lease)
        return RunOutcome(job=held, delivery_retry_at=held.retry_at)

    runner = JobRunner(
        jobs,
        spool,
        run,
        lease=lease,
        worker=lambda: "web",
        clock=clock,
        wait=lambda seconds: during(jobs, runner, runs[0]),
    )
    assert runner.run(j.id)
    return jobs, spool, j.id, runs


def test_a_job_deleted_during_the_wait_has_its_folder_deleted_and_is_not_run_again(caplog):
    """No step of the pipeline is coming to find the row gone, and the delete may have run on
    another machine's disk: the worker that holds the files deletes them."""

    def deleted(jobs, runner, lease):
        jobs.delete(lease.job_id)  # its patient was deleted
        lease.cancel()  # what the heartbeat does when its renewal finds no row
        return False

    with caplog.at_level("WARNING", logger="patient_access"):
        jobs, spool, job_id, runs = held_with_files(deleted)
    assert spool.handles == {} and len(runs) == 1
    assert jobs.crashes == {} and "run failed" not in caplog.text
    assert "deleted while it waited" in caplog.text


def test_the_heartbeat_ends_the_wait_of_a_deleted_job():
    """The same, with nothing cancelling the lease but the runner's own heartbeat."""
    deadline = time.monotonic() + 5

    def deleted(jobs, runner, lease):
        jobs.delete(lease.job_id)
        time.sleep(0.01)
        return time.monotonic() > deadline  # a heartbeat that never notices: ended as a shutdown, files kept

    jobs, spool, job_id, runs = held_with_files(deleted, lease=timedelta(seconds=0.15))
    assert spool.handles == {} and len(runs) == 1 and jobs.crashes == {}


def test_a_job_deleted_during_the_wait_and_found_out_by_the_retry_has_its_folder_deleted(caplog):
    """Deleted in the seconds before the retry is due, the heartbeat has not looked yet: the
    retry finds no row, before the pipeline has opened the folder."""

    def deleted_unnoticed(jobs, runner, lease):
        jobs.delete(lease.job_id)
        jobs.clock.advance(minutes=5)  # the retry is due
        return False

    with caplog.at_level("WARNING", logger="patient_access"):
        jobs, spool, job_id, runs = held_with_files(deleted_unnoticed, gone_at_retry=True)
    assert spool.handles == {} and len(runs) == 2
    assert jobs.crashes == {} and "run failed" not in caplog.text


def test_a_lease_taken_by_another_worker_during_the_wait_leaves_the_folder():
    """The row is still there and the other worker may be using the folder: on one machine
    they share it."""

    def taken(jobs, runner, lease):
        jobs.clock.advance(seconds=61)  # the lease lapsed unrenewed
        assert jobs.claim(lease.job_id, "sweep", timedelta(seconds=60))
        lease.cancel()  # what the heartbeat does when the row has a new owner
        return False

    jobs, spool, job_id, runs = held_with_files(taken)
    assert FOLDER in spool.handles and len(runs) == 1 and jobs.crashes == {}
    assert not jobs.claim(job_id, "third", timedelta(seconds=60))  # the new owner still has it


def test_shutdown_during_the_wait_leaves_the_folder_for_the_next_run():
    """After a restart in the same container the files are still on its disk."""

    def shutdown(jobs, runner, lease):
        runner.release_all()
        return True

    jobs, spool, job_id, runs = held_with_files(shutdown)
    assert FOLDER in spool.handles and len(runs) == 1 and jobs.crashes == {}
    assert jobs.get(job_id).status is JobStatus.RETRYING
    assert jobs.claim(job_id, "sweep", timedelta(seconds=60))


def test_a_folder_that_cannot_be_deleted_does_not_turn_a_deleted_job_into_a_crash(caplog):
    def deleted(jobs, runner, lease):
        jobs.delete(lease.job_id)
        lease.cancel()
        runner.spool.delete = lambda ref: (_ for _ in ()).throw(OSError("disk"))
        return False

    with caplog.at_level("WARNING", logger="patient_access"):
        jobs, spool, job_id, runs = held_with_files(deleted)
    assert jobs.crashes == {} and "could not be deleted" in caplog.text and "run failed" not in caplog.text


def test_a_run_that_is_not_waiting_on_a_delivery_is_released_at_once():
    """Settings that cannot be used leave a retry time too, but no end to the wait is known:
    that job goes back to the sweep."""
    clock = Clock()
    jobs = MemoryJobStore(clock)
    j = jobs.create(job())
    runs = []

    def run(lease):
        runs.append(1)
        held = jobs.get(lease.job_id)
        held.status, held.retry_at = JobStatus.RETRYING, clock() + timedelta(minutes=5)
        jobs.save(held, lease)
        return RunOutcome(job=held)

    def never(seconds):
        raise AssertionError("the runner waited")

    assert JobRunner(jobs, MemorySpool(), run, clock=clock, wait=never).run(j.id) and runs == [1]
    assert jobs.claim(j.id, "sweep", timedelta(seconds=60))


# --- the sweep's pool ------------------------------------------------------------------------


def test_a_sweep_runs_two_pulls_at_once():
    jobs = MemoryJobStore(Clock())
    ids = [jobs.create(job(f"j{i}")).id for i in range(2)]
    together = threading.Barrier(2, timeout=5)

    def run(lease):
        together.wait()  # passes only when both are running
        return ran(jobs, lease, JobStatus.DONE)

    assert JobRunner(jobs, MemorySpool(), run).drain(workers=2) == 2
    assert [jobs.get(i).status for i in ids] == [JobStatus.DONE, JobStatus.DONE] and jobs.crashes == {}


def test_a_sweep_runs_no_more_pulls_at_once_than_its_pool():
    jobs = MemoryJobStore(Clock())
    for i in range(6):
        jobs.create(job(f"j{i}"))
    lock, running, most = threading.Lock(), [0], [0]

    def run(lease):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return ran(jobs, lease, JobStatus.DONE)

    assert JobRunner(jobs, MemorySpool(), run).drain(workers=2, poll=timedelta(seconds=0.01)) == 6 and most[0] == 2


def test_a_pull_that_comes_due_during_the_sweep_is_picked_up_while_the_first_still_runs():
    jobs = MemoryJobStore(Clock())
    first = jobs.create(job("j1"))
    late_ran = threading.Event()
    overlapped = []

    def run(lease):
        if lease.job_id == first.id:
            jobs.create(job("j2"))  # comes due while the sweep is running
            overlapped.append(late_ran.wait(timeout=5))  # and runs before this one ends
        else:
            late_ran.set()
        return ran(jobs, lease, JobStatus.DONE)

    assert JobRunner(jobs, MemorySpool(), run).drain(workers=2, poll=timedelta(seconds=0.02)) == 2
    assert overlapped == [True]


def test_each_pool_thread_runs_the_hosts_cleanup_when_its_job_ends():
    """JHE closes the thread's database connection there."""
    jobs = MemoryJobStore(Clock())
    for i in range(3):
        jobs.create(job(f"j{i}"))
    cleaned = []
    runner = JobRunner(
        jobs,
        MemorySpool(),
        lambda lease: ran(jobs, lease, JobStatus.DONE),
        on_thread_exit=lambda: cleaned.append(threading.current_thread().name),
    )
    assert runner.drain(workers=2) == 3
    assert len([name for name in cleaned if name.startswith("pa-sweep")]) == 3


# --- a job deleted, or unreadable ------------------------------------------------------------


def test_a_job_deleted_while_it_runs_stops_the_worker_without_counting_a_crash(caplog):
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())

    def run(lease):
        held = jobs.get(lease.job_id)
        jobs.delete(lease.job_id)  # its patient was deleted
        jobs.save(held, lease)
        raise AssertionError("the save went through")

    with caplog.at_level("WARNING", logger="patient_access"):
        assert JobRunner(jobs, MemorySpool(), run).run(j.id)
    assert jobs.crashes == {} and "deleted while it ran" in caplog.text and "run failed" not in caplog.text
    with pytest.raises(JobGone):
        jobs.get(j.id)


def test_a_job_that_can_no_longer_be_loaded_is_ended_at_once_with_its_cause():
    """Not three crashes and "failed unexpectedly": the store says why, and the runner ends it."""
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    jobs.unreadable.add(j.id)
    assert JobRunner(jobs, MemorySpool(), lambda lease: ran(jobs, lease)).run(j.id)
    ended = jobs.get(j.id)
    assert ended.status is JobStatus.FAILED and ended.failure_cause is FailureCause.CONFIGURATION
    assert ended.failure_kind is FailureKind.CONTACT_STUDY and "credentials" in ended.failure
    assert jobs.crashes == {}


def test_a_job_ended_by_the_crash_cap_keeps_nothing_an_ended_pull_does_not():
    jobs = MemoryJobStore(Clock())
    j = jobs.create(job())
    assert j.source.ehr_patient_id == "p1" and j.token_expires_at is not None

    def explode(lease):
        raise RuntimeError("bug")

    runner = JobRunner(jobs, MemorySpool(), explode)
    for _ in range(MAX_CRASHES):
        runner.run(j.id)
    ended = jobs.get(j.id)
    assert ended.status is JobStatus.FAILED
    assert ended.source.ehr_patient_id is None and ended.token_expires_at is None
    assert ended.documents.records == [] and ended.documents.summary is not None


# --- cleaning a process's own disk -----------------------------------------------------------


def test_the_cleaner_deletes_what_no_live_job_refers_to_and_never_raises():
    jobs, spool = MemoryJobStore(Clock()), MemorySpool()
    live = jobs.create(job())
    live.spool_ref = "live"
    jobs.save(live, jobs.lease_for(live.id))
    spool.open("live", b"k" * 32)
    spool.open("orphan", b"k" * 32)
    cleaner = SpoolCleaner(jobs, spool)
    assert cleaner.clean() == ["orphan"] and list(spool.handles) == ["live"]

    def broken():
        raise ConnectionError("database down")

    jobs.live_spool_refs = broken
    assert cleaner.clean() == []


def test_the_cleaners_timer_starts_once_and_cleans_until_stopped():
    jobs, spool = MemoryJobStore(Clock()), MemorySpool()
    closed = []
    cleaner = SpoolCleaner(jobs, spool, every=timedelta(seconds=0.02), on_thread_exit=lambda: closed.append(1))
    before = threading.active_count()
    cleaner.start()
    cleaner.start()
    assert threading.active_count() == before + 1
    spool.open("orphan", b"k" * 32)
    deadline = time.monotonic() + 5
    while (spool.handles or not closed) and time.monotonic() < deadline:
        time.sleep(0.01)
    cleaner.stop()
    assert spool.handles == {} and closed  # the timer's thread ran the host's cleanup after its pass
