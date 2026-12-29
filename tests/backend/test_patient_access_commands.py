"""The pull's operator surface: the sweep and check commands, the admin pages, and the off switch."""

import io
import logging
import os
import time
from datetime import timedelta

import pytest
import responses
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from core.admin import PatientAccessJobAdmin
from core.models import FhirSource, JheSetting, JheUser, Patient, PatientAccessAuthAttempt, PatientAccessJob
from core.patient_access.settings import backends_for_new_pull
from core.patient_access.wiring import NotConfigured, get_module, working_dir_problem
from patient_access.core.interfaces import state_sha256
from patient_access.core.lease import Lease
from patient_access.core.models import DocumentRecord, DocumentResult, DocumentSource, JobStatus
from patient_access.tests.helpers import attempt, job, participant

pytestmark = pytest.mark.django_db

TEST_KEY = Fernet.generate_key().decode()


@pytest.fixture
def fhir_source(patient, device):
    return FhirSource.objects.create(patient=patient, data_source=device, label="Hospital")


def pull(patient, device, fhir_source, **overrides):
    values = {
        "participant": participant(patient_id=patient.id, data_source_id=device.id, fhir_source_id=fhir_source.id)
    } | overrides
    return job(job_id="", **values)


def test_when_not_enabled_the_pull_is_off_and_the_sweep_does_nothing():
    # Keys alone do not turn it on.
    with override_settings(PATIENT_ACCESS_ENABLED=False, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        with pytest.raises(NotConfigured):
            get_module()
        out = io.StringIO()
        call_command("patient_access_run_jobs", stdout=out)
        assert "PATIENT_ACCESS_ENABLED is not set" in out.getvalue()
        with pytest.raises(CommandError, match="PATIENT_ACCESS_ENABLED is not set"):
            call_command("patient_access_check")


def test_enabled_without_keys_fails_startup():
    with pytest.raises(ImproperlyConfigured, match="PATIENT_ACCESS_ENCRYPTION_KEYS is empty"):
        with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[]):
            pass


def test_a_key_that_is_not_a_fernet_key_fails_startup():
    with pytest.raises(ImproperlyConfigured, match="ENCRYPTION_KEYS"):
        with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=["not a key"]):
            pass


