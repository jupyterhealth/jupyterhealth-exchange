"""run_job end to end over the in-memory stores and a fake EHR: phases, resume, retries per
backend, consent, failure kinds and causes, the lease fence, and what a terminal job leaves behind."""

import base64
import dataclasses
import json
from datetime import timedelta

import pytest
import responses

from patient_access.core.client import UrlPolicy
from patient_access.core.interfaces import ConsentWithdrawn, JobGone
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import Delivery, DeliveryStatus, JobStatus, OutcomeStatus, PendingUpload
from patient_access.core.pipeline import MAX_DELIVERY_ATTEMPTS, RETRY_WAITS, Deps, run_job
from patient_access.core.puller import plan_outcomes
from patient_access.core.runner import JobRunner
from patient_access.core.vocab import BackendName, FailureCause, FailureKind
from patient_access.formatters.metadata import pull_metadata
from patient_access.testing.memory import MemoryBackend, MemoryJobStore, MemorySpool

from .helpers import ISS, Clock, job, settings, source_settings

KEY = "40001/7/20261104T120000Z-job-1/bundle.json"
BOTH = (BackendName.JHE, BackendName.S3)


@pytest.fixture
def ehr():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
        rsps.add(
            responses.GET,
            f"{ISS}/Observation",
            json={"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Observation", "id": "o1"}}]},
        )
        yield rsps


class World:
    """The worker's collaborators over in-memory doubles, with one backend per name on the job."""

    def __init__(self, backends=(BackendName.S3,), fail: dict | None = None, **deps_overrides):
        self.clock = Clock()
        self.jobs = MemoryJobStore(self.clock)
        self.spool = MemorySpool()
        self.settings = settings()
        self.backends = {
            name: MemoryBackend(name, fail_times=(fail or {}).get(name, 0), clock=self.clock) for name in backends
        }
        self.consented = []
        values = {
            "jobs": self.jobs,
            "spool": self.spool,
            "settings_provider": lambda: self.settings,
            "source_settings": lambda source: source_settings(),
            "backends": lambda name, s: self.backends[name],
            "consent": self.consent,
            "url_policy": UrlPolicy(),
            "clock": self.clock,
        } | deps_overrides
        self.deps = Deps(**values)
        self.job = self.jobs.create(job(deliveries=[Delivery(backend=b) for b in backends]))

    @property
    def s3(self) -> MemoryBackend:
        return self.backends[BackendName.S3]

    def consent(self, j):
        self.consented.append(j.id)
        return j.participant

    def run(self, worker="test"):
        return self.run_outcome(worker).job

    def run_outcome(self, worker="test"):
        return run_job(self.jobs.lease_for(self.job.id, worker), self.deps)

    def stored(self):
        return self.jobs.get(self.job.id)

    def wait_out_the_retry(self):
        self.clock.advance(seconds=RETRY_WAITS[-1].total_seconds())


def test_a_pull_runs_to_done_and_leaves_nothing_behind(ehr):
    w = World()
    done = w.run()
    assert done.status is JobStatus.DONE and done.failure is None and done.failure_kind is None
    assert done.failure_cause is None and done.retry_at is None
    (delivery,) = done.deliveries
    assert delivery.status is DeliveryStatus.DONE and delivery.receipt.key == KEY and delivery.attempts == 1
    assert delivery.pending_uploads == []
    bundle = json.loads(w.s3.objects[KEY])
    meta = pull_metadata(bundle)
    assert {o.label: o.status for o in meta.outcomes}["Labs"] is OutcomeStatus.OK
    assert w.consented == [done.id]
    assert w.stored().status is JobStatus.DONE


