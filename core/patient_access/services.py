"""JHE's own records for a pull: who it is for, and the hospital's id for the patient."""

from __future__ import annotations

from core.models import DataSource, FhirSource, Patient, PatientIdentifier
from core.models.fhir_aux_resource import fhir_source_uri
from patient_access.core.models import Participant


class IdentifierConflict(Exception):
    """The hospital's patient is already linked to another JHE patient. Safe to show the patient."""


def pull_participant(
    patient: Patient, data_source: DataSource, fhir_source: FhirSource, study_ids: tuple[int, ...]
) -> Participant:
    """Who a pull is for, in the engine's terms."""
    return Participant(
        patient_id=patient.id,
        data_source_id=data_source.id,
        fhir_source_id=fhir_source.id,
        fhir_source_uri=fhir_source_uri(fhir_source.id),
        study_ids=study_ids,
    )


def attach_patient_identifier(patient: Patient, system: str, value: str) -> None:
    """Additively link the hospital's patient id to this JHE patient, as the browser client does
    (`save_patient_identifier`): idempotent, never replaces another identifier, refuses one that
    belongs to someone else."""
    identifier, _ = PatientIdentifier.objects.get_or_create(system=system, value=value, defaults={"patient": patient})
    if identifier.patient_id != patient.id:
        raise IdentifierConflict(
            "This health record is already linked to another person in this study. Please contact your study team."
        )