def orphan_folder(root, name="job-orphan"):
    """A working directory no pull refers to, old enough for cleanup to take it."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "Patient.ndjson").write_text("x")
    old = time.time() - 7 * 3600
    os.utime(folder, (old, old))
    return folder


# The sweep runs each pull in a thread of its pool, on that thread's own database connection:
# the rows have to be committed for it to see them.
@pytest.mark.django_db(transaction=True)
def test_the_sweep_cleans_this_containers_disk_and_runs_the_queued_pulls(patient, device, fhir_source, tmp_path):
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        module = get_module()
        orphan = orphan_folder(tmp_path)
        expired = timezone.now() - timedelta(minutes=1)
        ids = [module.jobs.create(pull(patient, device, fhir_source, token_expires_at=expired)).id for _ in range(3)]
        out = io.StringIO()
        call_command("patient_access_run_jobs", stdout=out)
        assert "ran 3 pull(s); deleted 1 working director(ies)" in out.getvalue()
        assert not orphan.exists()
        for job_id in ids:
            assert module.jobs.get(job_id).status is JobStatus.FAILED  # the token had expired
            row = PatientAccessJob.objects.get(id=job_id)
            assert row.failure_cause == "authorization" and row.lease_owner is None


# --- the working directory -------------------------------------------------------------------


def test_the_default_working_directory_is_an_absolute_path_of_the_pulls_own():
    assert settings.PATIENT_ACCESS_WORKING_DIR and working_dir_problem(settings.PATIENT_ACCESS_WORKING_DIR) is None


@pytest.mark.parametrize(
    "bad",
    [
        "",
        ".",
        "relative/dir",
        "/",
        str(settings.BASE_DIR),
        str(settings.BASE_DIR.parent),
        f"{settings.BASE_DIR}/core/..",
    ],
)
def test_a_working_directory_cleanup_must_not_be_pointed_at_fails_startup(bad):
    """Cleanup deletes folders under the working directory. An empty value used to mean the
    process's current directory, which for the sweep is the application's."""
    with pytest.raises(ImproperlyConfigured, match="PATIENT_ACCESS_WORKING_DIR"):
        with override_settings(
            PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=bad
        ):
            pass


def test_a_working_directory_under_the_application_is_allowed_and_any_is_ignored_when_the_pull_is_off():
    under = str(settings.BASE_DIR / "local" / "patient-access")  # the dev stack's
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=under
    ):
        assert str(get_module().spool.root) == under
    with override_settings(PATIENT_ACCESS_ENABLED=False, PATIENT_ACCESS_WORKING_DIR=""):
        with pytest.raises(NotConfigured):
            get_module()


def test_a_pull_in_the_web_process_cleans_that_process_disk_and_starts_the_timer(
    patient, device, fhir_source, tmp_path
):
    """Building the module starts nothing; the first pull starts the hourly timer, and every
    pull is followed by a cleanup of the process's own disk."""
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        module = get_module()
        assert module.cleaner._started is False
        orphan = orphan_folder(tmp_path)
        j = module.jobs.create(
            pull(patient, device, fhir_source, token_expires_at=timezone.now() - timedelta(minutes=1))
        )
        run_in_web = module.dispatcher.inner.run  # what the dispatched thread runs
        assert run_in_web(j.id) is True
        assert module.jobs.get(j.id).status is JobStatus.FAILED  # the token had expired
        assert not orphan.exists() and module.cleaner._started is True
    assert module.cleaner._stop.is_set()  # stopped with the module


# --- one session per sign-in -----------------------------------------------------------------


def test_two_sign_ins_do_not_share_a_session_or_its_cookies():
    """A session keeps the cookies a server sets. One for the whole process would send what one
    patient's sign-in received with the next patient's."""
    url = "https://ehr.example.org/token"
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        module = get_module()
        first, second = module.new_http(), module.new_http()
    assert first is not second and first.cookies is not second.cookies
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, url, json={}, headers={"Set-Cookie": "session=patient-one; Path=/"})
        first.get(url)
        second.get(url)
        first.get(url)
        assert "Cookie" not in rsps.calls[1].request.headers  # the second sign-in sends nothing of the first's
        assert rsps.calls[2].request.headers["Cookie"] == "session=patient-one"  # what a shared session would send
    assert second.get_adapter(url).max_retries.total == first.get_adapter(url).max_retries.total == 3


def test_the_check_command_reports_the_backends_and_needs_a_bucket_when_s3_is_on(tmp_path):
    cache.clear()
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        out = io.StringIO()
        call_command("patient_access_check", stdout=out)
        assert "backends on: jhe" in out.getvalue() and "no bucket to check" in out.getvalue()
        setting = JheSetting(key="patient_access.s3.enabled", value_type="bool")
        setting.set_value("bool", True)
        setting.save()
        cache.clear()
        with pytest.raises(CommandError, match="s3.bucket is not set"):
            call_command("patient_access_check")


def test_the_check_command_refuses_what_a_new_pull_is_refused_for(tmp_path):
    """One rule for both: the command reports what `backends_for_new_pull` raises, in its words."""
    cache.clear()
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        for key, value_type, value in [
            ("s3.enabled", "bool", True),
            ("s3.bucket", "string", "study-ehr-pulls"),
            ("s3.access_key_id", "string", "AKIAEXAMPLE"),  # without its secret
        ]:
            setting = JheSetting(key=f"patient_access.{key}", value_type=value_type)
            setting.set_value(value_type, value)
            setting.save()
        cache.clear()
        with pytest.raises(CommandError) as e:
            call_command("patient_access_check")
        with pytest.raises(ValueError) as refused:
            backends_for_new_pull()
        assert str(e.value) == f"settings: {refused.value}" and "AKIAEXAMPLE" not in str(e.value)