def test_a_finished_job_keeps_counts_and_nothing_that_names_the_hospitals_records(ehr):
    """What the row holds after the pull: the credentials, the hospital's patient id, the
    working directory and the document list are gone; the counts stay."""
    w = World()
    done = w.run()
    assert done.credentials.ehr_access_token is None and done.credentials.spool_key is None
    assert done.token_expires_at is None
    assert done.spool_ref is None and w.spool.handles == {}
    assert done.source.ehr_patient_id is None
    assert done.documents.records == [] and done.documents.summary is not None
    assert done.documents.summary.stored == 0 and done.documents.status is OutcomeStatus.OK
    assert next(o for o in done.outcomes if o.label == "Labs").count == 1
    assert "p1" not in done.model_dump_json()  # the hospital's patient id, nowhere in the row


def test_a_terminal_job_is_not_run_again(ehr):
    w = World()
    w.run()
    calls = len(ehr.calls)
    assert not w.jobs.claim(w.job.id, "test", timedelta(minutes=1))  # never claimed again
    assert run_job(Lease(job_id=w.job.id, worker="test"), w.deps).job.status is JobStatus.DONE
    assert len(ehr.calls) == calls  # and a run handed one anyway does nothing


def test_two_backends_both_deliver_and_documents_are_fetched_only_when_one_keeps_them(ehr):
    w = World(backends=BOTH)
    done = w.run()
    assert done.status is JobStatus.DONE
    assert [(d.backend, d.status) for d in done.deliveries] == [(b, DeliveryStatus.DONE) for b in BOTH]
    jhe, s3 = done.deliveries
    assert jhe.receipt.backend is BackendName.JHE and jhe.receipt.created == 2  # Patient and Observation
    assert s3.receipt.backend is BackendName.S3 and s3.receipt.key == KEY
    assert len(w.consented) == 2  # consent is checked before each backend
    assert done.documents.status is OutcomeStatus.OK  # S3 keeps documents: the pass ran


def test_without_a_backend_that_keeps_documents_none_are_downloaded():
    w = World(backends=(BackendName.JHE,))
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
        rsps.add(
            responses.GET,
            f"{ISS}/DocumentReference",
            json={
                "resourceType": "Bundle",
                "entry": [
                    {
                        "resource": {
                            "resourceType": "DocumentReference",
                            "id": "d1",
                            "content": [{"attachment": {"contentType": "text/plain", "url": "Binary/n1"}}],
                        }
                    }
                ],
            },
        )
        scopes = ("openid", "launch/patient", "patient/Patient.read", "patient/DocumentReference.read")
        j = job(
            outcomes=plan_outcomes(source_settings(), scopes, scopes), deliveries=[Delivery(backend=BackendName.JHE)]
        )
        j.source = j.source.model_copy(update={"scopes_requested": scopes, "scopes_granted": scopes})
        w.job = w.jobs.create(j)
        done = w.run()
        assert done.status is JobStatus.DONE
        assert not any("Binary" in c.request.url for c in rsps.calls)  # the note was never asked for
    assert done.documents.status is OutcomeStatus.SKIPPED


def test_a_failed_delivery_retries_from_the_working_directory_without_the_ehr(ehr):
    w = World(fail={BackendName.S3: 1})
    first = w.run()
    assert first.status is JobStatus.RETRYING and first.failure_kind is FailureKind.RETRY_LATER
    assert first.failure_cause is FailureCause.STORAGE_BACKEND
    (delivery,) = first.deliveries
    assert delivery.status is DeliveryStatus.RETRYING and delivery.attempts == 1
    assert (
        delivery.failure == "delivery failed, will retry (simulated outage)"
    )  # the backend's words, not the wrapper's
    assert first.retry_at == w.clock() + RETRY_WAITS[0]
    assert first.credentials.ehr_access_token is not None  # the token stays until the pull ends
    calls = len(ehr.calls)
    w.jobs.release(w.job.id, "test")  # the test's own lease; a runner would have released it
    assert w.jobs.claim_next("sweep", timedelta(minutes=1)) is None  # not before retry_at
    w.wait_out_the_retry()
    assert w.jobs.claim_next("sweep", timedelta(minutes=1)) == w.job.id
    w.jobs.release(w.job.id, "sweep")
    second = w.run()
    assert second.status is JobStatus.DONE and len(ehr.calls) == calls
    assert second.deliveries[0].attempts == 2 and second.failure_kind is None and second.failure_cause is None


