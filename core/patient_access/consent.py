"""Consent for a pull: a patient may launch, and a pull may deliver, only while the patient has
consented a study to this data source. Read at launch, at the callback and again just before
each backend's delivery (the engine's consent check), so a withdrawal between callback and
delivery writes nothing more."""

from __future__ import annotations

from core.models import DataSource, DataSourceSupportedScope, Patient, StudyPatientScopeConsent
from patient_access.core.interfaces import ConsentWithdrawn
from patient_access.core.models import Job, Participant

WITHDRAWN = "You are no longer sharing your records with this study, so nothing more was delivered."


def consenting_study_ids(patient: Patient, data_source: DataSource) -> tuple[int, ...]:
    """Studies that use this data source and to which the patient consented one of its scopes."""
    scopes = DataSourceSupportedScope.objects.filter(data_source=data_source).values("scope_code")
    ids = (
        StudyPatientScopeConsent.objects.filter(
            consented=True,
            study_patient__patient=patient,
            study_patient__study__studydatasource__data_source=data_source,
            scope_code__in=scopes,
        )
        .values_list("study_patient__study_id", flat=True)
        .distinct()
    )
    return tuple(sorted(ids))


def require_consent(job: Job) -> Participant:
    """The engine's consent check. Returns the participant with the studies the patient consents
    to now, so the bundle names those rather than the list fixed when the pull started."""
    participant = job.participant
    patient = Patient.objects.filter(id=participant.patient_id).first()
    data_source = DataSource.objects.filter(id=participant.data_source_id).first()
    study_ids = consenting_study_ids(patient, data_source) if patient and data_source else ()
    if not study_ids:
        raise ConsentWithdrawn(WITHDRAWN)
    return participant.model_copy(update={"study_ids": study_ids})
