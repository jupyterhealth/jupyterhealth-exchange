"""The engine's stores over JHE's tables, claiming included. The edge where rows become engine
models: each row's `body` is the model's JSON; the secrets are an encrypted column; a job's
patient, source and data source are real foreign keys (a connection's patient is not: its token
is revoked after the patient is gone)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta

from cryptography.fernet import InvalidToken
from django.db import transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, Q, Value
from django.db.models.expressions import RawSQL
from django.db.models.functions import Now
from django.utils import timezone
from pydantic import SecretStr, ValidationError

from core.models import PatientAccessAuthAttempt, PatientAccessConnection, PatientAccessJob
from patient_access.core.interfaces import JobGone, JobUnreadable, state_sha256
from patient_access.core.lease import Lease, LeaseLost
from patient_access.core.models import (
    TERMINAL_STATUSES,
    AuthAttempt,
    Connection,
    ConnectionStatus,
    Credentials,
    Job,
    JobId,
    JobStatus,
)
from patient_access.core.vocab import FailureCause, FailureKind

from .crypto import Crypto

log = logging.getLogger("patient_access.stores")

_TERMINAL = [s.value for s in TERMINAL_STATUSES]


def _db_now_plus(delta: timedelta) -> ExpressionWrapper:
    """The database's clock plus `delta`. Lease times use one clock, the database's, so web and
    cron on different machines agree on when a lease has lapsed."""
    return ExpressionWrapper(Now() + Value(delta, output_field=DurationField()), output_field=DateTimeField())


UNKNOWN_ATTEMPT = "sign-in attempt"  # all a KeyError says: never the state
CREDENTIALS_UNREADABLE = (
    "the pull's credentials can no longer be read: the key they were encrypted with is not in "
    "PATIENT_ACCESS_ENCRYPTION_KEYS"
)


class OrmAuthAttemptStore:
    """The row is found by the SHA-256 of the state. The state itself is a live secret until the
    callback spends it and is nowhere in the table: not the key, not in `body`."""

    def __init__(self, crypto: Crypto) -> None:
        self.crypto = crypto

    def create(self, attempt: AuthAttempt) -> None:
        PatientAccessAuthAttempt.objects.create(
            state_sha256=state_sha256(attempt.state),
            patient_id=attempt.patient_id,
            code_verifier_enc=self.crypto.encrypt(attempt.code_verifier.get_secret_value()),
            body=attempt.model_dump(mode="json", exclude={"code_verifier", "state"}),
            expires_at=attempt.expires_at,
        )

    def consume(self, state: str) -> AuthAttempt:
        now = timezone.now()
        digest = state_sha256(state)
        with transaction.atomic():
            spent = PatientAccessAuthAttempt.objects.filter(
                state_sha256=digest, used_at__isnull=True, expires_at__gt=now
            ).update(used_at=now)
            if not spent:
                raise KeyError(UNKNOWN_ATTEMPT)
            row = PatientAccessAuthAttempt.objects.get(state_sha256=digest)
        try:
            verifier = self.crypto.decrypt(row.code_verifier_enc)
        except InvalidToken:
            # The key it was encrypted with was dropped. The attempt is spent and of no use:
            # the patient starts again, as for any attempt that is not there.
            log.error("a sign-in attempt's verifier no longer decrypts (a key was removed); the patient starts again")
            raise KeyError(UNKNOWN_ATTEMPT) from None
        return AuthAttempt.model_validate({**row.body, "state": state, "code_verifier": verifier})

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
        """The row's job without its credentials, which are not decrypted: for read-only screens
        (the admin, the patient's list), which must not depend on the encryption keys."""
        job = Job.model_validate(row.body)
        job.updated_at = row.updated_at
        return job

    def _job(self, row: PatientAccessJob) -> Job:
        """Raises JobUnreadable when the credentials no longer decrypt with any configured key."""
        job = self.view(row)
        try:
            job.credentials = self._credentials(row.credentials_enc)
        except InvalidToken:
            raise JobUnreadable(FailureCause.CONFIGURATION, CREDENTIALS_UNREADABLE) from None
        return job

    def _columns(self, job: Job) -> dict[str, object]:
        """The columns a worker writes on every save. Not the patient, the FhirSource or the
        data source: those are set once, when the job is created (`_links`). The row's foreign
        keys then follow the database (a deleted FhirSource or data source nulls its column),
        and a save by a pull still running never writes a deleted row's id back."""
        return {
            "status": job.status.value,
            "failure_cause": job.failure_cause.value if job.failure_cause else None,
            "body": job.model_dump(mode="json"),
            "credentials_enc": self._credentials_enc(job.credentials),
            "working_dir": job.spool_ref,
            "retry_at": job.retry_at,
            "finished_at": job.finished_at,
        }

    @staticmethod
    def _links(job: Job) -> dict[str, object]:
        """The row's foreign keys, written when the job is created and never again."""
        return {
            "patient_id": job.participant.patient_id,
            "fhir_source_id": job.participant.fhir_source_id,
            "data_source_id": job.participant.data_source_id,
        }

    # --- JobStore

    def create(self, job: Job) -> Job:
        row = PatientAccessJob(created_at=job.created_at)
        job = job.model_copy(update={"id": row.id})
        job.credentials = job.credentials.model_copy()
        for name, value in (self._links(job) | self._columns(job)).items():
            setattr(row, name, value)
        row.save(force_insert=True)
        job.updated_at = row.updated_at
        return job

    def get(self, job_id: JobId) -> Job:
        try:
            return self._job(PatientAccessJob.objects.get(id=job_id))
        except PatientAccessJob.DoesNotExist:
            raise JobGone(job_id) from None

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
            raise JobGone(job.id)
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

    def fail_unloaded(self, lease: Lease, failure: str, cause: FailureCause) -> None:
        """Ends the job without loading it as a Job: the body may be exactly what fails to
        validate, or the credentials what fails to decrypt. The body written back is the most
        that still reads as a failed job (`_ended`), so the patient's list shows the failure
        rather than breaking on the row, and it is erased as `Job.erase` erases any ended pull."""
        with transaction.atomic():
            row = PatientAccessJob.objects.select_for_update().filter(id=lease.job_id, lease_owner=lease.worker).first()
            if row is None:
                raise LeaseLost(lease.job_id)
            now = timezone.now()
            PatientAccessJob.objects.filter(id=row.id).update(
                status=JobStatus.FAILED.value,
                failure_cause=cause.value,
                body=self._ended(row, failure, cause, now),
                credentials_enc="",
                retry_at=None,
                finished_at=now,
                updated_at=now,
            )

    @staticmethod
    def _ended(row: PatientAccessJob, failure: str, cause: FailureCause, now: datetime) -> Mapping[str, object]:
        """The row's body as a terminal failure, without what an ended pull does not keep (the
        hospital's patient id, the document records, the token's expiry). First the body as it
        is with the ending fields patched in; if that no longer validates, the same ending over
        only the parts that still do (participant, source, the row's own columns), progress
        dropped. Either is erased by `Job.erase`, the pipeline's own. If even those are gone, the
        patched body with the same fields removed by name, which the list then leaves out
        (`for_patient`)."""
        body = dict(row.body) if isinstance(row.body, dict) else {}
        ending = {
            "status": JobStatus.FAILED.value,
            "failure": failure,
            "failure_kind": FailureKind.CONTACT_STUDY.value,
            "failure_cause": cause.value,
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
                job = Job.model_validate(candidate)
            except ValidationError:
                continue
            job.erase()
            return job.model_dump(mode="json")
        log.warning("pull %s was ended, but its row no longer reads as a job", row.id)
        source = patched.get("source")
        return {
            **{k: v for k, v in patched.items() if k not in ("documents", "token_expires_at")},
            "source": {**source, "ehr_patient_id": None} if isinstance(source, dict) else None,
        }

    def for_patient(self, patient_id: int, data_source_id: int | None = None, limit: int = 20) -> list[Job]:
        """A patient's pulls, newest first (for the "your pulls" screens), for one data source
        when given. Read without the credentials (`view`), so a pull whose key was dropped is
        listed like any other. A row that was ended with nothing left to read is left out."""
        rows = PatientAccessJob.objects.filter(patient_id=patient_id)
        if data_source_id is not None:
            rows = rows.filter(data_source_id=data_source_id)
        out: list[Job] = []
        for row in rows.order_by("-created_at")[:limit]:
            try:
                out.append(self.view(row))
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


_ACTIVE = ConnectionStatus.ACTIVE.value
_ENDING = ConnectionStatus.ENDING.value
# An ended connection keeps its row for the record, but not the hospital's id for the patient.
_WITHOUT_EHR_PATIENT_ID = RawSQL("jsonb_set(body, '{source,ehr_patient_id}', 'null'::jsonb)", [])


class OrmConnectionStore:
    """Connections as rows; the refresh token encrypted. Every change is one conditional UPDATE
    (`ConnectionStore`), so concurrent writers cannot undo each other."""

    def __init__(self, crypto: Crypto) -> None:
        self.crypto = crypto

    def _connection(self, row: PatientAccessConnection) -> Connection:
        body = row.body if isinstance(row.body, dict) else {}
        try:
            token = self.crypto.decrypt(row.refresh_token_enc) if row.refresh_token_enc else None
        except InvalidToken:
            # Its encryption key is gone from the settings: the token cannot be used or revoked.
            log.warning("connection %s: refresh token no longer decrypts; treated as held by none", row.id)
            token = None
        return Connection.model_validate(
            {
                "id": row.id,
                "participant": body.get("participant"),
                "source": body.get("source"),
                "status": row.status,
                "refresh_token": token,
                "revoke": row.revoke,
                "ended_reason": row.ended_reason or None,
                "retries": row.retries,
                "next_retry_at": row.next_retry_at,
                "last_job_id": row.last_job_id,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "ended_at": row.ended_at,
            }
        )

    @staticmethod
    def _ended(reason: str, now: datetime) -> dict[str, object]:
        return {
            "status": ConnectionStatus.ENDED.value,
            "refresh_token_enc": "",
            "revoke": False,
            "ended_reason": reason[:200],
            "ended_at": now,
            "next_retry_at": None,
            "body": _WITHOUT_EHR_PATIENT_ID,
        }

    def create(self, connection: Connection) -> Connection:
        token = connection.refresh_token
        with transaction.atomic():
            PatientAccessConnection.objects.filter(
                status=_ACTIVE,
                patient_id=connection.participant.patient_id,
                endpoint_id=connection.source.endpoint_id,
            ).update(**self._ended("replaced by a newer connection", timezone.now()))
            row = PatientAccessConnection(
                status=connection.status.value,
                patient_id=connection.participant.patient_id,
                endpoint_id=connection.source.endpoint_id,
                body={
                    "participant": connection.participant.model_dump(mode="json"),
                    "source": connection.source.model_dump(mode="json"),
                },
                refresh_token_enc=self.crypto.encrypt(token.get_secret_value()) if token else "",
                created_at=connection.created_at,
            )
            row.save(force_insert=True)
        return self._connection(row)

    def get(self, connection_id: str) -> Connection:
        try:
            return self._connection(PatientAccessConnection.objects.get(id=connection_id))
        except PatientAccessConnection.DoesNotExist:
            raise KeyError(connection_id) from None

    def renewed(self, connection_id: str, refresh_token: SecretStr | None, now: datetime) -> None:
        if refresh_token is None:
            return
        PatientAccessConnection.objects.filter(id=connection_id, status=_ACTIVE).update(
            refresh_token_enc=self.crypto.encrypt(refresh_token.get_secret_value()), updated_at=now
        )

    def end(self, connection_id: str, reason: str, revoke: bool, now: datetime) -> None:
        active = PatientAccessConnection.objects.filter(id=connection_id, status=_ACTIVE)
        if revoke:
            active.exclude(refresh_token_enc="").update(
                status=_ENDING,
                revoke=True,
                ended_reason=reason[:200],
                ended_at=now,
                next_retry_at=None,
                updated_at=now,
            )
        # Whatever is still ACTIVE (no revoke asked, or no token to revoke) ends at once.
        active.update(**self._ended(reason, now), updated_at=now)

    def active_for(self, patient_id: int) -> list[Connection]:
        rows = PatientAccessConnection.objects.filter(patient_id=patient_id, status=_ACTIVE).exclude(
            refresh_token_enc=""
        )
        return [self._connection(r) for r in rows]

    def schedule_retry(self, connection_id: str, job_id: JobId, at: datetime, max_retries: int) -> int | None:
        with transaction.atomic():
            row = (
                PatientAccessConnection.objects.select_for_update()
                .filter(id=connection_id, status=_ACTIVE, retries__lt=max_retries)
                .exclude(refresh_token_enc="")
                .first()
            )
            if row is None:
                return None
            retries = row.retries + 1
            PatientAccessConnection.objects.filter(id=row.id).update(
                retries=retries, next_retry_at=at, last_job_id=job_id, updated_at=timezone.now()
            )
            return retries

    def succeeded(self, connection_id: str, job_id: JobId) -> None:
        PatientAccessConnection.objects.filter(id=connection_id).update(
            retries=0, next_retry_at=None, last_job_id=job_id, updated_at=timezone.now()
        )

    def claim_due(self, now: datetime) -> Connection | None:
        with transaction.atomic():
            row = (
                PatientAccessConnection.objects.select_for_update(skip_locked=True)
                .filter(status=_ACTIVE, next_retry_at__lte=now)
                .exclude(refresh_token_enc="")
                .order_by("next_retry_at")
                .first()
            )
            if row is None:
                return None
            PatientAccessConnection.objects.filter(id=row.id).update(next_retry_at=None)
            row.next_retry_at = None
        return self._connection(row)

    def ending(self) -> list[Connection]:
        return [self._connection(r) for r in PatientAccessConnection.objects.filter(status=_ENDING)]

    def revoked(self, connection_id: str, now: datetime) -> None:
        PatientAccessConnection.objects.filter(id=connection_id, status=_ENDING).update(
            status=ConnectionStatus.ENDED.value, refresh_token_enc="", body=_WITHOUT_EHR_PATIENT_ID, updated_at=now
        )
