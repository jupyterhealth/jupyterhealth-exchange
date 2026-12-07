"""The pull's two tables and the engine's stores over them: encryption at rest, single use, the
columns an operator queries, leases, the crash cap, and what the foreign keys do."""

from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from django.utils import timezone
from pydantic import ValidationError

from core.models import FhirSource, PatientAccessAuthAttempt, PatientAccessJob
from core.patient_access.crypto import ConfigError, Crypto
from core.patient_access.stores import OrmAuthAttemptStore, OrmJobStore
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import JobStatus
from patient_access.core.vocab import FailureCause, FailureKind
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
    row = PatientAccessAuthAttempt.objects.get(state=a.state)
    assert row.patient_id == patient.id
    assert "verifier" not in row.code_verifier_enc and "verifier" not in str(row.body)
    assert store.consume(a.state) == a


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
    store.fail_crashed(lease, "stopped after 3 runs that failed unexpectedly")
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
    store.fail_crashed(leased(store, j.id), "stopped after 3 runs that failed unexpectedly")
    ended = store.get(j.id)
    assert ended.status is JobStatus.FAILED and ended.failure_kind is FailureKind.CONTACT_STUDY
    assert ended.failure_cause is FailureCause.JHE
    assert ended.outcomes == [] and ended.finished_at is not None and ended.deliveries == j.deliveries
    assert ended.source.brand_name == j.source.brand_name and ended.participant == j.participant
    assert [x.id for x in store.for_patient(patient.id)] == [j.id]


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
