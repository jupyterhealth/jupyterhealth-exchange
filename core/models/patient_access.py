"""The server-side EHR pull's tables: a pending hospital sign-in, a pull, and a connection.

Each row keeps the engine's model as JSON (`body`, the one source of truth for its shape;
``patient_access.core.models``) beside the columns that are queried, joined or secret: the
patient (a real foreign key, so the record goes when the patient goes), the status and lease for
claiming, the failure cause an operator filters on, the encrypted secrets.
"""

from __future__ import annotations

import uuid

from django.db import models

from patient_access.core.models import ConnectionStatus, JobStatus
from patient_access.core.vocab import FailureCause


def new_job_id() -> str:
    return uuid.uuid4().hex


class PatientAccessAuthAttempt(models.Model):
    """One pending hospital sign-in, from the redirect to the return. Single use; purged a day
    after it expires. The OAuth `state` is a live secret until the callback spends it, so the
    table does not hold it: the row is found by the state's SHA-256, and has an ordinary id."""

    state_sha256 = models.CharField(max_length=64, unique=True)  # hex; the state itself is not stored
    patient = models.ForeignKey("Patient", on_delete=models.CASCADE, related_name="patient_access_attempts")
    code_verifier_enc = models.TextField()  # the PKCE verifier, encrypted
    body = models.JSONField()  # the AuthAttempt, minus the verifier and the state
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "patient access sign-in attempt"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"sign-in attempt for patient {self.patient_id}"


class PatientAccessJob(models.Model):
    """One pull, from the callback to the end of delivery, and its record afterwards."""

    id = models.CharField(primary_key=True, max_length=32, default=new_job_id)
    patient = models.ForeignKey("Patient", on_delete=models.CASCADE, related_name="patient_access_jobs")
    # The hospital connection the pull is recorded under, and the data source the pull is for.
    # The record survives either being deleted.
    fhir_source = models.ForeignKey(
        "FhirSource", on_delete=models.SET_NULL, null=True, blank=True, related_name="patient_access_jobs"
    )
    data_source = models.ForeignKey(
        "DataSource", on_delete=models.SET_NULL, null=True, blank=True, related_name="patient_access_jobs"
    )
    status = models.CharField(max_length=20, db_index=True, choices=[(s.value, s.value) for s in JobStatus])
    failure_cause = models.CharField(
        max_length=20, null=True, blank=True, choices=[(c.value, c.value) for c in FailureCause]
    )
    body = models.JSONField()  # the Job, minus its credentials
    credentials_enc = models.TextField(blank=True, default="")  # the hospital token and the pull's key, encrypted
    working_dir = models.CharField(max_length=200, null=True, blank=True)  # the pull's folder; null once deleted
    retry_at = models.DateTimeField(null=True, blank=True)  # not before this does a worker pick the job up again
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # The runner's lease: written only by claim / renew / release, never by save.
    lease_owner = models.CharField(max_length=200, null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    # Runs that raised out of the pipeline. Kept on the row, not in the body, so it counts even
    # when the body is what fails to load; the runner ends the job after MAX_CRASHES.
    crashes = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "patient access pull"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "lease_expires_at"], name="core_pa_job_status_lease")]

    def __str__(self) -> str:
        return f"pull {self.id} ({self.status})"


class PatientAccessConnection(models.Model):
    """A refresh token kept between pulls, and what it is for (`patient_access/core/connections.py`).

    The patient is a plain column, not a foreign key: when the patient is deleted the row stays,
    ENDING, until the sweep has revoked the token at the EHR (or given up, after a day); it then
    holds no token and nothing that names the patient at the hospital."""

    id = models.CharField(primary_key=True, max_length=32, default=new_job_id)
    status = models.CharField(max_length=10, db_index=True, choices=[(s.value, s.value) for s in ConnectionStatus])
    patient_id = models.BigIntegerField()
    endpoint_id = models.CharField(max_length=200)  # the brand
    body = models.JSONField()  # the participant and the source; the hospital's patient id goes once ENDED
    refresh_token_enc = models.TextField(blank=True, default="")  # encrypted; empty once ended
    revoke = models.BooleanField(default=False)  # ENDING: revoke the token at the EHR, not only drop it
    ended_reason = models.CharField(max_length=200, blank=True, default="")
    retries = models.PositiveSmallIntegerField(default=0)  # repeat pulls since the last success
    next_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_job_id = models.CharField(max_length=32, null=True, blank=True)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "patient access connection"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["patient_id", "endpoint_id"], name="core_pa_conn_patient_endpoint")]

    def __str__(self) -> str:
        return f"connection {self.id} ({self.status})"