def test_the_http_librarys_request_lines_stay_out_of_the_log(caplog):
    """urllib3 logs each request line at DEBUG, and a search URL carries the hospital's patient id."""
    line = '"GET /fhir/Observation?category=laboratory&patient=ehr-p1 HTTP/1.1" 200'
    caplog.set_level(logging.DEBUG)
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        logging.getLogger("urllib3.connectionpool").debug(line)
    assert "ehr-p1" not in caplog.text


@pytest.mark.parametrize(
    "name", ["botocore.endpoint", "botocore.parsers", "boto3.resources.action", "s3transfer.tasks"]
)
def test_the_aws_sdks_request_lines_stay_out_of_the_log(caplog, name):
    """botocore logs each request's parameters at DEBUG, the body included: for an upload, a
    part of the bundle."""
    caplog.set_level(logging.DEBUG)
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        logging.getLogger(name).debug(
            "Making request for OperationModel(name=UploadPart) with params: {'body': b'NAME'}"
        )
    assert "UploadPart" not in caplog.text


# --- the admin -------------------------------------------------------------------------------

HOSPITAL_PATIENT_ID = "eHOSPITAL-PATIENT-0001"


@pytest.fixture
def root():
    client = Client()
    client.force_login(JheUser.objects.create_superuser(email="root@example.org", password="pw"))
    return client


def stored(patient, device, fhir_source, status):
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        return get_module().jobs.create(pull(patient, device, fhir_source, status=status))


def test_a_patient_with_a_pull_in_progress_can_be_deleted_in_the_admin(root, patient, device, fhir_source):
    """The cascade is not held up by the pull's own delete rule; the pull goes with the patient."""
    running = stored(patient, device, fhir_source, JobStatus.FETCHING)
    url = reverse("admin:core_patient_delete", args=[patient.id])
    confirm = root.get(url)
    assert confirm.status_code == 200 and "permission" not in confirm.content.decode().lower()
    assert root.post(url, {"post": "yes"}).status_code == 302
    assert not Patient.objects.filter(id=patient.id).exists()
    assert not PatientAccessJob.objects.filter(id=running.id).exists()


def test_a_running_pull_cannot_be_deleted_from_its_own_page_or_the_lists_bulk_action(
    root, patient, device, fhir_source
):
    running = stored(patient, device, fhir_source, JobStatus.FETCHING)
    done = stored(patient, device, fhir_source, JobStatus.DONE)
    page = reverse("admin:core_patientaccessjob_delete", args=[running.id])
    refused = root.post(page, {"post": "yes"})
    assert refused.status_code == 200 and "still running" in refused.content.decode()
    bulk = {"action": "delete_selected", "_selected_action": [running.id, done.id], "post": "yes"}
    refused = root.post(reverse("admin:core_patientaccessjob_changelist"), bulk)
    assert refused.status_code == 200 and "still running" in refused.content.decode()
    assert PatientAccessJob.objects.filter(id__in=[running.id, done.id]).count() == 2
    # A pull that has ended goes, from its page or in bulk.
    assert root.post(reverse("admin:core_patientaccessjob_delete", args=[done.id]), {"post": "yes"}).status_code == 302
    assert list(PatientAccessJob.objects.values_list("id", flat=True)) == [running.id]