def test_delivery_gives_up_after_the_last_attempt_with_the_backends_cause(ehr):
    w = World(fail={BackendName.S3: 5})
    final = None
    for _ in range(MAX_DELIVERY_ATTEMPTS):
        final = w.run()
        w.wait_out_the_retry()
    assert final.status is JobStatus.FAILED and final.deliveries[0].status is DeliveryStatus.FAILED
    assert final.deliveries[0].attempts == MAX_DELIVERY_ATTEMPTS == 3
    assert final.failure_kind is FailureKind.CONTACT_STUDY and final.failure_cause is FailureCause.STORAGE_BACKEND
    assert final.credentials.ehr_access_token is None and w.spool.handles == {}


def test_the_retry_waits_grow_then_the_last_attempt_ends_it(ehr):
    w = World(fail={BackendName.S3: 5})
    first = w.run()
    assert first.retry_at - w.clock() == RETRY_WAITS[0]
    w.wait_out_the_retry()
    second = w.run()
    assert second.retry_at - w.clock() == RETRY_WAITS[1]
    w.wait_out_the_retry()
    assert w.run().status is JobStatus.FAILED


def test_with_two_backends_only_the_one_that_failed_is_retried(ehr):
    w = World(backends=BOTH, fail={BackendName.S3: 1})
    first = w.run()
    jhe, s3 = first.deliveries
    assert first.status is JobStatus.RETRYING
    assert jhe.status is DeliveryStatus.DONE and s3.status is DeliveryStatus.RETRYING
    assert first.failure == "s3: delivery failed, will retry (simulated outage)"
    w.wait_out_the_retry()
    second = w.run()
    assert second.status is JobStatus.DONE
    assert len(w.backends[BackendName.JHE].deliveries) == 1  # not delivered to JHE twice
    assert len(w.s3.deliveries) == 1


def test_a_backend_that_fails_for_good_fails_the_job_but_the_other_backends_delivery_stays(ehr):
    w = World(backends=BOTH, fail={BackendName.S3: 5})
    final = None
    for _ in range(MAX_DELIVERY_ATTEMPTS):
        final = w.run()
        w.wait_out_the_retry()
    jhe, s3 = final.deliveries
    assert final.status is JobStatus.FAILED and final.failure_cause is FailureCause.STORAGE_BACKEND
    assert jhe.status is DeliveryStatus.DONE and jhe.receipt is not None  # nothing is rolled back
    assert s3.status is DeliveryStatus.FAILED


def test_a_configuration_failure_is_said_so(ehr):
    w = World(fail={BackendName.S3: 1})
    w.s3.fail_cause = FailureCause.CONFIGURATION
    first = w.run()
    assert (
        first.failure_cause is FailureCause.CONFIGURATION
        and first.deliveries[0].failure_cause is FailureCause.CONFIGURATION
    )


def test_withdrawn_consent_ends_the_pull_and_nothing_more_is_delivered(ehr):
    def withdrawn(job):
        raise ConsentWithdrawn("You are no longer sharing records with this study.")

    w = World(backends=BOTH, consent=withdrawn)
    final = w.run()
    assert final.status is JobStatus.FAILED
    assert final.failure == "You are no longer sharing records with this study."
    assert final.failure_kind is FailureKind.CONSENT_WITHDRAWN and final.failure_cause is FailureCause.CONSENT_WITHDRAWN
    assert all(
        d.status is DeliveryStatus.FAILED and d.failure_cause is FailureCause.CONSENT_WITHDRAWN
        for d in final.deliveries
    )
    assert w.s3.objects == {} and w.backends[BackendName.JHE].deliveries == []
    assert w.spool.handles == {}


