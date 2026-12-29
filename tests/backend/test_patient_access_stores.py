"""The pull's two tables and the engine's stores over them: encryption at rest, single use, the
columns an operator queries, leases, the crash cap, and what the foreign keys do."""

import json
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from django.forms.models import model_to_dict
from django.utils import timezone
from pydantic import ValidationError

from core.models import DataSource, FhirSource, PatientAccessAuthAttempt, PatientAccessJob
from core.patient_access.crypto import ConfigError, Crypto
from core.patient_access.stores import OrmAuthAttemptStore, OrmJobStore
from patient_access.core.interfaces import JobGone, JobUnreadable, state_sha256
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import (
    DocumentRecord,
    DocumentResult,
    DocumentSource,
    JobStatus,
    RunOutcome,
)
from patient_access.core.runner import JobRunner
from patient_access.core.vocab import FailureCause, FailureKind
from patient_access.testing.memory import MemorySpool
from patient_access.tests.helpers import attempt, job, participant

pytestmark = pytest.mark.django_db

TEST_KEY = Fernet.generate_key().decode()


@pytest.fixture
def crypto():
    return Crypto([TEST_KEY])


@pytest.fixture
def fhir_source(patient, device):
    return FhirSource.objects.create(patient=patient, data_source=device, label="Hospital")


def pull(patient, device, fhir_source, **overrides):
    """The engine's test job, for this database's patient, data source and FhirSource."""
    values = {
        "participant": participant(patient_id=patient.id, data_source_id=device.id, fhir_source_id=fhir_source.id)
    } | overrides
    return job(job_id="", **values)


def leased(store, job_id, worker="a"):
    assert store.claim(job_id, worker, timedelta(seconds=60))
    return Lease(job_id=job_id, worker=worker)


# --- attempts ------------------------------------------------------------------------------


def test_an_attempt_round_trips_with_the_verifier_encrypted(crypto, patient):
    store = OrmAuthAttemptStore(crypto)
    a = attempt(patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10))
    store.create(a)
    row = PatientAccessAuthAttempt.objects.get(state_sha256=state_sha256(a.state))
    assert row.patient_id == patient.id
    assert "verifier" not in row.code_verifier_enc and "verifier" not in str(row.body)
    assert store.consume(a.state) == a


def test_the_state_is_nowhere_in_the_table_only_its_hash(crypto, patient):
    """The state is a live secret until the callback spends it: a read of the table must not
    be enough to finish someone's sign-in."""
    store = OrmAuthAttemptStore(crypto)
    a = attempt(state="a-live-state-value", patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10))
    store.create(a)
    row = PatientAccessAuthAttempt.objects.get()
    assert isinstance(row.pk, int) and row.state_sha256 == state_sha256("a-live-state-value")
    assert len(row.state_sha256) == 64 and "state" not in row.body
    assert "a-live-state-value" not in json.dumps(model_to_dict(row), default=str)
    back = store.consume("a-live-state-value")
    assert back == a and back.state == "a-live-state-value"  # put back for the caller


def test_an_unknown_state_is_a_key_error_that_does_not_carry_it(crypto, patient):
    with pytest.raises(KeyError) as e:
        OrmAuthAttemptStore(crypto).consume("a-guessed-state-value")
    assert "a-guessed-state-value" not in str(e.value) and "a-guessed-state-value" not in repr(e.value)


def test_an_attempt_whose_verifier_no_longer_decrypts_is_an_attempt_that_is_not_there(crypto, patient):
    """The key it was written with was dropped: the patient starts again, as for any spent or
    unknown attempt, and the callback does not 500."""
    OrmAuthAttemptStore(crypto).create(
        attempt(state="s1", patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10))
    )
    rotated_out = OrmAuthAttemptStore(Crypto([Fernet.generate_key().decode()]))
    with pytest.raises(KeyError) as e:
        rotated_out.consume("s1")
    assert "s1" not in str(e.value)


