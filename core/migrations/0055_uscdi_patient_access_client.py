# The USCDI Patient Access client: the OAuth application the invitation names, its JheClient row
# with the invitation URL, its data source (scoped to every FHIR resource type), and the link
# between them. Created only when missing, matched by name, so an install that already made them
# by hand keeps its rows. One thing is changed on an existing row: a JheClient row whose
# invitation URL is blank is given one. The invitation URL and the OAuth redirect URI start with
# the site's URL by JHE's rule: the `site.url` settings row when it has a value, else SITE_URL.
# (The dev seed does not follow that rule for invitation URLs: it writes http://localhost:8000.)
# The reverse leaves the rows alone: a FhirSource may already point at the data source.

import secrets
import string

from django.conf import settings
from django.db import migrations

CLIENT_NAME = "USCDI Patient Access"
DATA_SOURCE_TYPE = "patient_app"
FHIR_RESOURCE_TYPES = "http://hl7.org/fhir/resource-types"
CONNECT_PATH = "/clients/uscdi-patient-access/"


def _client_id(length=40):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _site_url(apps):
    """As `get_setting("site.url", settings.SITE_URL)` reads it, from the historical model: the
    row an operator edits wins over the environment's value."""
    row = apps.get_model("core", "JheSetting").objects.filter(key="site.url").first()
    return row.value_string if row is not None and row.value_string else settings.SITE_URL


def create_client(apps, schema_editor):
    Application = apps.get_model(settings.OAUTH2_PROVIDER_APPLICATION_MODEL)
    CodeableConcept = apps.get_model("core", "CodeableConcept")
    DataSource = apps.get_model("core", "DataSource")
    DataSourceSupportedScope = apps.get_model("core", "DataSourceSupportedScope")
    JheClient = apps.get_model("core", "JheClient")
    ClientDataSource = apps.get_model("core", "ClientDataSource")
    site_url = _site_url(apps)

    # The wildcard scope concept: a data source scoped to it supplies FHIR resources of any type.
    # An install that never ran `seed` does not have it.
    star, _ = CodeableConcept.objects.get_or_create(
        coding_system=FHIR_RESOURCE_TYPES, coding_code="*", defaults={"text": "All FHIR Resources"}
    )
    data_source, _ = DataSource.objects.get_or_create(name=CLIENT_NAME, defaults={"type": DATA_SOURCE_TYPE})
    DataSourceSupportedScope.objects.get_or_create(data_source=data_source, scope_code=star)

    app = Application.objects.filter(name=CLIENT_NAME).first()
    if app is None:
        # A public client with PKCE, no secret, consent skipped (it is the site's own client),
        # redirecting to JHE's own OAuth callback for the invitation -> /o/token exchange. The
        # EHR callback (CONNECT_PATH + "callback") is registered with each EHR vendor, not here.
        app = Application.objects.create(
            name=CLIENT_NAME,
            client_id=_client_id(),
            client_secret="",
            client_type="public",
            authorization_grant_type="authorization-code",
            skip_authorization=True,
            redirect_uris=site_url + settings.OAUTH2_CALLBACK_PATH,
            algorithm="RS256",
        )
    jhe_client, created = JheClient.objects.get_or_create(application=app)
    if created or not jhe_client.invitation_url:
        jhe_client.invitation_url = f"{site_url}{CONNECT_PATH}?code=CODE"
        jhe_client.save()
    ClientDataSource.objects.get_or_create(client=app, data_source=data_source)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0054_patient_access_jobs"),
        # The swappable dependency alone resolves to oauth2_provider's first migration, whose
        # historical Application has no `algorithm` column (added in 0004).
        ("oauth2_provider", "0004_auto_20200902_2022"),
        migrations.swappable_dependency(settings.OAUTH2_PROVIDER_APPLICATION_MODEL),
    ]

    operations = [
        migrations.RunPython(create_client, migrations.RunPython.noop),
    ]