def test_consent_withdrawn_between_two_backends_keeps_the_first_delivery(ehr):
    """Checked before each backend; the earlier delivery stays, as nothing is rolled back."""
    seen = []

    def once(job):
        seen.append(job.id)
        if len(seen) == 2:
            raise ConsentWithdrawn("withdrawn")
        return job.participant

    w = World(backends=BOTH, consent=once)
    final = w.run()
    jhe, s3 = final.deliveries
    assert jhe.status is DeliveryStatus.DONE and s3.status is DeliveryStatus.FAILED
    assert final.status is JobStatus.FAILED and final.failure_cause is FailureCause.CONSENT_WITHDRAWN


def test_a_consent_check_that_raises_anything_else_counts_as_a_failed_attempt(ehr):
    calls = []

    def flaky(job):
        calls.append(job.id)
        if len(calls) == 1:
            raise ConnectionError("database briefly unreachable")
        return job.participant

    w = World(consent=flaky)
    first = w.run()
    assert first.status is JobStatus.RETRYING and first.deliveries[0].attempts == 1
    assert first.failure_kind is FailureKind.RETRY_LATER and first.failure_cause is FailureCause.JHE
    w.wait_out_the_retry()
    assert w.run().status is JobStatus.DONE


def _run_until_it_ends(w):
    for _ in range(MAX_DELIVERY_ATTEMPTS + 2):
        j = w.run()
        if j.status.terminal:
            return j
        w.wait_out_the_retry()
    return j


def test_a_consent_check_that_always_fails_ends_the_job_after_the_last_attempt(ehr):
    def broken(job):
        raise ConnectionError("database unreachable")

    ended = _run_until_it_ends(World(consent=broken))
    assert ended.status is JobStatus.FAILED
    assert ended.deliveries[0].attempts == MAX_DELIVERY_ATTEMPTS


def test_a_backend_that_cannot_be_built_ends_the_job_after_the_last_attempt(ehr):
    def unbuildable(name, settings):
        raise ValueError("bucket not set")

    w = World()
    w.deps = dataclasses.replace(w.deps, backends=unbuildable)
    ended = _run_until_it_ends(w)
    assert ended.status is JobStatus.FAILED
    assert ended.deliveries[0].attempts == MAX_DELIVERY_ATTEMPTS


def test_the_bundle_records_the_participant_the_consent_check_returns(ehr):
    """The check re-reads the participant at delivery (JHE: the studies still consented to); the
    bundle records that, not what was true when the pull started."""
    w = World(consent=lambda j: j.participant.model_copy(update={"study_ids": (12, 34)}))
    done = w.run()
    meta = pull_metadata(json.loads(next(iter(w.s3.objects.values()))))
    assert done.participant.study_ids == (12, 34)
    assert meta.participant_attrs["study_ids"] == [12, 34]


def test_unusable_settings_leave_the_job_to_try_again_later(ehr):
    w = World()

    def broken():
        raise ValueError("no bucket")

    w.deps = Deps(**{**w.deps.__dict__, "settings_provider": broken})
    first = w.run()
    assert first.status is JobStatus.QUEUED and first.failure == "settings not usable: ValueError"
    assert first.failure_kind is FailureKind.RETRY_LATER and first.failure_cause is FailureCause.CONFIGURATION
    assert first.retry_at == w.clock() + RETRY_WAITS[-1]
    w.deps = Deps(**{**w.deps.__dict__, "settings_provider": lambda: w.settings})
    w.wait_out_the_retry()
    assert w.run().status is JobStatus.DONE


def test_a_vendor_no_longer_set_up_is_a_configuration_failure(ehr):
    def gone(source):
        raise KeyError(source.vendor)

    w = World(source_settings=gone)
    final = w.run()
    assert final.status is JobStatus.FAILED and final.failure_cause is FailureCause.CONFIGURATION
    assert final.failure_kind is FailureKind.CONTACT_STUDY and len(ehr.calls) == 0


