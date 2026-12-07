# Two sign-in settings on the EhrVendor row, so what JHE knows about a vendor's sign-in is on the
# row an operator can see and edit, not in code matched by name. The data step sets the rows the
# code used to match by name (EhrVendor.DEFAULTS_BY_NAME): Epic's own authorization screen asks
# the patient which record types to share, and `profile` is the sign-in scope JHE has always sent
# Epic; Oracle Health serves a document's content only to a token that also carries
# patient/Binary.read. A scope an operator already put on a row is kept. The reverse leaves the
# rows alone, since the columns it removes are all the step wrote.

from django.db import migrations, models

EPIC_ROW_NAMES = ("Epic Sandbox", "Epic Production")
ORACLE_HEALTH_ROW_NAMES = ("Oracle Health Sandbox", "Oracle Health Production")
BINARY_READ = "patient/Binary.read"


def set_sign_in_defaults(apps, schema_editor):
    EhrVendor = apps.get_model("core", "EhrVendor")
    EhrVendor.objects.filter(name__in=EPIC_ROW_NAMES).update(skip_type_checklist=True, extra_scopes="profile")
    for vendor in EhrVendor.objects.filter(name__in=ORACLE_HEALTH_ROW_NAMES):
        scopes = vendor.extra_scopes.split()
        if BINARY_READ not in scopes:
            vendor.extra_scopes = " ".join([*scopes, BINARY_READ])
            vendor.save(update_fields=["extra_scopes"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0052_drop_identifier_columns"),
    ]

    operations = [
        migrations.AddField(
            model_name="ehrvendor",
            name="skip_type_checklist",
            field=models.BooleanField(
                default=False,
                help_text="The EHR's own authorization screen asks the patient which record types to share, so "
                "the server-side pull skips JHE's checklist and requests every supported scope (Epic). The EHR "
                "Patient Portal shows its checklist regardless.",
            ),
        ),
        migrations.AddField(
            model_name="ehrvendor",
            name="extra_scopes",
            field=models.TextField(
                blank=True,
                default="",
                help_text="Scopes requested in addition to openid fhirUser launch/patient, for an EHR whose "
                "sign-in or records need more (Epic: profile; Oracle Health: patient/Binary.read). Stored "
                "space-separated.",
            ),
        ),
        migrations.RunPython(set_sign_in_defaults, migrations.RunPython.noop),
    ]
