"""A schema version is not a different measure (jupyterhealth/omh-shim#36, #215).

omh-shim 3.x emits ``omh:heart-rate:3.0`` where 2.x emitted ``2.0``. Existing studies,
consents and readers are keyed on the 2.0 code, so both versions have to behave as one
measure: nothing an existing deployment relies on may stop returning data.
"""

import pytest

from core.models import CodeableConcept, Observation, StudyPatientScopeConsent
from core.models.codeable_concept import measure_prefix

from .utils import Code, add_observations, add_patient_to_study, coding_system_for, create_study

HR_2 = "omh:heart-rate:2.0"
HR_3 = "omh:heart-rate:3.0"


@pytest.mark.parametrize(
    "code, prefix",
    [(HR_2, "omh:heart-rate:"), ("QuestionnaireResponse", None), (None, None)],
)
def test_measure_prefix(code, prefix):
    assert measure_prefix(code) == prefix


def test_same_measure_does_not_cross_measures_or_namespaces(db):
    for code in (HR_2, HR_3, "omh:heart-rate-variability:1.0", "omh:sleep-episode:1.1", "ieee:sleep-episode:1.0"):
        CodeableConcept.objects.get_or_create(
            coding_system=coding_system_for(code), coding_code=code, defaults={"text": code}
        )
    hr_2 = CodeableConcept.objects.get(coding_code=HR_2)
    sleep = CodeableConcept.objects.get(coding_code="omh:sleep-episode:1.1")

    assert set(CodeableConcept.same_measure([hr_2]).values_list("coding_code", flat=True)) == {HR_2, HR_3}
    assert set(CodeableConcept.same_measure([sleep]).values_list("coding_code", flat=True)) == {"omh:sleep-episode:1.1"}
    assert not CodeableConcept.same_measure([]).exists()


def test_study_scoped_to_old_version_sees_new_version_data(user, organization, patient):
    """The existing-deployment case: a study requested 2.0 before the upgrade, data now arrives as 3.0."""
    study = create_study(organization=organization, codes=[HR_2])
    add_patient_to_study(patient, study)
    add_observations(patient=patient, code=HR_2, n=2)
    add_observations(patient=patient, code=HR_3, n=3)
    add_observations(patient=patient, code=Code.BloodPressure, n=4)

    visible = Observation.for_practitioner_organization_study_patient(user.id, None, study.id, None, None)
    assert sorted(o.coding_code for o in visible) == [HR_2] * 2 + [HR_3] * 3

    searched = Observation.fhir_search(user.id, study_id=study.id)
    assert sorted(o.codeable_concept.coding_code for o in searched) == [HR_2] * 2 + [HR_3] * 3


@pytest.mark.parametrize("asked_for", [HR_2, HR_3])
def test_search_by_either_version_returns_both(user, organization, patient, asked_for):
    add_observations(patient=patient, code=HR_2, n=2)
    add_observations(patient=patient, code=HR_3, n=3)
    add_observations(patient=patient, code=Code.BloodPressure, n=4)

    found = Observation.fhir_search(user.id, coding_pairs=[(Code.OpenMHealth.value, asked_for)])
    assert sorted(o.codeable_concept.coding_code for o in found) == [HR_2] * 2 + [HR_3] * 3


def test_consent_to_old_version_covers_new_version(organization, patient):
    """A patient who consented to 2.0 does not have to re-consent for 3.0 data to be accepted."""
    study = create_study(organization=organization, codes=[HR_2])
    add_patient_to_study(patient, study)
    # 0054 added the 3.0 code to every database, so an existing deployment has it after migrate.
    hr_3 = CodeableConcept.objects.get(coding_system=Code.OpenMHealth.value, coding_code=HR_3)
    bp, _ = CodeableConcept.objects.get_or_create(
        coding_system=Code.OpenMHealth.value, coding_code=Code.BloodPressure.value, defaults={"text": "bp"}
    )

    covered = patient.consent_covered_scopes()
    assert covered.filter(pk=hr_3.pk).exists()
    assert not covered.filter(pk=bp.pk).exists()
    # What the patient is shown and what a client reads back is still exactly what they consented to.
    assert [c.coding_code for c in patient.consolidated_consented_scopes()] == [HR_2]


def test_a_no_to_one_version_is_a_no_to_every_version(organization, patient):
    """Declining the measure covers no version of it; a yes in any study covers every version."""
    study = create_study(organization=organization, codes=[HR_2])
    add_patient_to_study(patient, study)
    StudyPatientScopeConsent.objects.filter(study_patient__patient=patient).update(consented=False)
    assert not patient.consent_covered_scopes().exists()

    other = create_study(name="other", organization=organization, codes=[HR_3])
    add_patient_to_study(patient, other)
    assert set(patient.consent_covered_scopes().values_list("coding_code", flat=True)) == {HR_2, HR_3}