def test_a_lost_working_directory_is_refetched_while_the_token_lives(ehr):
    w = World(fail={BackendName.S3: 1})
    w.run()  # fetched, delivery failed
    w.spool.handles.clear()  # the machine went away
    calls = len(ehr.calls)
    w.wait_out_the_retry()
    final = w.run()
    assert final.status is JobStatus.DONE and len(ehr.calls) > calls


def test_a_lost_working_directory_after_the_token_expired_fails_honestly(ehr):
    w = World(fail={BackendName.S3: 1})
    w.run()
    w.spool.handles.clear()
    w.clock.advance(hours=2)
    final = w.run()
    assert final.status is JobStatus.FAILED and "connect again" in final.failure
    assert final.failure_kind is FailureKind.RECONNECT and final.failure_cause is FailureCause.AUTHORIZATION


def test_an_expired_token_before_the_fetch_fails_the_job(ehr):
    w = World()
    w.clock.advance(hours=2)
    final = w.run()
    assert final.status is JobStatus.FAILED and final.failure_kind is FailureKind.RECONNECT
    assert final.failure_cause is FailureCause.AUTHORIZATION and len(ehr.calls) == 0


def test_a_token_that_expires_mid_pull_fails_the_job_and_delivers_nothing():
    """All or nothing: part of a record is never delivered as if it were the whole."""
    w = World()

    def patient_then_expire(request):
        w.clock.advance(hours=2)  # the token runs out while Demographics is being fetched
        return 200, {}, json.dumps({"resourceType": "Patient", "id": "p1"})

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=patient_then_expire)
        final = w.run()
    assert final.status is JobStatus.FAILED and final.failure_kind is FailureKind.RECONNECT
    assert final.failure_cause is FailureCause.AUTHORIZATION
    assert final.documents.status is OutcomeStatus.ERROR and "authorization ended" in final.documents.error
    assert w.s3.objects == {} and w.spool.handles == {}


def test_an_upload_a_dead_run_left_open_is_cleaned_up_first(ehr):
    w = World()
    stale = [PendingUpload(bucket="pulls", key="k", upload_id=f"u-{i}") for i in (1, 2)]
    lease = w.jobs.lease_for(w.job.id, "dead")
    j = w.jobs.get(w.job.id)
    j.status = JobStatus.FETCHED
    j.deliveries[0].pending_uploads = stale
    w.jobs.save(j, lease)
    w.jobs.release(w.job.id, "dead")
    w.run()
    assert w.s3.aborted == stale  # every one, not only the last


def test_a_401_during_the_fetch_is_terminal():
    w = World()
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, f"{ISS}/Patient/p1", status=401)
        final = w.run()
    assert final.status is JobStatus.FAILED and "connect again" in final.failure
    assert final.failure_kind is FailureKind.RECONNECT and final.failure_cause is FailureCause.AUTHORIZATION


def test_a_worker_that_lost_its_lease_writes_nothing_more():
    """The web thread stalls past its lease; cron takes the job. The stale worker's next save is
    refused, so it can never overwrite what the new owner writes."""
    w = World()

    def stall_then_lose(request):
        w.clock.advance(minutes=11)  # past the 10-minute test lease
        assert w.jobs.claim(w.job.id, "cron", timedelta(minutes=10))
        return 200, {}, json.dumps({"resourceType": "Patient", "id": "p1"})

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=stall_then_lose)
        rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
        with pytest.raises(LeaseLost):
            w.run(worker="web")
    assert w.stored().status is JobStatus.FETCHING  # the last write the web worker was allowed
    assert w.s3.objects == {}


def test_a_cancelled_lease_stops_before_the_next_request(ehr):
    w = World()
    lease = w.jobs.lease_for(w.job.id)
    lease.cancel()
    with pytest.raises(LeaseLost):
        run_job(lease, w.deps)
    assert len(ehr.calls) == 0


