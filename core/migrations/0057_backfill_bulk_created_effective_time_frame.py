from django.db import migrations

from core.fhir.effective_time_frame import extract_effective_time_frame

FIELDS = ["effective_date_time", "effective_period_start", "effective_period_end"]


def backfill(apps, schema_editor):
    # Rows inserted with bulk_create before Observation's queryset filled these columns (the Open
    # Wearables sync, seed_rich_demo, scripts/load_wearables.py) have all three NULL, so the
    # FHIR `date` search and `_sort` skip them. Same projection as 0041, for those rows only.
    Observation = apps.get_model("core", "Observation")
    undated = Observation.objects.filter(**{f"{field}__isnull": True for field in FIELDS})
    batch = []
    for observation in undated.iterator(chunk_size=1000):
        values = extract_effective_time_frame(observation.omh_data or {})
        if any(values):
            for field, value in zip(FIELDS, values, strict=True):
                setattr(observation, field, value)
            batch.append(observation)
        if len(batch) >= 1000:
            Observation.objects.bulk_update(batch, FIELDS)
            batch = []
    if batch:
        Observation.objects.bulk_update(batch, FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0056_omh_ieee_rebased_codes"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
