from django.db import migrations

OMH = "https://w3id.org/openmhealth"

# Open mHealth's versions rebuilt on the IEEE 1752 utility schemas (jupyterhealth/omh-shim#36).
# Added next to the existing codes, never in place of them: stored observations, study scopes
# and patient consents keep pointing at the version they were created with.
# (new code, label, the version it sits next to)
CODES = [
    ("omh:heart-rate:3.0", "Heart Rate (OMH 3.0)", "omh:heart-rate:2.0"),
    ("omh:oxygen-saturation:3.0", "Oxygen saturation (OMH 3.0)", "omh:oxygen-saturation:2.0"),
    ("omh:respiratory-rate:3.0", "Respiratory rate (OMH 3.0)", "omh:respiratory-rate:2.0"),
]


def add_codes(apps, schema_editor):
    CodeableConcept = apps.get_model("core", "CodeableConcept")
    DataSourceSupportedScope = apps.get_model("core", "DataSourceSupportedScope")
    for code, text, previous in CODES:
        concept, _ = CodeableConcept.objects.get_or_create(
            coding_system=OMH, coding_code=code, defaults={"text": text}
        )
        # A data source that supplies the earlier version supplies this one too, so a study
        # that requests the new code is still offered that source on the consent screen.
        # Study scope requests and patient consents are deliberately not copied: they are
        # matched by measure at read time (CodeableConcept.same_measure).
        supported = DataSourceSupportedScope.objects.filter(
            scope_code__coding_system=OMH, scope_code__coding_code=previous
        )
        for data_source_id in supported.values_list("data_source_id", flat=True):
            DataSourceSupportedScope.objects.get_or_create(data_source_id=data_source_id, scope_code=concept)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0055_uscdi_patient_access_client"),
    ]

    operations = [
        # Reverse is a no-op: a code may already be referenced by observations.
        migrations.RunPython(add_codes, migrations.RunPython.noop),
    ]