def test_a_document_whose_stored_copy_is_corrupt_is_left_out_not_the_pull():
    """A job at the delivery stage with one stored note, whose bytes no longer match their digest."""
    import base64 as b64
    import secrets

    from pydantic import SecretStr

    from patient_access.core.documents.candidates import Candidate, blob_id
    from patient_access.core.documents.downloader import Stored
    from patient_access.core.documents.run import record
    from patient_access.core.models import DocumentResult, DocumentSource, SkipReason

    w = World()
    note = blob_id("DocumentReference", "d1", 0)
    key = secrets.token_bytes(32)
    lease = w.jobs.lease_for(w.job.id, "setup")
    j = w.jobs.get(w.job.id)
    j.status, j.spool_ref = JobStatus.FETCHED, j.id
    j.credentials.spool_key = SecretStr(b64.urlsafe_b64encode(key).decode())
    handle = w.spool.open(j.id, key)
    handle.append(
        "DocumentReference",
        {"resourceType": "DocumentReference", "id": "d1", "content": [{"attachment": {"url": "Binary/n1"}}]},
    )
    writer = handle.open_blob(note)
    writer.write(b"the note")
    meta = writer.commit(content_type="text/plain", referenced_by="DocumentReference/d1", source_url=None)
    cand = Candidate(
        blob_id=note,
        source=DocumentSource.DOCUMENT_REFERENCE,
        referenced_by="DocumentReference/d1",
        attachment_index=0,
        content_type="text/plain",
    )
    j.documents.record(record(cand, Stored(meta=meta)))
    j.documents.status = OutcomeStatus.OK
    handle.blobs[note] = (b"the nXte", meta)  # the stored bytes no longer match their digest
    w.jobs.save(j, lease)
    w.jobs.release(j.id, "setup")

    final = w.run()
    assert final.status is JobStatus.DONE
    assert final.documents.summary.skipped == {SkipReason.SPOOL_CORRUPT: 1}
    assert final.documents.summary.stored == 0 and final.documents.records == []
    assert w.s3.deliveries[0].documents.records[0].result is DocumentResult.SKIPPED  # as delivered
    bundle = json.loads(next(iter(w.s3.objects.values())))
    assert not any(e["resource"]["resourceType"] == "Binary" for e in bundle["entry"])


def test_a_whole_pull_over_the_real_disk_working_directory_delivers_a_clean_bundle(tmp_path):
    """The memory spool is a double. Over `LocalDiskSpool`, with a document, every entry must be
    a resource (the directory's own files never surface), the document a Binary, each section a type."""
    from patient_access.spool.local_disk import LocalDiskSpool

    w = World(spool=LocalDiskSpool(tmp_path))
    scopes = ("openid", "launch/patient", "patient/Patient.read", "patient/DocumentReference.read")
    j = job(outcomes=plan_outcomes(source_settings(), scopes, scopes))
    j.source = j.source.model_copy(update={"scopes_requested": scopes, "scopes_granted": scopes})
    w.job = w.jobs.create(j)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
        rsps.add(
            responses.GET,
            f"{ISS}/DocumentReference",
            json={
                "resourceType": "Bundle",
                "entry": [
                    {
                        "resource": {
                            "resourceType": "DocumentReference",
                            "id": "d1",
                            "subject": {"reference": "Patient/p1"},
                            "content": [{"attachment": {"contentType": "text/plain", "url": "Binary/n1"}}],
                        }
                    }
                ],
            },
        )
        rsps.add(responses.GET, f"{ISS}/Binary/n1", body=b"the note", content_type="text/plain")
        final = w.run()
    assert final.status is JobStatus.DONE
    assert final.documents.summary.stored == 1 and final.documents.summary.bytes == 8
    bundle = json.loads(w.s3.objects[KEY])
    entries = bundle["entry"]
    assert all("resourceType" in e["resource"] for e in entries)
    assert [e["resource"]["resourceType"] for e in entries].count("Binary") == 1
    binary = next(e for e in entries if e["resource"]["resourceType"] == "Binary")
    assert binary["resource"]["data"] == base64.b64encode(b"the note").decode()
    doc = next(e["resource"] for e in entries if e["resource"]["resourceType"] == "DocumentReference")
    assert doc["content"][0]["attachment"]["url"] == binary["fullUrl"]
    sections = {s["code"]["text"] for s in entries[0]["resource"]["section"]}
    assert "blobs" not in sections and "index" not in sections and "notes" not in sections
    assert all(("text" in s) != ("entry" in s) for s in entries[0]["resource"]["section"])


