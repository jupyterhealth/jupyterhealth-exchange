"""JHE as a storage backend, the consent check, the directory, and a whole pull run through
JHE's wiring into JHE's own FHIR store."""

from datetime import timedelta

import pytest
import responses
from cryptography.fernet import Fernet
from django.core.cache import cache
from django.db import InterfaceError, OperationalError
from django.test import override_settings
from django.utils import timezone

from core.models import (
    CodeableConcept,
    DataSourceSupportedScope,
    EhrBrand,
    EhrBrandLocation,
    EhrVendor,
    FhirAuxResource,
    FhirSource,
    JheSetting,
    JheUser,
    PatientAccessJob,
    PatientIdentifier,
    Study,
    StudyDataSource,
    StudyPatient,
    StudyPatientScopeConsent,
)
from core.patient_access import directory
from core.patient_access.backends.jhe import JheBackend
from core.patient_access.consent import consenting_study_ids, require_consent
from core.patient_access.services import IdentifierConflict, attach_patient_identifier, pull_participant
from core.patient_access.wiring import get_module
from patient_access.core.interfaces import ConsentWithdrawn, DeliveryFailed, JobGone
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import Delivery, DeliveryStatus, JobStatus
from patient_access.core.pipeline import MAX_DELIVERY_ATTEMPTS, run_job
from patient_access.core.profiles import USCDI_PROFILE
from patient_access.core.vocab import BackendName, FailureCause, ScopeVersion, TypeChoice
from patient_access.testing.memory import MemoryBackend, MemorySpoolHandle
from patient_access.tests.helpers import ISS, Clock, job, participant

pytestmark = pytest.mark.django_db

TEST_KEY = Fernet.generate_key().decode()


class Progress:
    """Counts the lease checks. With `stop_after`, every check after that many raises `LeaseLost`,
    as the pipeline's does once the heartbeat finds the job gone."""

    def __init__(self, stop_after=None):
        self.checks, self.stop_after = 0, stop_after

    def started(self, upload):
        pass

    def ended(self, upload):
        pass

    def check(self):
        self.checks += 1
        if self.stop_after is not None and self.checks > self.stop_after:
            raise LeaseLost("j")


@pytest.fixture
def fhir_source(patient, device):
    return FhirSource.objects.create(patient=patient, data_source=device, label="Hospital")


@pytest.fixture
def consented(patient, device, organization):
    """A study using the data source, to which the patient consented its scope."""
    study = Study.objects.create(name="Lifespan", description="", organization=organization)
    StudyDataSource.objects.create(study=study, data_source=device)
    concept, _ = CodeableConcept.objects.get_or_create(
        coding_system="http://hl7.org/fhir/resource-types", coding_code="*", defaults={"text": "All FHIR Resources"}
    )
    DataSourceSupportedScope.objects.create(data_source=device, scope_code=concept)
    study_patient = StudyPatient.objects.create(study=study, patient=patient)
    StudyPatientScopeConsent.objects.create(
        study_patient=study_patient, scope_code=concept, consented=True, consented_time=timezone.now()
    )
    return study


def example_vendor() -> EhrBrand:
    """The test job's vendor row and a brand under it: the directory refuses a pull whose brand it
    cannot find (deleted on the admin page), so a pull that runs through the wiring names this one."""
    vendor = EhrVendor.objects.create(name="Example Vendor", ehr_client_id="cid")
    return EhrBrand.objects.create(name="Example Health", vendor=vendor, fhir_base_url=ISS)


def pull(patient, device, fhir_source, **overrides):
    brand = EhrBrand.objects.filter(vendor__name="Example Vendor").first()
    source = job().source
    values = {
        "participant": participant(patient_id=patient.id, data_source_id=device.id, fhir_source_id=fhir_source.id),
        "deliveries": [Delivery(backend=BackendName.JHE)],
        "source": source.model_copy(update={"endpoint_id": str(brand.id)}) if brand else source,
    } | overrides
    return job(**values)


def condition(i, text="HTN"):
    return {
        "resourceType": "Condition",
        "id": f"c{i}",
        "clinicalStatus": {
            "coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]
        },
        "code": {"text": text},
        "subject": {"reference": "Patient/p1"},
    }


def spool_with(*resources, patient_resource=True):
    spool = MemorySpoolHandle("j")
    if patient_resource:
        spool.append("Patient", {"resourceType": "Patient", "id": "p1", "name": [{"family": "Example"}]})
    for r in resources:
        spool.append(r["resourceType"], r)
    return spool


# --- the backend ---------------------------------------------------------------------------


