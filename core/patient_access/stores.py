"""The engine's two stores over JHE's tables, claiming included. The edge where rows become
engine models: each row's `body` is the model's JSON; the secrets are an encrypted column; the
patient, source and data source are real foreign keys."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, Q, Value
from django.db.models.functions import Now
from django.utils import timezone
from pydantic import SecretStr, ValidationError

from core.models import PatientAccessAuthAttempt, PatientAccessJob
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import TERMINAL_STATUSES, AuthAttempt, Credentials, Job, JobId, JobStatus
from patient_access.core.vocab import FailureCause, FailureKind

from .crypto import Crypto

log = logging.getLogger("patient_access.stores")

_TERMINAL = [s.value for s in TERMINAL_STATUSES]


def _db_now_plus(delta: timedelta) -> ExpressionWrapper:
    """The database's clock plus `delta`. Lease times use one clock, the database's, so web and
    cron on different machines agree on when a lease has lapsed."""
    return ExpressionWrapper(Now() + Value(delta, output_field=DurationField()), output_field=DateTimeField())


class OrmAuthAttemptStore:
    def __init__(self, crypto: Crypto) -> None:
        self.crypto = crypto

    def create(self, attempt: AuthAttempt) -> None:
        PatientAccessAuthAttempt.objects.create(
            state=attempt.state,
            patient_id=attempt.patient_id,
            code_verifier_enc=self.crypto.encrypt(attempt.code_verifier.get_secret_value()),
            body=attempt.model_dump(mode="json", exclude={"code_verifier"}),
            expires_at=attempt.expires_at,
        )

    def consume(self, state: str) -> AuthAttempt:
        now = timezone.now()
        with transaction.atomic():
            spent = PatientAccessAuthAttempt.objects.filter(
                state=state, used_at__isnull=True, expires_at__gt=now
            ).update(used_at=now)
            if not spent:
                raise KeyError(state)
            row = PatientAccessAuthAttempt.objects.get(state=state)
        return AuthAttempt.model_validate({**row.body, "code_verifier": self.crypto.decrypt(row.code_verifier_enc)})

    def sweep(self, older_than: timedelta) -> int:
        deleted, _ = PatientAccessAuthAttempt.objects.filter(expires_at__lt=timezone.now() - older_than).delete()
        return int(deleted)


class OrmJobStore:
    def __init__(self, crypto: Crypto) -> None:
        self.crypto = crypto

    # --- serde

    def _credentials_enc(self, c: Credentials) -> str:
        values = {
            "ehr_access_token": c.ehr_access_token.get_secret_value() if c.ehr_access_token else None,
            "spool_key": c.spool_key.get_secret_value() if c.spool_key else None,
        }
        return self.crypto.encrypt(json.dumps(values)) if any(values.values()) else ""

    def _credentials(self, token: str) -> Credentials:
        if not token:
            return Credentials()
        values = json.loads(self.crypto.decrypt(token))
        return Credentials(
            ehr_access_token=SecretStr(values["ehr_access_token"]) if values.get("ehr_access_token") else None,
            spool_key=SecretStr(values["spool_key"]) if values.get("spool_key") else None,
        )

    @staticmethod
    def view(row: PatientAccessJob) -> Job:
        """The row's job without its credentials: for read-only screens (the admin)."""
        return Job.model_validate(row.body)

    def _job(self, row: PatientAccessJob) -> Job:
        job = Job.model_validate(row.body)
        job.credentials = self._credentials(row.credentials_enc)
        job.updated_at = row.updated_at
        return job

    def _columns(self, job: Job) -> dict[str, object]:
        """The row's own columns, from the job."""
        return {
            "status": job.status.value,
            "failure_cause": job.failure_cause.value if job.failure_cause else None,
            "patient_id": job.participant.patient_id,
            "fhir_source_id": job.participant.fhir_source_id,
            "data_source_id": job.participant.data_source_id,
            "body": job.model_dump(mode="json"),
            "credentials_enc": self._credentials_enc(job.credentials),
            "working_dir": job.spool_ref,
            "retry_at": job.retry_at,
            "finished_at": job.finished_at,
        }

    # --- JobStore

    def create(self, job: Job) -> Job:
        row = PatientAccessJob(created_at=job.created_at)
        job = job.model_copy(update={"id": row.id})
        job.credentials = job.credentials.model_copy()
        for name, value in self._columns(job).items():
            setattr(row, name, value)
        row.save(force_insert=True)
        job.updated_at = row.updated_at
        return job

    def get(self, job_id: JobId) -> Job:
        try:
            return self._job(PatientAccessJob.objects.get(id=job_id))
        except PatientAccessJob.DoesNotExist:
            raise KeyError(job_id) from None

    def save(self, job: Job, lease: Lease) -> None:
        """An UPDATE of the job's columns only, fenced by the lease: the lease columns belong to
        claim / renew / release, and a worker that lost the row writes nothing."""
        now = timezone.now()
        updated = PatientAccessJob.objects.filter(id=job.id, lease_owner=lease.worker).update(
            **self._columns(job), updated_at=now
        )
        if not updated:
            if PatientAccessJob.objects.filter(id=job.id).exists():
                raise LeaseLost(job.id)
            raise KeyError(job.id)
        job.updated_at = now

    def claim(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        return bool(
            PatientAccessJob.objects.filter(id=job_id)
            .exclude(status__in=_TERMINAL)
            .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=Now()) | Q(lease_owner=worker))
            .update(lease_owner=worker, lease_expires_at=_db_now_plus(lease))
        )

    def claim_next(self, worker: str, lease: timedelta, exclude: frozenset[JobId] = frozenset()) -> JobId | None:
        runnable = ~Q(status__in=_TERMINAL) & (Q(retry_at__isnull=True) | Q(retry_at__lte=Now()))
        free = Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lt=Now())
        with transaction.atomic():
            row = (
                PatientAccessJob.objects.select_for_update(skip_locked=True)
                .filter(runnable & free)
                .exclude(id__in=exclude)
                .order_by("created_at")
                .only("id")
                .first()
            )
            if row is None:
                return None
            PatientAccessJob.objects.filter(id=row.id).update(lease_owner=worker, lease_expires_at=_db_now_plus(lease))
            return str(row.id)

    def renew(self, job_id: JobId, worker: str, lease: timedelta) -> bool:
        return bool(
            PatientAccessJob.objects.filter(id=job_id, lease_owner=worker).update(lease_expires_at=_db_now_plus(lease))
        )

    def release(self, job_id: JobId, worker: str) -> None:
        PatientAccessJob.objects.filter(id=job_id, lease_owner=worker).update(lease_owner=None, lease_expires_at=None)

    def record_crash(self, lease: Lease) -> int:
        mine = PatientAccessJob.objects.filter(id=lease.job_id, lease_owner=lease.worker)
        if not mine.update(crashes=F("crashes") + 1):
            raise LeaseLost(lease.job_id)
        return int(mine.values_list("crashes", flat=True).get())

    def fail_crashed(self, lease: Lease, failure: str) -> None:
        """Ends the job without loading it as a Job: the body may be exactly what fails to
        validate. The body written back is the most that still reads as a failed job (`_ended`),
        so the patient's list shows the failure rather than breaking on the row."""
        with transaction.atomic():
            row = PatientAccessJob.objects.select_for_update().filter(id=lease.job_id, lease_owner=lease.worker).first()
            if row is None:
                raise LeaseLost(lease.job_id)
            now = timezone.now()
            PatientAccessJob.objects.filter(id=row.id).update(
                status=JobStatus.FAILED.value,
                failure_cause=FailureCause.JHE.value,
                body=self._ended(row, failure, now),
                credentials_enc="",
                retry_at=None,
                finished_at=now,
                updated_at=now,
            )

    @staticmethod
    def _ended(row: PatientAccessJob, failure: str, now: datetime) -> Mapping[str, object]:
        """The row's body as a terminal failure. First the body as it is with the ending fields
        patched in; if that no longer validates, the same ending over only the parts that still
        do (participant, source, the row's own columns), progress dropped; if even those are
        gone, the patched body as it is, which the list then leaves out (`for_patient`)."""
        body = dict(row.body) if isinstance(row.body, dict) else {}
        ending = {
            "status": JobStatus.FAILED.value,
            "failure": failure,
            "failure_kind": FailureKind.CONTACT_STUDY.value,
            "failure_cause": FailureCause.JHE.value,
            "retry_at": None,
            "finished_at": now.isoformat(),
        }
        patched = {**body, **ending}
        skeleton = {
            "id": row.id,
            "participant": body.get("participant"),
            "source": body.get("source"),
            "deliveries": body.get("deliveries", []),
            "spool_ref": row.working_dir,
            "runs": body.get("runs", 0),
            "created_at": row.created_at.isoformat(),
            **ending,
        }
        for candidate in (patched, skeleton):
            try:
                return Job.model_validate(candidate).model_dump(mode="json")
            except ValidationError:
                continue
        log.warning("pull %s ended by the crash cap, but its row no longer reads as a job", row.id)
        return patched

    def for_patient(self, patient_id: int, data_source_id: int | None = None, limit: int = 20) -> list[Job]:
        """A patient's pulls, newest first (for the "your pulls" screens), for one data source
        when given. A row the crash cap ended with nothing left to read is left out."""
        rows = PatientAccessJob.objects.filter(patient_id=patient_id)
        if data_source_id is not None:
            rows = rows.filter(data_source_id=data_source_id)
        out: list[Job] = []
        for row in rows.order_by("-created_at")[:limit]:
            try:
                out.append(self._job(row))
            except ValidationError:
                log.warning("pull %s left out of the patient's list: its row no longer reads as a job", row.id)
        return out

    def live_spool_refs(self) -> frozenset[str]:
        refs = (
            PatientAccessJob.objects.exclude(status__in=_TERMINAL)
            .exclude(working_dir__isnull=True)
            .values_list("working_dir", flat=True)
        )
        return frozenset(str(r) for r in refs if r)