def test_nothing_the_hospital_wrote_reaches_a_log_line_or_the_row(caplog):
    """A marker in the hospital's error text and a marker token: neither appears anywhere JHE keeps."""
    import logging

    w = World()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(
            responses.GET,
            f"{ISS}/Patient/p1",
            status=500,
            json={"resourceType": "OperationOutcome", "issue": [{"diagnostics": "MARKER-HOSPITAL-TEXT for p1"}]},
        )
        rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
        with caplog.at_level(logging.DEBUG):
            done = w.run()
    assert done.status is JobStatus.DONE
    row = done.model_dump_json()
    # The engine's own lines. urllib3's DEBUG lines name request URLs (with the hospital's patient
    # id); JHE pins that logger to WARNING, which is its logging configuration, not the engine's.
    engine_log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("patient_access"))
    assert engine_log
    for marker in ("MARKER-HOSPITAL-TEXT", "ehr-token", "p1"):
        assert marker not in engine_log and marker not in row
    # The bundle, which the site that holds the patient's data reads, does carry it.
    assert "MARKER-HOSPITAL-TEXT" in w.s3.objects[KEY].decode()


# --- the runner keeps a job between delivery attempts ----------------------------------------


def held_runner(w, **kwargs):
    """A runner over the world's pipeline whose wait moves the world's clock instead of sleeping."""
    return JobRunner(
        w.jobs,
        w.spool,
        lambda lease: run_job(lease, w.deps),
        lease=timedelta(hours=1),
        worker=lambda: "web",
        clock=w.clock,
        wait=lambda seconds: w.clock.advance(seconds=seconds) or False,
        **kwargs,
    )


def test_the_worker_that_fetched_retries_the_delivery_from_the_same_folder_without_the_ehr(ehr):
    """The whole of a delivery retry in one worker: a failed delivery, the wait, the retry from
    the files the first run fetched. Nothing is fetched twice."""
    w = World(fail={BackendName.S3: 1})
    opened = []
    open_spool = w.spool.open
    w.spool.open = lambda ref, key: opened.append(ref) or open_spool(ref, key)
    assert held_runner(w).run(w.job.id)
    done = w.stored()
    assert done.status is JobStatus.DONE and done.runs == 2 and done.delivery(BackendName.S3).attempts == 2
    assert opened == [w.job.id, w.job.id]  # the retry reopened the first run's folder
    assert [c.request.url for c in ehr.calls].count(f"{ISS}/Patient/p1") == 1
    assert len(w.s3.objects) == 1 and w.spool.handles == {}


def test_a_delivery_that_keeps_failing_is_held_through_every_attempt_and_then_ends(ehr):
    w = World(fail={BackendName.S3: MAX_DELIVERY_ATTEMPTS})
    started = w.clock()
    assert held_runner(w).run(w.job.id)
    failed = w.stored()
    assert failed.status is JobStatus.FAILED and failed.delivery(BackendName.S3).attempts == MAX_DELIVERY_ATTEMPTS
    assert w.clock() - started == sum(RETRY_WAITS, timedelta())  # a minute, then five
    assert [c.request.url for c in ehr.calls].count(f"{ISS}/Patient/p1") == 1  # one fetch