def test_an_attempt_is_single_use_and_expires(crypto, patient):
    store = OrmAuthAttemptStore(crypto)
    store.create(attempt(state="s1", patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10)))
    store.consume("s1")
    with pytest.raises(KeyError):
        store.consume("s1")
    store.create(attempt(state="s2", patient_id=patient.id, expires_at=timezone.now() - timedelta(seconds=1)))
    with pytest.raises(KeyError):
        store.consume("s2")
    store.create(attempt(state="s3", patient_id=patient.id, expires_at=timezone.now() - timedelta(days=2)))
    assert store.sweep(timedelta(days=1)) == 1


def test_an_attempt_goes_with_its_patient(crypto, patient):
    OrmAuthAttemptStore(crypto).create(
        attempt(patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10))
    )
    patient.jhe_user.delete()
    assert not PatientAccessAuthAttempt.objects.exists()


# --- jobs ----------------------------------------------------------------------------------


def test_a_job_round_trips_with_its_credentials_encrypted_and_its_keys_as_columns(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    created = store.create(pull(patient, device, fhir_source))
    row = PatientAccessJob.objects.get(id=created.id)
    assert "ehr-token" not in row.credentials_enc and "ehr-token" not in str(row.body)
    assert row.status == "queued" and row.failure_cause is None and row.retry_at is None
    assert (row.patient_id, row.fhir_source_id, row.data_source_id) == (patient.id, fhir_source.id, device.id)
    back = store.get(created.id)
    assert back.credentials.ehr_access_token.get_secret_value() == "ehr-token"
    assert back.participant == created.participant and back.outcomes == created.outcomes
    assert back.deliveries == created.deliveries
    back.status, back.spool_ref = JobStatus.FETCHING, "dir-1"
    back.credentials.ehr_access_token = None
    back.retry_at = timezone.now() + timedelta(minutes=5)
    back.failure_cause = FailureCause.STORAGE_BACKEND
    store.save(back, leased(store, created.id))
    again = store.get(created.id)
    assert again.status is JobStatus.FETCHING and again.credentials.ehr_access_token is None
    row = PatientAccessJob.objects.get(id=created.id)
    assert row.working_dir == "dir-1" and row.retry_at == back.retry_at and row.failure_cause == "storage_backend"
    assert store.live_spool_refs() == frozenset({"dir-1"})
    with pytest.raises(KeyError):
        store.get("missing")


@pytest.mark.parametrize("status", [JobStatus.FETCHING, JobStatus.RETRYING])
def test_a_save_after_the_fhir_source_or_data_source_was_deleted_goes_through(
    crypto, patient, device, fhir_source, status
):
    """The row's foreign keys are written once, at create. A pull still running when its
    FhirSource or data source is deleted keeps saving; the database has nulled the columns and
    the next save leaves them alone (writing the old ids back would violate the keys)."""
    store = OrmJobStore(crypto)
    other = DataSource.objects.create(name="a device that goes away")
    j = store.create(
        pull(
            patient,
            device,
            fhir_source,
            status=status,
            participant=participant(patient_id=patient.id, data_source_id=other.id, fhir_source_id=fhir_source.id),
        )
    )
    lease = leased(store, j.id)
    held = store.get(j.id)
    fhir_source.delete()
    other.delete()
    held.runs += 1
    store.save(held, lease)
    row = PatientAccessJob.objects.get(id=j.id)
    assert row.fhir_source_id is None and row.data_source_id is None and row.patient_id == patient.id
    assert row.body["runs"] == 1 and row.status == status.value


def test_a_job_whose_row_was_deleted_is_gone_to_get_and_to_save(crypto, patient, device, fhir_source):
    """A worker still holding the job finds out at its next save, and can tell it from a lease
    lost to another worker."""
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    lease = leased(store, j.id)
    held = store.get(j.id)
    PatientAccessJob.objects.filter(id=j.id).delete()
    with pytest.raises(JobGone):
        store.save(held, lease)
    with pytest.raises(JobGone):
        store.get(j.id)
    assert issubclass(JobGone, KeyError) and not store.renew(j.id, "a", timedelta(seconds=60))


def test_leases_claim_renew_release_and_claim_next(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    lease = timedelta(seconds=60)
    assert store.claim(j.id, "a", lease)
    assert not store.claim(j.id, "b", lease)
    assert store.claim_next("b", lease) is None
    assert store.renew(j.id, "a", lease) and not store.renew(j.id, "b", lease)
    store.release(j.id, "a")
    assert store.claim_next("b", lease, frozenset({j.id})) is None  # excluded
    assert store.claim_next("b", lease) == j.id
    PatientAccessJob.objects.filter(id=j.id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert store.claim_next("c", lease) == j.id  # a dead worker's lease lapsed


def test_save_never_touches_the_lease(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    store.save(store.get(j.id), leased(store, j.id))
    assert PatientAccessJob.objects.get(id=j.id).lease_owner == "a"


def test_the_web_thread_and_the_sweep_on_one_row(crypto, patient, device, fhir_source):
    """The web thread's lease lapses (it stalled); the sweep takes the row. From then on only
    the sweep's writes land: the stale thread can never put its terminal status over them."""
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    web = leased(store, j.id, "web")
    PatientAccessJob.objects.filter(id=j.id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    assert store.claim_next("cron", timedelta(seconds=60)) == j.id
    cron = Lease(job_id=j.id, worker="cron")
    done = store.get(j.id)
    done.status = JobStatus.DONE
    store.save(done, cron)
    stale = store.get(j.id)
    stale.status = JobStatus.FAILED
    with pytest.raises(LeaseLost):
        store.save(stale, web)
    assert store.get(j.id).status is JobStatus.DONE
    assert not store.renew(j.id, "web", timedelta(seconds=60))  # its heartbeat sees it too


def test_terminal_jobs_are_never_claimed_and_a_retry_waits_for_its_time(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    done = store.create(pull(patient, device, fhir_source))
    done.status = JobStatus.DONE
    store.save(done, leased(store, done.id))
    assert not store.claim(done.id, "b", timedelta(seconds=60))
    retrying = store.create(pull(patient, device, fhir_source))
    retrying.status, retrying.retry_at = JobStatus.RETRYING, timezone.now() + timedelta(minutes=5)
    store.save(retrying, leased(store, retrying.id))
    store.release(retrying.id, "a")
    assert store.claim_next("a", timedelta(seconds=60)) is None
    PatientAccessJob.objects.filter(id=retrying.id).update(retry_at=timezone.now() - timedelta(seconds=1))
    assert store.claim_next("a", timedelta(seconds=60)) == retrying.id


def test_a_crashing_job_is_ended_even_when_its_body_no_longer_loads(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    PatientAccessJob.objects.filter(id=j.id).update(body={"id": j.id, "not": "a job any more"})
    with pytest.raises(ValidationError):
        store.get(j.id)
    lease = leased(store, j.id)
    assert [store.record_crash(lease) for _ in range(2)] == [1, 2]
    store.fail_unloaded(lease, "stopped after 3 runs that failed unexpectedly", FailureCause.JHE)
    row = PatientAccessJob.objects.get(id=j.id)
    assert row.status == JobStatus.FAILED.value and row.failure_cause == FailureCause.JHE.value
    assert row.credentials_enc == "" and row.finished_at
    assert row.body["failure_kind"] == FailureKind.CONTACT_STUDY.value and row.body["not"] == "a job any more"
    with pytest.raises(LeaseLost):
        store.record_crash(Lease(job_id=j.id, worker="someone else"))
    # Nothing of the job survives on that row, so the patient's list leaves it out, not 500s.
    assert store.for_patient(patient.id) == []


def test_a_crash_capped_job_whose_progress_no_longer_loads_still_reads_as_a_failure(
    crypto, patient, device, fhir_source
):
    """The common breakage: participant and source are fine, a progress record is not (a schema
    change, an odd value). The patient's list then shows "delivery failed", not nothing."""
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    body = dict(PatientAccessJob.objects.get(id=j.id).body)
    body["outcomes"] = [{"label": "Labs", "status": "no such status"}]
    PatientAccessJob.objects.filter(id=j.id).update(body=body)
    with pytest.raises(ValidationError):
        store.get(j.id)
    store.fail_unloaded(leased(store, j.id), "stopped after 3 runs that failed unexpectedly", FailureCause.JHE)
    ended = store.get(j.id)
    assert ended.status is JobStatus.FAILED and ended.failure_kind is FailureKind.CONTACT_STUDY
    assert ended.failure_cause is FailureCause.JHE
    assert ended.outcomes == [] and ended.finished_at is not None and ended.deliveries == j.deliveries
    assert ended.source.brand_name == j.source.brand_name and ended.participant == j.participant
    assert [x.id for x in store.for_patient(patient.id)] == [j.id]


HOSPITAL_PATIENT_ID = "eHOSPITAL-PATIENT-0001"
DOCUMENT = DocumentRecord(
    blob_id="b" * 16,
    source=DocumentSource.DOCUMENT_REFERENCE,
    referenced_by="DocumentReference/eHOSPITAL-NOTE-0001",
    attachment_index=0,
    content_type="application/pdf",
    result=DocumentResult.STORED,
    size=10,
    sha256="0" * 64,
)


def mid_pull(patient, device, fhir_source):
    """A pull as its row is while it runs: the hospital's patient id and a document record on it."""
    j = pull(patient, device, fhir_source, status=JobStatus.FETCHING)
    j.source = j.source.model_copy(update={"ehr_patient_id": HOSPITAL_PATIENT_ID})
    j.documents.record(DOCUMENT)
    return j


def assert_erased(row):
    """What `_finish` leaves of any ended pull: no hospital patient id, no document records
    (their counts stay), no token expiry, no credentials."""
    text = json.dumps(row.body)
    assert HOSPITAL_PATIENT_ID not in text and "eHOSPITAL-NOTE-0001" not in text
    assert row.credentials_enc == "" and row.body.get("token_expires_at") is None


def test_a_crash_capped_pull_is_erased_like_any_ended_pull(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    j = store.create(mid_pull(patient, device, fhir_source))
    assert HOSPITAL_PATIENT_ID in json.dumps(PatientAccessJob.objects.get(id=j.id).body)
    store.fail_unloaded(leased(store, j.id), "stopped after 3 runs that failed unexpectedly", FailureCause.JHE)
    row = PatientAccessJob.objects.get(id=j.id)
    assert_erased(row)
    ended = store.get(j.id)
    assert ended.status is JobStatus.FAILED and ended.source.ehr_patient_id is None
    assert ended.documents.records == [] and ended.documents.summary.stored == 1  # the count stays
    assert ended.documents.summary.bytes == 10 and ended.source.brand_name == j.source.brand_name


def test_a_crash_capped_pull_whose_progress_no_longer_loads_is_erased_too(crypto, patient, device, fhir_source):
    """The second form: the ending over the parts that still validate."""
    store = OrmJobStore(crypto)
    j = store.create(mid_pull(patient, device, fhir_source))
    body = dict(PatientAccessJob.objects.get(id=j.id).body)
    body["outcomes"] = [{"label": "Labs", "status": "no such status"}]
    PatientAccessJob.objects.filter(id=j.id).update(body=body)
    store.fail_unloaded(leased(store, j.id), "stopped after 3 runs that failed unexpectedly", FailureCause.JHE)
    assert_erased(PatientAccessJob.objects.get(id=j.id))
    assert store.get(j.id).source.ehr_patient_id is None


def test_a_crash_capped_pull_that_no_longer_reads_as_a_job_at_all_is_erased_by_name(
    crypto, patient, device, fhir_source
):
    """The last resort: nothing validates, so the fields an ended pull does not keep are removed
    from the raw body by name."""
    store = OrmJobStore(crypto)
    j = store.create(mid_pull(patient, device, fhir_source))
    body = dict(PatientAccessJob.objects.get(id=j.id).body)
    body["participant"] = "not a participant any more"
    PatientAccessJob.objects.filter(id=j.id).update(body=body)
    store.fail_unloaded(leased(store, j.id), "stopped after 3 runs that failed unexpectedly", FailureCause.JHE)
    row = PatientAccessJob.objects.get(id=j.id)
    assert_erased(row)
    assert "documents" not in row.body and row.body["source"]["ehr_patient_id"] is None
    assert row.body["source"]["brand_name"] == j.source.brand_name and row.body["status"] == "failed"


# --- a key that was rotated out ------------------------------------------------------------


@pytest.fixture
def rotated_out():
    """A process whose key list no longer has the key the rows were written with."""
    return Crypto([Fernet.generate_key().decode()])


def test_the_patients_list_does_not_need_the_encryption_keys(crypto, rotated_out, patient, device, fhir_source):
    """The list reads no credentials, so a pull whose key was dropped is listed, not a 500."""
    j = OrmJobStore(crypto).create(pull(patient, device, fhir_source))
    listed = OrmJobStore(rotated_out).for_patient(patient.id)
    assert [x.id for x in listed] == [j.id] and listed[0].credentials.ehr_access_token is None
    assert listed[0].updated_at == PatientAccessJob.objects.get(id=j.id).updated_at


def test_a_pull_whose_credentials_no_longer_decrypt_is_unreadable_with_a_cause(
    crypto, rotated_out, patient, device, fhir_source
):
    j = OrmJobStore(crypto).create(pull(patient, device, fhir_source))
    with pytest.raises(JobUnreadable, match="PATIENT_ACCESS_ENCRYPTION_KEYS") as e:
        OrmJobStore(rotated_out).get(j.id)
    assert e.value.cause is FailureCause.CONFIGURATION


def test_the_runner_ends_an_unreadable_pull_at_once_as_a_configuration_failure(
    crypto, rotated_out, patient, device, fhir_source
):
    """Not three crashes and "failed unexpectedly": one run, a cause an operator can act on,
    and the row erased like any ended pull."""
    j = OrmJobStore(crypto).create(mid_pull(patient, device, fhir_source))
    store = OrmJobStore(rotated_out)
    assert JobRunner(
        store, MemorySpool(), lambda lease: RunOutcome(job=store.get(lease.job_id)), worker=lambda: "w"
    ).run(j.id)
    row = PatientAccessJob.objects.get(id=j.id)
    assert row.status == "failed" and row.failure_cause == "configuration" and row.crashes == 0
    assert row.lease_owner is None and "PATIENT_ACCESS_ENCRYPTION_KEYS" in row.body["failure"]
    assert row.body["failure_kind"] == FailureKind.CONTACT_STUDY.value
    assert_erased(row)
    assert [x.status for x in store.for_patient(patient.id)] == [JobStatus.FAILED]


def test_a_patients_pulls_narrow_by_data_source_before_the_limit(crypto, patient, device, fhir_source):
    from core.models import DataSource

    store = OrmJobStore(crypto)
    mine = store.create(pull(patient, device, fhir_source))
    other = DataSource.objects.create(name="other device")
    for _ in range(3):
        store.create(
            pull(
                patient,
                device,
                fhir_source,
                participant=participant(patient_id=patient.id, data_source_id=other.id, fhir_source_id=fhir_source.id),
            )
        )
    assert [f.id for f in store.for_patient(patient.id, device.id, limit=1)] == [mine.id]
    assert len(store.for_patient(patient.id)) == 4


def test_a_pull_goes_with_its_patient_and_survives_its_source(crypto, patient, device, fhir_source):
    store = OrmJobStore(crypto)
    j = store.create(pull(patient, device, fhir_source))
    source_id = fhir_source.id
    fhir_source.delete()
    assert PatientAccessJob.objects.get(id=j.id).fhir_source_id is None
    assert store.get(j.id).participant.fhir_source_id == source_id  # the body still says which it was
    patient.jhe_user.delete()
    assert not PatientAccessJob.objects.exists()


# --- the keys ------------------------------------------------------------------------------


def test_the_keys_must_be_fernet_keys_and_rotate():
    with pytest.raises(ConfigError, match="empty"):
        Crypto([])
    with pytest.raises(ConfigError, match="ENCRYPTION_KEYS"):
        Crypto(["not a key"])
    old = Crypto([TEST_KEY])
    token = old.encrypt("secret")
    rotated = Crypto([Fernet.generate_key().decode(), TEST_KEY])
    assert rotated.decrypt(token) == "secret"
