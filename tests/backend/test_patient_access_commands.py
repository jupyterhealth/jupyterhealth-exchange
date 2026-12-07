"""The pull's operator surface: the sweep and check commands, the admin pages, and the off switch."""

import io
import logging
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from core.admin import PatientAccessJobAdmin
from core.models import FhirSource, JheSetting, JheUser, PatientAccessJob
from core.patient_access.wiring import NotConfigured, get_module
from patient_access.core.models import JobStatus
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


def test_the_sweep_runs_a_queued_pull(patient, device, fhir_source, tmp_path):
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        module = get_module()
        j = module.jobs.create(
            pull(patient, device, fhir_source, token_expires_at=timezone.now() - timedelta(minutes=1))
        )
        out = io.StringIO()
        call_command("patient_access_run_jobs", stdout=out)
        assert "ran 1 pull" in out.getvalue()
        assert module.jobs.get(j.id).status is JobStatus.FAILED  # the token had expired
        assert PatientAccessJob.objects.get(id=j.id).failure_cause == "authorization"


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


def test_the_http_librarys_request_lines_stay_out_of_the_log(caplog):
    """urllib3 logs each request line at DEBUG, and a search URL carries the hospital's patient id."""
    line = '"GET /fhir/Observation?category=laboratory&patient=ehr-p1 HTTP/1.1" 200'
    caplog.set_level(logging.DEBUG)
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        logging.getLogger("urllib3.connectionpool").debug(line)
    assert "ehr-p1" not in caplog.text


class _User:
    """A request user as the admin sees it: `has_perm` is all the base check asks."""

    is_active = True
    is_staff = True
    is_superuser = False

    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed

    def has_perm(self, perm: str) -> bool:
        return self.allowed


def test_the_admin_lets_only_a_user_with_the_permission_delete_and_never_a_running_pull(patient, device, fhir_source):
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        store = get_module().jobs
        done = PatientAccessJob.objects.get(
            id=store.create(pull(patient, device, fhir_source, status=JobStatus.DONE)).id
        )
        running = PatientAccessJob.objects.get(
            id=store.create(pull(patient, device, fhir_source, status=JobStatus.FETCHING)).id
        )
    model_admin = PatientAccessJobAdmin(PatientAccessJob, AdminSite())
    request = RequestFactory().get("/")
    request.user = _User(allowed=False)
    assert model_admin.has_delete_permission(request) is False
    assert model_admin.has_delete_permission(request, done) is False
    request.user = _User(allowed=True)
    assert model_admin.has_delete_permission(request, done) is True
    assert model_admin.has_delete_permission(request, running) is False
    assert model_admin.deliveries(done) == "s3: pending (0)"


def test_the_admin_pages_render_and_the_attempts_page_never_carries_a_live_state(patient, device, fhir_source):
    with override_settings(PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY]):
        module = get_module()
        a = attempt(patient_id=patient.id, expires_at=timezone.now() + timedelta(minutes=10))
        module.attempts.create(a)
        module.jobs.create(pull(patient, device, fhir_source))
    superuser = Client()
    superuser.force_login(JheUser.objects.create_superuser(email="root@example.org", password="pw"))
    attempts = superuser.get(reverse("admin:core_patientaccessauthattempt_changelist"))
    assert attempts.status_code == 200 and a.state not in attempts.content.decode()
    jobs = superuser.get(reverse("admin:core_patientaccessjob_changelist"))
    assert jobs.status_code == 200 and "Example Health" in jobs.content.decode()