def test_a_pull_deleted_while_its_worker_waits_for_the_retry_has_its_folder_deleted(ehr):
    """The pipeline's own folder, by the name the pull recorded for it."""
    w = World(fail={BackendName.S3: 1})
    leases, folders = [], []

    def run(lease):
        leases.append(lease)
        return run_job(lease, w.deps)

    def wait(seconds):
        folders.append(set(w.spool.handles))
        w.jobs.delete(w.job.id)  # its patient was deleted
        leases[0].cancel()  # what the heartbeat does when its renewal finds no row
        return False

    runner = JobRunner(w.jobs, w.spool, run, lease=timedelta(hours=1), clock=w.clock, wait=wait)
    assert runner.run(w.job.id)
    assert folders == [{w.job.id}] and w.spool.handles == {}
    assert len(leases) == 1 and w.jobs.crashes == {} and not w.s3.objects


def test_a_pull_deleted_just_before_its_retry_is_due_has_its_folder_deleted(ehr):
    """The heartbeat has not looked yet, so the wait ends on time and the retry starts: it
    finds no row before it has opened the folder, and the runner that kept the files deletes
    them."""
    w = World(fail={BackendName.S3: 1})

    def wait(seconds):
        w.jobs.delete(w.job.id)
        w.clock.advance(seconds=seconds)
        return False

    runner = JobRunner(
        w.jobs, w.spool, lambda lease: run_job(lease, w.deps), lease=timedelta(hours=1), clock=w.clock, wait=wait
    )
    assert runner.run(w.job.id)
    assert w.spool.handles == {} and w.jobs.crashes == {} and not w.s3.objects


def test_only_a_delivery_due_another_attempt_tells_the_runner_to_keep_the_job(ehr):
    """A job already retrying whose settings then cannot be used waits too, with a retry time,
    but that wait has no known end: the outcome does not ask the runner to hold it."""
    w = World(fail={BackendName.S3: 2})
    first = w.run_outcome()
    assert first.job.status is JobStatus.RETRYING and first.delivery_retry_at == first.job.retry_at
    assert first.delivery_retry_at == w.clock() + RETRY_WAITS[0]

    def unusable():
        raise ValueError("a row no pull can run with")

    w.deps = dataclasses.replace(w.deps, settings_provider=unusable)
    waiting = w.run_outcome()
    assert waiting.job.status is JobStatus.RETRYING and waiting.job.retry_at is not None
    assert waiting.delivery_retry_at is None


# --- a pull deleted while it runs ------------------------------------------------------------


def test_a_pull_deleted_mid_fetch_stops_and_deletes_its_own_folder():
    """Its patient was deleted: the row is gone under the worker. It writes nothing more and
    leaves no folder behind."""
    w = World()

    def deleted_under_it(request):
        w.jobs.delete(w.job.id)
        return (200, {}, json.dumps({"resourceType": "Patient", "id": "p1"}))

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=deleted_under_it)
        rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
        with pytest.raises(JobGone):
            w.run()
    assert w.spool.handles == {} and w.s3.objects == {}


def test_a_pull_deleted_mid_fetch_is_not_a_crash_to_the_runner():
    w = World()

    def deleted_under_it(request):
        w.jobs.delete(w.job.id)
        return (200, {}, json.dumps({"resourceType": "Patient", "id": "p1"}))

    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=deleted_under_it)
        rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
        assert held_runner(w).run(w.job.id)
    assert w.jobs.crashes == {} and w.spool.handles == {}


def test_a_lease_lost_because_the_row_is_gone_deletes_the_folder_but_one_lost_to_a_worker_keeps_it():
    """The heartbeat can see a deleted row before any save does, and cancels the lease. Only
    then is the folder this worker's to delete: a lease lost to another worker means that worker
    may be using it."""

    def run_and_lose(delete):
        w = World()
        lease = w.jobs.lease_for(w.job.id, "web")

        def lose(request):
            if delete:
                w.jobs.delete(w.job.id)
            lease.cancel()
            return (200, {}, json.dumps({"resourceType": "Patient", "id": "p1"}))

        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=lose)
            rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
            with pytest.raises(JobGone if delete else LeaseLost):
                run_job(lease, w.deps)
        return w

    assert run_and_lose(delete=True).spool.handles == {}
    assert list(run_and_lose(delete=False).spool.handles) == ["job-1"]