def test_a_pull_lands_under_the_patients_fhir_source_with_counts_and_references(patient, device, fhir_source):
    spool = spool_with(condition(1), condition(2))
    receipt = JheBackend(Clock()).deliver(pull(patient, device, fhir_source), spool, Progress())
    assert receipt.backend is BackendName.JHE and receipt.fhir_source_id == fhir_source.id
    assert (receipt.created, receipt.updated, receipt.unchanged, receipt.rejected) == (3, 0, 0, 0)
    rows = FhirAuxResource.objects.filter(fhir_source=fhir_source)
    assert rows.count() == 3 and rows.filter(resource_type="Condition").count() == 2
    # The reference pass ran: the Conditions' subject now points at the stored Patient's JHE id.
    stored_patient = rows.get(resource_type="Patient")
    assert all(
        r.fhir_data["subject"]["reference"] == f"Patient/{stored_patient.pk}"
        for r in rows.filter(resource_type="Condition")
    )
    assert receipt.references.rows_indexed == 3 and receipt.references.refs_rewritten == 2
    assert all(r.ref_indexed for r in rows)


def test_a_repeated_delivery_refreshes_what_changed_and_leaves_the_rest(patient, device, fhir_source):
    backend = JheBackend(Clock())
    backend.deliver(pull(patient, device, fhir_source), spool_with(condition(1), condition(2)), Progress())
    again = backend.deliver(
        pull(patient, device, fhir_source), spool_with(condition(1), condition(2, text="HTN (updated)")), Progress()
    )
    # The Patient, which carries no reference, is found identical and left alone. The reference
    # pass rewrote the Conditions' stored subjects, so a re-import of c1's unchanged body finds a
    # changed record and writes it again, like c2 whose text changed: this is what resolving
    # references after every pull costs a repeat pull (plan question 7).
    assert (again.created, again.updated, again.unchanged, again.rejected) == (0, 2, 1, 0)
    assert FhirAuxResource.objects.filter(fhir_source=fhir_source).count() == 3


def test_a_rejected_resource_is_counted_and_the_pull_goes_on(patient, device, fhir_source, caplog):
    coverage = {
        "resourceType": "Coverage",
        "id": "cov-MRN-12345",
        "status": "active",
        "beneficiary": {"reference": "Patient/p1"},
        "payor": [{"reference": "Organization/1"}],  # dropped in conversion; the R5 Coverage is then invalid
    }
    receipt = JheBackend(Clock()).deliver(
        pull(patient, device, fhir_source), spool_with(condition(1), coverage), Progress()
    )
    assert receipt.created == 2 and receipt.rejected == 1 and receipt.rejected_by_type == {"Coverage": 1}
    assert not FhirAuxResource.objects.filter(resource_type="Coverage").exists()
    assert "12345" not in caplog.text and "Coverage rejected" in caplog.text  # statuses, never the record


@pytest.mark.parametrize("fault", [OperationalError("server closed the connection"), InterfaceError("closed")])
def test_a_store_that_cannot_be_written_is_a_delivery_failure_not_a_pile_of_rejections(
    patient, device, fhir_source, monkeypatch, fault
):
    # The import raises for a lost connection rather than rejecting the resource; here that is
    # the storage backend failing, which the pipeline retries. Nothing counts as rejected.
    def lost(resource_type, body, context):
        raise fault

    monkeypatch.setattr("core.patient_access.backends.jhe.import_r4_resource", lost)
    with pytest.raises(DeliveryFailed) as e:
        JheBackend(Clock()).deliver(pull(patient, device, fhir_source), spool_with(condition(1)), Progress())
    assert e.value.cause is FailureCause.STORAGE_BACKEND and str(e.value) == type(fault).__name__


def test_nothing_is_stripped_embedded_document_content_is_stored_as_it_arrives(patient, device, fhir_source):
    note = {
        "resourceType": "DocumentReference",
        "id": "d1",
        "status": "current",
        "content": [{"attachment": {"contentType": "text/plain", "data": "SGVsbG8="}}],
    }
    JheBackend(Clock()).deliver(
        pull(patient, device, fhir_source), spool_with(note, patient_resource=False), Progress()
    )
    stored = FhirAuxResource.objects.get(resource_type="DocumentReference")
    assert stored.fhir_data["content"][0]["attachment"]["data"] == "SGVsbG8="


def test_a_pull_whose_source_is_gone_is_a_configuration_failure(patient, device, fhir_source):
    j = pull(patient, device, fhir_source)
    fhir_source.delete()
    with pytest.raises(DeliveryFailed) as e:
        JheBackend(Clock()).deliver(j, spool_with(condition(1)), Progress())
    assert e.value.cause is FailureCause.CONFIGURATION
    assert not FhirAuxResource.objects.exists()