def test_deleting_a_pull_deletes_its_working_directory_once_the_delete_commits(
    patient, device, fhir_source, tmp_path, django_capture_on_commit_callbacks
):
    """With its patient or on its own: the row was the only thing that named the folder."""
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        module = get_module()
        j = module.jobs.create(pull(patient, device, fhir_source, status=JobStatus.FETCHING))
        handle = module.spool.open(j.id, b"k" * 32)
        handle.close()
        held = module.jobs.get(j.id)
        held.spool_ref = handle.ref
        assert module.jobs.claim(j.id, "w", timedelta(seconds=60))
        module.jobs.save(held, Lease(job_id=j.id, worker="w"))
        assert handle.path.is_dir()
        with django_capture_on_commit_callbacks(execute=True):
            patient.jhe_user.delete()
            assert handle.path.is_dir()  # not before the delete commits
        assert not handle.path.exists() and not PatientAccessJob.objects.exists()
        with django_capture_on_commit_callbacks(execute=True):
            PatientAccessJob.objects.all().delete()  # nothing left: and a folder already gone is fine


def test_deleting_a_pull_with_the_feature_off_touches_no_folder(patient, device, fhir_source):
    running = stored(patient, device, fhir_source, JobStatus.FETCHING)
    with override_settings(PATIENT_ACCESS_ENABLED=False):
        PatientAccessJob.objects.filter(id=running.id).delete()
    assert not PatientAccessJob.objects.exists()


def test_a_pulls_page_shows_chosen_fields_and_never_the_raw_body(root, patient, device, fhir_source):
    """While a pull runs its row holds the hospital's patient id and the document records.
    The page shows the pull through the engine's model: status, health system, deliveries,
    failure, counts and timings."""
    j = pull(patient, device, fhir_source, status=JobStatus.FETCHING)
    j.source = j.source.model_copy(update={"ehr_patient_id": HOSPITAL_PATIENT_ID})
    j.documents.record(
        DocumentRecord(
            blob_id="b" * 16,
            source=DocumentSource.DOCUMENT_REFERENCE,
            referenced_by="DocumentReference/eHOSPITAL-NOTE-0001",
            attachment_index=0,
            content_type="application/pdf",
            result=DocumentResult.STORED,
            size=10,
            sha256="0" * 64,
        )
    )
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        created = get_module().jobs.create(j)
    row = PatientAccessJob.objects.get(id=created.id)
    assert HOSPITAL_PATIENT_ID in str(row.body) and "eHOSPITAL-NOTE-0001" in str(row.body)
    page = root.get(reverse("admin:core_patientaccessjob_change", args=[created.id]))
    html = page.content.decode()
    assert page.status_code == 200
    assert HOSPITAL_PATIENT_ID not in html and "eHOSPITAL-NOTE-0001" not in html
    assert "ehr_patient_id" not in html and "ehr-token" not in html and row.credentials_enc not in html
    for shown in ("Example Health", "s3: pending (0)", "fetching", "documents: 1 stored, 10 bytes", "0 run(s)"):
        assert shown in html, shown
    model_admin = PatientAccessJobAdmin(PatientAccessJob, AdminSite())
    assert "body" not in model_admin.fields and "credentials_enc" not in model_admin.fields
    listing = root.get(reverse("admin:core_patientaccessjob_changelist")).content.decode()
    assert "Example Health" in listing and HOSPITAL_PATIENT_ID not in listing


def test_the_attempts_pages_are_ordinary_and_carry_neither_the_state_nor_its_hash(root, patient):
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        a = attempt(
            state="a-live-state-value", patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10)
        )
        get_module().attempts.create(a)
    row = PatientAccessAuthAttempt.objects.get()
    listing = root.get(reverse("admin:core_patientaccessauthattempt_changelist"))
    page = root.get(reverse("admin:core_patientaccessauthattempt_change", args=[row.pk]))
    assert listing.status_code == 200 and page.status_code == 200
    # The list links to each attempt's page, by its id, and has the usual bulk actions.
    assert reverse("admin:core_patientaccessauthattempt_change", args=[row.pk]) in listing.content.decode()
    assert 'name="action"' in listing.content.decode()
    for html in (listing.content.decode(), page.content.decode()):
        assert "a-live-state-value" not in html and state_sha256("a-live-state-value") not in html
        assert row.code_verifier_enc not in html and "callback_cookie_sha256" not in html