def test_a_lost_lease_stops_the_import_before_the_next_resource(patient, device, fhir_source):
    spool = spool_with(condition(1), condition(2), condition(3))
    with pytest.raises(LeaseLost):
        JheBackend(Clock()).deliver(pull(patient, device, fhir_source), spool, Progress(stop_after=2))
    rows = FhirAuxResource.objects.filter(fhir_source=fhir_source)
    assert rows.count() == 2  # two of the four resources; nothing after the lease was lost
    assert not any(r.ref_indexed for r in rows)  # and no reference pass


def test_a_lease_lost_after_the_last_resource_skips_the_reference_pass(patient, device, fhir_source):
    with pytest.raises(LeaseLost):
        JheBackend(Clock()).deliver(
            pull(patient, device, fhir_source), spool_with(condition(1)), Progress(stop_after=2)
        )
    rows = FhirAuxResource.objects.filter(fhir_source=fhir_source)
    assert rows.count() == 2 and not any(r.ref_indexed for r in rows)


def test_a_patient_deleted_during_delivery_stops_the_import(module, ehr, patient, device, fhir_source, consented):
    """The heartbeat cancels the lease when it finds the job row gone; the delivery stops at the
    next resource and the run ends as a deleted job, with nothing more written."""
    j = module.jobs.create(pull(patient, device, fhir_source, token_expires_at=timezone.now() + timedelta(hours=1)))
    assert module.jobs.claim(j.id, "w", timedelta(minutes=10))
    lease = Lease(job_id=j.id, worker="w")
    written = []

    def import_then_lose_the_job(resource_type, body, context):
        written.append(resource_type)
        PatientAccessJob.objects.filter(id=j.id).delete()
        lease.cancel()  # what the heartbeat does when it finds the row gone
        return real_import(resource_type, body, context)

    from core.patient_access.backends import jhe

    real_import = jhe.import_r4_resource
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(jhe, "import_r4_resource", import_then_lose_the_job)
        with pytest.raises(JobGone):
            run_job(lease, module.deps)
    assert written == ["Patient"]  # the EHR fixture returns the Patient and no Observations
    assert FhirAuxResource.objects.filter(fhir_source=fhir_source).count() == 1


# --- consent, identity, the directory -------------------------------------------------------


def test_consent_is_read_at_delivery_and_a_withdrawal_ends_the_pull(patient, device, fhir_source, consented):
    j = pull(patient, device, fhir_source)
    assert consenting_study_ids(patient, device) == (consented.id,)
    assert require_consent(j).study_ids == (consented.id,)
    StudyPatientScopeConsent.objects.update(consented=False)
    with pytest.raises(ConsentWithdrawn):
        require_consent(j)


def test_the_participant_names_jhes_rows(patient, device, fhir_source):
    p = pull_participant(patient, device, fhir_source, (3,))
    assert (p.patient_id, p.data_source_id, p.fhir_source_id, p.study_ids) == (
        patient.id,
        device.id,
        fhir_source.id,
        (3,),
    )
    assert p.fhir_source_uri.endswith(f"/{fhir_source.id}")


def test_the_hospitals_patient_id_is_attached_once_and_never_to_two_patients(patient):
    attach_patient_identifier(patient, ISS, "p1")
    attach_patient_identifier(patient, ISS, "p1")
    assert PatientIdentifier.objects.filter(system=ISS, value="p1").count() == 1
    other = JheUser.objects.create_user(email="other@example.org", user_type="patient").patient
    with pytest.raises(IdentifierConflict):
        attach_patient_identifier(other, ISS, "p1")


def test_the_directory_takes_the_scope_version_and_query_overrides_from_the_vendor_row(db):
    """Whatever the row is called: no vendor is matched by name any more."""
    EhrVendor.objects.create(
        name="Some Other EHR",
        ehr_client_id="cid",
        extra_scopes="patient/Binary.read",
        scope_version="v2",
        query_overrides=[{"row": "documents", "query": "DocumentReference"}],
    )
    settings = directory.source_settings("Some Other EHR")
    assert settings.registration.scope_version is ScopeVersion.V2
    assert "patient/Binary.rs" in settings.scopes(["patient/Observation.read"])  # extra scopes respelled too
    assert next(q.query for q in settings.fetch.queries if q.id == "documents") == "DocumentReference"


def test_a_smart_sandbox_row_without_overrides_gets_the_standard_table(db):
    """The name no longer picks a table: the override is on the row (migration 0059, or its defaults)."""
    EhrVendor.objects.create(name=EhrVendor.SMART_SANDBOX, ehr_client_id="cid")
    assert directory.source_settings(EhrVendor.SMART_SANDBOX).fetch == USCDI_PROFILE


def test_a_stored_setting_that_no_longer_passes_never_stops_the_vendor(db, caplog):
    """Written past the API's check (or by an older release): the row's own search and v1, logged."""
    EhrVendor.objects.create(
        name="Some EHR",
        ehr_client_id="cid",
        scope_version="v9",
        query_overrides=[{"row": "documents", "query": "Observation"}, {"row": "retired-row", "query": "Goal"}, "junk"],
    )
    with caplog.at_level("WARNING"):
        settings = directory.source_settings("Some EHR")
    assert settings.fetch == USCDI_PROFILE and settings.registration.scope_version is ScopeVersion.V1
    assert "unknown scope version" in caplog.text and "'documents'" in caplog.text


def test_the_directory_reads_the_vendor_row(db):
    vendor = EhrVendor.objects.create(
        name="Epic Sandbox", ehr_client_id="cid", skip_type_checklist=True, extra_scopes="profile"
    )
    brand = EhrBrand.objects.create(name="Mercy", vendor=vendor, fhir_base_url=ISS, npi_type_2="1234567890")
    location = EhrBrandLocation.objects.create(
        brand=brand, name="Mercy St. Louis", address_text="1 Main St", city="STL"
    )
    selection = directory.selection(str(location.id))
    assert selection.name == "Mercy St. Louis" and selection.endpoint.iss == ISS and selection.brand.npi == "1234567890"
    assert selection.endpoint.vendor == "Epic Sandbox"
    settings = directory.source_settings("Epic Sandbox")
    assert settings.registration.client_id == "cid" and settings.fetch == USCDI_PROFILE
    assert settings.registration.base_scopes == ("openid", "fhirUser", "launch/patient", "profile")
    assert settings.type_choice is TypeChoice.EHR
    with pytest.raises(KeyError):
        directory.selection("nope")
    EhrVendor.objects.filter(name="Epic Sandbox").update(ehr_client_id="")
    with pytest.raises(KeyError):
        directory.source_settings("Epic Sandbox")  # no client id: not set up


# --- a whole pull through JHE's wiring ------------------------------------------------------


def test_a_pull_runs_through_the_wiring_into_jhes_store(patient, device, fhir_source, consented, tmp_path):
    cache.clear()
    example_vendor()
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        module = get_module()
        j = module.jobs.create(pull(patient, device, fhir_source, token_expires_at=timezone.now() + timedelta(hours=1)))
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
            rsps.add(
                responses.GET,
                f"{ISS}/Observation",
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "Observation",
                                "id": "o1",
                                "status": "final",
                                "code": {"text": "Weight"},
                                "subject": {"reference": "Patient/p1"},
                            }
                        }
                    ],
                },
            )
            assert module.runner.run(j.id)
        done = module.jobs.get(j.id)
    assert done.status is JobStatus.DONE, done.failure
    (delivery,) = done.deliveries
    assert delivery.status is DeliveryStatus.DONE and delivery.receipt.created == 2
    assert done.participant.study_ids == (consented.id,)  # consent re-read at delivery
    assert done.credentials.ehr_access_token is None and done.source.ehr_patient_id is None
    assert FhirAuxResource.objects.filter(fhir_source=fhir_source).count() == 2
    assert not list(tmp_path.iterdir())  # the working directory is gone


# --- a FhirSource deleted while the pull runs ------------------------------------------------


@pytest.fixture
def ehr():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
        rsps.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
        yield rsps


@pytest.fixture
def module(tmp_path):
    cache.clear()
    example_vendor()
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        yield get_module()
    cache.clear()


def switch(key, value):
    """Save a JheSetting row as an operator would, and drop the cached value."""
    setting = JheSetting.objects.filter(key=f"patient_access.{key}").first() or JheSetting(key=f"patient_access.{key}")
    setting.set_value("bool" if isinstance(value, bool) else "string", value)
    setting.save()
    cache.clear()


@pytest.mark.parametrize("status", [JobStatus.FETCHING, JobStatus.RETRYING])
def test_a_fhir_source_deleted_mid_pull_ends_the_pull_as_a_configuration_failure_not_a_crash(
    module, ehr, patient, device, fhir_source, consented, status
):
    """The pull keeps saving after the delete (the row's foreign key is nulled and left alone),
    reaches delivery, and JHE's store says what is wrong: there is nothing to record it under."""
    j = module.jobs.create(
        pull(patient, device, fhir_source, status=status, token_expires_at=timezone.now() + timedelta(hours=1))
    )
    assert module.jobs.claim(j.id, "w", timedelta(minutes=10))
    lease = Lease(job_id=j.id, worker="w")
    fhir_source.delete()
    for _ in range(MAX_DELIVERY_ATTEMPTS):
        outcome = run_job(lease, module.deps)
    ended = outcome.job
    assert ended.status is JobStatus.FAILED and ended.failure_cause is FailureCause.CONFIGURATION
    assert ended.delivery(BackendName.JHE).attempts == MAX_DELIVERY_ATTEMPTS
    row = PatientAccessJob.objects.get(id=j.id)
    assert row.crashes == 0 and row.fhir_source_id is None and row.failure_cause == "configuration"


# --- the S3 settings follow the pull's deliveries, not today's switch ------------------------


@pytest.fixture
def s3(monkeypatch):
    """JHE's wiring with the S3 backend replaced by one that keeps what it is given and fails
    its first delivery. It records the settings each attempt was built with."""
    built = []
    state = {"fail": 1}

    def backend(s3_settings, bundle, clock):
        built.append(s3_settings)
        fail, state["fail"] = state["fail"], 0
        return MemoryBackend(BackendName.S3, fail_times=fail, s3=s3_settings, bundle=bundle, clock=clock)

    monkeypatch.setattr("core.patient_access.wiring.S3Backend", backend)
    return built


def test_a_pull_that_recorded_s3_still_delivers_there_after_s3_is_switched_off(
    module, ehr, s3, patient, device, fhir_source, consented
):
    """The switch decides what a new pull gets. This one started with both backends on, its S3
    delivery failed once, and the operator switched S3 off before the retry."""
    switch("s3.enabled", True)
    switch("s3.bucket", "study-ehr-pulls")
    both = [Delivery(backend=BackendName.JHE), Delivery(backend=BackendName.S3)]
    j = module.jobs.create(
        pull(patient, device, fhir_source, deliveries=both, token_expires_at=timezone.now() + timedelta(hours=1))
    )
    assert module.jobs.claim(j.id, "w", timedelta(minutes=10))
    lease = Lease(job_id=j.id, worker="w")
    first = run_job(lease, module.deps)
    assert first.job.status is JobStatus.RETRYING and first.delivery_retry_at is not None
    assert first.job.delivery(BackendName.JHE).status is DeliveryStatus.DONE

    switch("s3.enabled", False)
    done = run_job(lease, module.deps).job
    assert done.status is JobStatus.DONE, done.failure
    assert done.delivery(BackendName.S3).status is DeliveryStatus.DONE and done.delivery(BackendName.S3).attempts == 2
    assert [built.bucket for built in s3] == ["study-ehr-pulls", "study-ehr-pulls"]


def test_s3_switched_on_without_a_bucket_does_not_stall_a_pull_that_only_delivers_to_jhe(
    module, ehr, s3, patient, device, fhir_source, consented
):
    switch("s3.enabled", True)  # and no bucket
    j = module.jobs.create(pull(patient, device, fhir_source, token_expires_at=timezone.now() + timedelta(hours=1)))
    assert module.runner.run(j.id)
    done = module.jobs.get(j.id)
    assert done.status is JobStatus.DONE, done.failure
    assert s3 == []  # the S3 rows were never read for it


def test_s3_rows_that_cannot_be_used_fail_only_the_s3_delivery_of_a_pull_that_has_one(
    module, ehr, s3, patient, device, fhir_source, consented
):
    """No bucket: the S3 delivery's attempt fails as a configuration failure and is counted,
    while the same pull's delivery to JHE goes through."""
    both = [Delivery(backend=BackendName.JHE), Delivery(backend=BackendName.S3)]
    j = module.jobs.create(
        pull(patient, device, fhir_source, deliveries=both, token_expires_at=timezone.now() + timedelta(hours=1))
    )
    assert module.jobs.claim(j.id, "w", timedelta(minutes=10))
    outcome = run_job(Lease(job_id=j.id, worker="w"), module.deps)
    held = outcome.job
    assert held.status is JobStatus.RETRYING and held.failure_cause is FailureCause.CONFIGURATION
    assert held.delivery(BackendName.JHE).status is DeliveryStatus.DONE
    failed = held.delivery(BackendName.S3)
    assert failed.status is DeliveryStatus.RETRYING and failed.attempts == 1
    assert failed.failure_cause is FailureCause.CONFIGURATION and s3 == []
