"""USCDI Patient Access in JHE: the page, the launch and its callback cookie, the callback's order
of checks, the job endpoints, sign-out, the client's migration, and one pull end to end into a
(moto) bucket and JHE's own store."""

import base64
import hashlib
import importlib
import io
import json
import logging
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
import responses
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.apps import apps as django_apps
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.forms.models import model_to_dict
from django.test import Client, override_settings
from django.test.utils import override_script_prefix
from django.utils import timezone
from moto import mock_aws
from oauth2_provider.models import AccessToken, RefreshToken, get_application_model

from core.models import (
    ClientDataSource,
    CodeableConcept,
    DataSource,
    DataSourceSupportedScope,
    EhrBrand,
    EhrBrandLocation,
    EhrVendor,
    FhirAuxResource,
    FhirSource,
    JheClient,
    JheSetting,
    JheUser,
    PatientAccessAuthAttempt,
    PatientAccessJob,
    PatientIdentifier,
    PatientInvitation,
    StudyClient,
    StudyDataSource,
    StudyPatientScopeConsent,
    StudyScopeRequest,
)
from core.patient_access.wiring import get_module
from core.views.uscdi_patient_access import (
    CALLBACK_COOKIE_PREFIX,
    CALLBACK_COOKIE_SECONDS,
    CLIENT_NAME,
    DeliveryExtent,
    Reason,
)
from patient_access.core.flow import FlowErrorKind
from patient_access.core.models import Delivery, DeliveryStatus, JobStatus
from patient_access.core.smart import clear_discovery_cache
from patient_access.core.vocab import BackendName, FailureKind

from .utils import add_patient_to_study, create_study

ISS = "https://ehr.example.org/fhir"
AUTHORIZE = "https://ehr.example.org/authorize"
TOKEN = "https://ehr.example.org/token"
CONNECT = "/clients/uscdi-patient-access/"
CALLBACK = "/clients/uscdi-patient-access/callback"
LAUNCH = "/api/v1/uscdi-patient-access/launch"
BRANDS = "/api/v1/uscdi-patient-access/brands"
SITE = "https://jhe.example.org"
SIGN_OUT = "/api/v1/uscdi-patient-access/sign-out"
TEST_KEY = Fernet.generate_key().decode()
BUCKET = "pulls"


@pytest.fixture(autouse=True)
def fresh_settings_cache():
    """get_setting caches per process; a rolled-back row from another test must not linger."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def module_on(tmp_path):
    with override_settings(
        PATIENT_ACCESS_ENABLED=True, PATIENT_ACCESS_ENCRYPTION_KEYS=[TEST_KEY], PATIENT_ACCESS_WORKING_DIR=str(tmp_path)
    ):
        yield get_module()


MIGRATION = "0055_uscdi_patient_access_client"


@pytest.fixture(autouse=True)
def client_rows(db):
    """The client's rows, as an install has them: these tests make what they need, like the
    rest of the suite, with the function migration 0055 runs. They do not count on the rows a
    migration left in the test database, which are not there in every run: a test that commits
    for real empties every table when it ends, and a test database kept between runs starts the
    next run from that."""
    importlib.import_module(f"core.migrations.{MIGRATION}").create_client(django_apps, None)


@pytest.fixture
def world(db, organization, patient):
    """The client (migration 0055 made it), its data source, a study the patient consented to,
    and one EHR facility on a vendor row set up as the SMART sandbox's defaults set it up."""
    app = get_application_model().objects.get(name=CLIENT_NAME)
    app.redirect_uris = "http://testserver/auth/callback"
    app.save()
    ds = DataSource.objects.get(name=CLIENT_NAME)
    star = CodeableConcept.objects.get(coding_system="http://hl7.org/fhir/resource-types", coding_code="*")
    study = create_study(organization=organization)
    StudyScopeRequest.objects.create(study=study, scope_code=star)
    StudyDataSource.objects.create(study=study, data_source=ds)
    add_patient_to_study(patient, study)
    vendor = EhrVendor.objects.create(
        name="SMART Sandbox",
        ehr_client_id="client-1",
        supported_scopes="patient/Patient.read patient/Observation.read",
        query_overrides=[{"row": "documents", "query": "DocumentReference"}],
    )
    brand = EhrBrand.objects.create(name="Example Health", vendor=vendor, fhir_base_url=ISS)
    location = EhrBrandLocation.objects.create(brand=brand, name="Example Clinic", address_text="1 Main St")
    return {"app": app, "ds": ds, "study": study, "location": location, "patient": patient}


@pytest.fixture
def ehr():
    clear_discovery_cache()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(
            responses.GET,
            f"{ISS}/.well-known/smart-configuration",
            json={"authorization_endpoint": AUTHORIZE, "token_endpoint": TOKEN},
        )
        yield rsps
    clear_discovery_cache()


def bearer(user, app) -> dict[str, str]:
    """A real OAuth access token for `user`, as the shell holds after redeeming the link."""
    token = AccessToken.objects.create(
        user=user,
        application=app,
        token=f"token-{secrets.token_hex(8)}",
        expires=timezone.now() + timedelta(hours=1),
        scope="openid",
    )
    return {"HTTP_AUTHORIZATION": f"Bearer {token.token}"}


def patient_browser(world) -> Client:
    """The patient's browser: the bearer token on every request, and Django's CSRF checks on, as
    in production. Its cookie jar keeps what the launch sets."""
    return Client(enforce_csrf_checks=True, **bearer(world["patient"].jhe_user, world["app"]))


def launch_body(world, scopes=("patient/Observation.read",), **fields) -> dict:
    return {
        "location_id": str(world["location"].id),
        "data_source_id": world["ds"].id,
        "scopes": list(scopes),
        **fields,
    }


def launch(browser: Client, world, scopes=("patient/Observation.read",), **fields):
    """The connect step's launch, as the client sends it: JSON with the bearer token."""
    return browser.post(LAUNCH, launch_body(world, scopes, **fields), content_type="application/json")


def authorize_url(r) -> str:
    assert r.status_code == 200, r.content
    url = r.json()["authorizeUrl"]
    assert url.startswith(AUTHORIZE), url
    return url


def state_of(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


def cookie_name(state: str) -> str:
    return f"{CALLBACK_COOKIE_PREFIX}{hashlib.sha256(state.encode()).hexdigest()[:16]}"


def launched(world, browser: Client | None = None):
    browser = browser or patient_browser(world)
    return browser, state_of(authorize_url(launch(browser, world)))


def token_response(ehr, patient="ehr-p1", scope="openid patient/Observation.read"):
    ehr.add(
        responses.POST,
        TOKEN,
        json={"access_token": "ehr-token", "token_type": "Bearer", "patient": patient, "scope": scope},
    )


def refused(r) -> str:
    """A refusal's redirect: the error route with a reason from the closed set, and nothing else
    in the URL."""
    assert r.status_code == 302, r.content
    url = urlparse(r["Location"])
    query = parse_qs(url.query)
    assert url.path == CONNECT and set(query) == {"route", "reason"} and query["route"] == ["error"], r["Location"]
    return Reason(query["reason"][0]).value


def token_endpoint_called(ehr) -> bool:
    return any(c.request.method == "POST" for c in ehr.calls)


def set_setting(key, value_type, value):
    s, _ = JheSetting.objects.get_or_create(key=key, defaults={"value_type": value_type})
    s.set_value(value_type, value)
    s.save()
    cache.clear()


# --- the migration ---------------------------------------------------------------------------


def test_applying_the_migration_gives_a_database_the_client_its_data_source_and_the_link(db):
    """What a new database gets: the migration applied by Django's own executor to a database
    with none of the rows, not its function called by hand. It is marked unapplied and applied
    again (it only inserts rows, so nothing has to be undone and no later migration moves)."""
    get_application_model().objects.filter(name=CLIENT_NAME).delete()
    DataSource.objects.filter(name=CLIENT_NAME).delete()
    CodeableConcept.objects.filter(coding_system="http://hl7.org/fhir/resource-types", coding_code="*").delete()
    assert not JheClient.objects.exists() and not ClientDataSource.objects.exists()
    set_setting("site.url", "string", SITE)  # the operator's row wins over SITE_URL, as everywhere in JHE
    executor = MigrationExecutor(connection)
    executor.recorder.record_unapplied("core", MIGRATION)
    executor.loader.build_graph()
    assert [(m.app_label, m.name) for m, backwards in executor.migration_plan([("core", MIGRATION)])] == [
        ("core", MIGRATION)
    ]
    executor.migrate([("core", MIGRATION)])
    assert ("core", MIGRATION) in executor.recorder.applied_migrations()
    app = get_application_model().objects.get(name=CLIENT_NAME)
    assert app.client_type == "public" and app.skip_authorization and app.algorithm == "RS256"
    assert app.jhe_client.invitation_url == f"{SITE}/clients/uscdi-patient-access/?code=CODE"
    assert app.redirect_uris == SITE + settings.OAUTH2_CALLBACK_PATH
    ds = DataSource.objects.get(name=CLIENT_NAME)
    assert ds.type == "patient_app"
    assert ClientDataSource.objects.filter(client=app, data_source=ds).exists()
    assert DataSourceSupportedScope.objects.filter(data_source=ds, scope_code__coding_code="*").exists()


def test_without_a_site_url_row_the_migration_builds_its_urls_from_the_environments(db):
    migration = importlib.import_module(f"core.migrations.{MIGRATION}")
    get_application_model().objects.filter(name=CLIENT_NAME).delete()
    JheSetting.objects.filter(key="site.url").delete()
    migration.create_client(django_apps, None)
    app = get_application_model().objects.get(name=CLIENT_NAME)
    assert app.jhe_client.invitation_url == f"{settings.SITE_URL}/clients/uscdi-patient-access/?code=CODE"
    assert app.redirect_uris == settings.SITE_URL + settings.OAUTH2_CALLBACK_PATH


def test_the_migration_gives_a_client_row_with_a_blank_invitation_url_one(db):
    migration = importlib.import_module(f"core.migrations.{MIGRATION}")
    app = get_application_model().objects.get(name=CLIENT_NAME)
    JheClient.objects.filter(application=app).update(invitation_url="")
    migration.create_client(django_apps, None)
    assert JheClient.objects.get(application=app).invitation_url.endswith("/clients/uscdi-patient-access/?code=CODE")


def test_the_migrations_create_step_is_idempotent_and_keeps_an_operators_rows(db):
    migration = importlib.import_module(f"core.migrations.{MIGRATION}")
    app = get_application_model().objects.get(name=CLIENT_NAME)
    JheClient.objects.filter(application=app).update(invitation_url="https://my.example.org/u?code=CODE")
    migration.create_client(django_apps, None)
    assert get_application_model().objects.filter(name=CLIENT_NAME).count() == 1
    assert DataSource.objects.filter(name=CLIENT_NAME).count() == 1
    assert JheClient.objects.get(application=app).invitation_url == "https://my.example.org/u?code=CODE"


# --- the page and the invitation -------------------------------------------------------------


def test_the_page_serves_the_shell_and_redeems_nothing_itself(world, module_on):
    """The shell redeems ?code= at JHE's invitation endpoint, as for the EHR Patient Portal."""
    invitation = PatientInvitation.issue(world["patient"], world["app"])
    r = Client().get(CONNECT, {"code": f"testserver_{invitation.token}"})
    assert r.status_code == 200
    assert PatientInvitation.objects.get(id=invitation.id).status == PatientInvitation.Status.ISSUED
    config = r.context["config"]
    assert config["available"] is True and config["allowHttpSignIn"] is False
    assert config["dataSourceIds"] == [world["ds"].id]
    assert not r.cookies  # no Django session, no CSRF cookie


def test_the_page_says_when_the_pull_is_off(world):
    assert Client().get(CONNECT).context["config"]["available"] is False


@pytest.fixture
def oidc_signing_key(settings):
    """A real key for /o/token/ to sign this RS256 app's id_token with: CI's OIDC_RSA_PRIVATE_KEY
    is a placeholder that does not parse."""
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    settings.OAUTH2_PROVIDER = {**settings.OAUTH2_PROVIDER, "OIDC_RSA_PRIVATE_KEY": pem.decode()}


def test_this_clients_invitation_redeems_for_a_token_that_launches_and_signs_out(
    world, module_on, ehr, oidc_signing_key
):
    """The whole token path, as the shell walks it: the invitation for a grant at the generic
    endpoint, the grant for tokens at /o/token/, a launch with the access token, then sign-out,
    which revokes the access token and the refresh token issued with it."""
    invitation = PatientInvitation.issue(world["patient"], world["app"])
    r = Client().post(f"/api/v1/invitation/{invitation.token}")
    assert r.status_code == 200, r.content
    grant = r.json()["grant"]
    assert grant["client_id"] == world["app"].client_id
    world["app"].redirect_uris = grant["redirect_uri"]
    world["app"].save()
    verifier = base64.urlsafe_b64encode(invitation.token.encode()).rstrip(b"=").decode()
    tokens = Client().post(
        "/o/token/",
        {
            "grant_type": "authorization_code",
            "code": grant["code"],
            "redirect_uri": grant["redirect_uri"],
            "client_id": grant["client_id"],
            "code_verifier": verifier,
        },
    )
    assert tokens.status_code == 200, tokens.content
    access, refresh = tokens.json()["access_token"], tokens.json()["refresh_token"]
    browser = Client(enforce_csrf_checks=True, HTTP_AUTHORIZATION=f"Bearer {access}")
    authorize_url(launch(browser, world))
    assert browser.post(SIGN_OUT).status_code == 204
    assert browser.get("/api/v1/users/profile").status_code == 401
    assert RefreshToken.objects.get(token_checksum=hashlib.sha256(refresh.encode()).hexdigest()).revoked is not None


# --- launch ----------------------------------------------------------------------------------


def test_launch_answers_with_the_authorize_url_and_records_the_attempt(world, module_on, ehr):
    set_setting("site.url", "string", SITE)  # the registered origin, not the request's Host (testserver)
    r = launch(patient_browser(world), world)
    q = parse_qs(urlparse(authorize_url(r)).query)
    assert q["client_id"] == ["client-1"]
    assert q["redirect_uri"] == [f"{SITE}/clients/uscdi-patient-access/callback"]
    assert PatientAccessAuthAttempt.objects.get().body["redirect_uri"] == q["redirect_uri"][0]
    (cookie,) = r.cookies.values()
    assert cookie["path"] == "/clients/uscdi-patient-access/callback"
    assert "no-store" in r["Cache-Control"]
    attempt = PatientAccessAuthAttempt.objects.get()
    assert attempt.patient_id == world["patient"].id
    assert attempt.body["scopes_declined"] == ["patient/Patient.read"]


def test_launch_sets_one_callback_cookie_for_the_attempt(world, module_on, ehr):
    r = launch(patient_browser(world), world)
    state = state_of(authorize_url(r))
    assert list(r.cookies) == [cookie_name(state)]
    cookie = r.cookies[cookie_name(state)]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"
    assert cookie["path"] == CALLBACK  # the redirect URI's path: sent to the callback alone
    assert cookie["max-age"] == CALLBACK_COOKIE_SECONDS > 600  # outlives the ten-minute attempt
    assert cookie["secure"]  # DEBUG is off
    row = PatientAccessAuthAttempt.objects.get()
    stored = json.dumps(model_to_dict(row), default=str)
    assert cookie.value not in stored  # the attempt keeps the hash, never the value
    assert row.body["callback_cookie_sha256"] == hashlib.sha256(cookie.value.encode()).hexdigest()


@pytest.mark.parametrize(
    ("debug", "https", "secure"),
    [(True, False, False), (True, True, True), (False, False, True), (False, True, True)],
    ids=["development over http", "development over https", "DEBUG off over http", "DEBUG off over https"],
)
def test_the_callback_cookie_is_secure_unless_development_over_http(world, module_on, ehr, debug, https, secure):
    with override_settings(DEBUG=debug):
        r = patient_browser(world).post(LAUNCH, launch_body(world), content_type="application/json", secure=https)
    (cookie,) = r.cookies.values()
    assert bool(cookie["secure"]) is secure


def test_under_a_script_prefix_the_cookie_and_the_redirect_uri_agree(world, module_on, ehr):
    """JHE mounted below the root: `site.url` ends with the mount path, as for every URL JHE builds
    from it, and the redirect URI carries that path once, as the cookie's path does."""
    set_setting("site.url", "string", f"{SITE}/jhe")
    with override_script_prefix("/jhe/"):
        r = launch(patient_browser(world), world)
    redirect_uri = parse_qs(urlparse(authorize_url(r)).query)["redirect_uri"][0]
    (cookie,) = r.cookies.values()
    assert redirect_uri == f"{SITE}/jhe{CALLBACK}"
    assert cookie["path"] == "/jhe" + CALLBACK


def test_under_a_script_prefix_the_invitation_and_the_redirect_uri_share_the_sites_url(world, module_on, ehr):
    """The migration's invitation link and the launch's redirect URI are both the site's URL and a
    path from JHE's root, so they agree on where the client's pages are."""
    migration = importlib.import_module(f"core.migrations.{MIGRATION}")
    set_setting("site.url", "string", f"{SITE}/jhe")
    JheClient.objects.filter(application=world["app"]).update(invitation_url="")
    migration.create_client(django_apps, None)
    invitation = JheClient.objects.get(application=world["app"]).invitation_url
    with override_script_prefix("/jhe/"):
        r = launch(patient_browser(world), world)
    redirect_uri = parse_qs(urlparse(authorize_url(r)).query)["redirect_uri"][0]
    assert invitation == f"{SITE}/jhe/clients/uscdi-patient-access/?code=CODE"
    assert redirect_uri.startswith(invitation.split("?")[0])


def test_launch_requests_every_type_when_the_vendors_own_screen_asks(world, module_on, ehr):
    """Epic lists every registered category on its screen whatever we request, so the checklist
    is skipped for it and a subset sent anyway is ignored: nothing is declined on our side."""
    epic = EhrVendor.objects.create(
        name="Epic Sandbox",
        ehr_client_id="epic-1",
        supported_scopes="patient/Patient.read patient/Observation.read",
        **EhrVendor.EPIC_DEFAULTS.model_dump(),
    )
    EhrBrand.objects.filter(id=world["location"].brand_id).update(vendor=epic)
    authorize_url(launch(patient_browser(world), world, scopes=("patient/Observation.read",)))
    attempt = PatientAccessAuthAttempt.objects.get()
    assert set(attempt.body["scopes"]) >= {"patient/Patient.read", "patient/Observation.read", "profile"}
    assert attempt.body["scopes_declined"] == []


def test_launch_takes_a_token_and_nothing_else(world, module_on, ehr, user):
    assert launch(Client(), world).status_code == 401
    logged_in = Client()
    logged_in.force_login(world["patient"].jhe_user)
    assert launch(logged_in, world).status_code == 401  # a Django login is not a token
    practitioner = Client(**bearer(user, world["app"]))
    r = launch(practitioner, world)
    assert r.status_code == 403 and r.json() == {"reason": "not_a_patient"}
    assert not PatientAccessAuthAttempt.objects.exists()


@pytest.fixture
def other_clients_browser(world):
    """A browser holding a JHE token for the same patient, issued to another client: a
    third-party patient app, say."""
    other = get_application_model().objects.create(
        name="Another patient app", client_type="public", authorization_grant_type="authorization-code"
    )
    return Client(enforce_csrf_checks=True, **bearer(world["patient"].jhe_user, other))


def test_a_token_issued_to_another_client_cannot_launch_read_a_pull_or_sign_out(
    world, module_on, ehr, other_clients_browser
):
    """The routes are this client's own: the patient's token from another app is refused before
    anything is looked at, and nothing is recorded or revoked."""
    browser, state = launched(world)
    token_response(ehr)
    browser.get(CALLBACK, {"state": state, "code": "c"})
    job_id = PatientAccessJob.objects.get().id
    attempts = PatientAccessAuthAttempt.objects.count()
    refused = {"reason": "wrong_client"}
    r = launch(other_clients_browser, world)
    assert r.status_code == 403 and r.json() == refused
    assert PatientAccessAuthAttempt.objects.count() == attempts and PatientAccessJob.objects.count() == 1
    for path in (BRANDS, "/api/v1/uscdi-patient-access/jobs", f"/api/v1/uscdi-patient-access/jobs/{job_id}"):
        r = other_clients_browser.get(path)
        assert r.status_code == 403 and r.json() == refused
    r = other_clients_browser.post(SIGN_OUT)
    assert r.status_code == 403 and r.json() == refused
    assert other_clients_browser.get("/api/v1/users/profile").status_code == 200  # its token was not revoked
    assert browser.get(f"/api/v1/uscdi-patient-access/jobs/{job_id}").status_code == 200  # the page's own still reads


def test_the_picker_search_answers_only_what_the_page_uses(world, module_on):
    """The vendor's client id, FHIR base URL and extra scopes are the server's business here:
    the page neither needs them nor gets them."""
    other = EhrBrand.objects.create(
        name="Other Health",
        vendor=EhrVendor.objects.get(name="SMART Sandbox"),
        fhir_base_url="https://other.example.org",
    )
    EhrBrandLocation.objects.create(brand=other, name="Other Clinic", address_text="2 Side St")
    r = patient_browser(world).get(BRANDS, {"q": "example"})
    assert r.status_code == 200 and "no-store" in r["Cache-Control"]
    assert r.json() == {
        "results": [
            {
                "id": world["location"].id,
                "facilityName": "Example Clinic",
                "addressText": "1 Main St",
                "brandName": "Example Health",
                "supportedScopes": "patient/Patient.read patient/Observation.read",
                "skipTypeChecklist": False,
            }
        ]
    }
    assert Client().get(BRANDS).status_code == 401


def test_the_picker_search_lists_a_facility_whose_vendor_row_has_no_scopes_yet(world, module_on):
    """A vendor row that is not set up has null scopes (the dev seed's "Epic Production" is one).
    The picker opens on an empty search, which lists every vendor's facilities."""
    bare = EhrVendor.objects.create(name="Not Set Up", supported_scopes=None)
    brand = EhrBrand.objects.create(name="Bare Health", vendor=bare, fhir_base_url="https://bare.example.org")
    EhrBrandLocation.objects.create(brand=brand, name="Bare Clinic")
    r = patient_browser(world).get(BRANDS, {"q": ""})
    assert r.status_code == 200
    rows = {row["brandName"]: row for row in r.json()["results"]}
    assert set(rows) == {"Bare Health", "Example Health"}
    assert rows["Bare Health"]["supportedScopes"] == "" and rows["Bare Health"]["addressText"] == ""


def test_the_picker_search_is_empty_while_the_pull_is_off(world):
    assert patient_browser(world).get(BRANDS, {"q": "example"}).json() == {"results": []}


def test_launch_is_a_post(world, module_on, ehr):
    assert patient_browser(world).get(LAUNCH).status_code == 405


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda world: StudyPatientScopeConsent.objects.update(consented=False), "consent_required"),
        (
            lambda world: {"data_source_id": DataSource.objects.create(name="Other", type="patient_app").id},
            "source_unavailable",
        ),
        (lambda world: {"data_source_id": "not-a-number"}, "invalid_request"),
        (lambda world: {"location_id": "999999"}, "unknown_selection"),
        (lambda world: {"scopes": []}, "no_types"),
        (lambda world: EhrVendor.objects.update(ehr_client_id=""), "not_configured"),
        (lambda world: EhrVendor.objects.update(supported_scopes=None), "not_configured"),
        (
            lambda world: EhrVendor.objects.update(supported_scopes=None, **EhrVendor.EPIC_DEFAULTS.model_dump()),
            "not_configured",
        ),
    ],
    ids=[
        "no consent",
        "another client's data source",
        "malformed",
        "unknown facility",
        "nothing ticked",
        "no client id",
        "no supported scopes",
        "no supported scopes, the vendor's own screen asks",
    ],
)
def test_a_refused_launch_answers_with_a_reason_and_records_nothing(world, module_on, ehr, change, reason):
    fields = change(world)
    r = launch(patient_browser(world), world, **(fields if isinstance(fields, dict) else {}))
    assert r.status_code == 400 and r.json() == {"reason": reason}
    assert "no-store" in r["Cache-Control"]
    assert not PatientAccessAuthAttempt.objects.exists() and not r.cookies


def test_a_refused_discovery_is_the_hospitals_fault_and_logs_the_endpoint(world, module_on, ehr, caplog):
    ehr.replace(responses.GET, f"{ISS}/.well-known/smart-configuration", status=503, body="MRN 1 down")
    with caplog.at_level(logging.WARNING):
        r = launch(patient_browser(world), world)
    assert r.status_code == 400 and r.json() == {"reason": "sign_in_unavailable"}
    assert f"endpoint {world['location'].brand_id} (SMART Sandbox) discovery failed, HTTP 503" in caplog.text
    assert "MRN" not in caplog.text


def test_a_fault_in_jhe_is_said_to_be_jhes_not_the_hospitals(world, module_on, ehr, monkeypatch, caplog):
    from core.views import uscdi_patient_access as views

    mrn = str(4471982)  # a value, as in production: the traceback quotes source lines, not data

    def boom(*args, **kwargs):
        raise RuntimeError(f"a bug, with MRN {mrn} in it")

    monkeypatch.setattr(views, "start_upstream_auth", boom)
    with caplog.at_level(logging.ERROR):
        r = launch(patient_browser(world), world)
    assert r.status_code == 500 and r.json() == {"reason": "service_fault"}
    assert "RuntimeError" in caplog.text and "4471982" not in caplog.text  # the message is sanitised


def test_the_pull_off_refuses_the_launch(world, ehr):
    r = launch(patient_browser(world), world)
    assert r.status_code == 503 and r.json() == {"reason": "not_available"}


def test_no_storage_backend_refuses_the_launch_as_a_configuration(world, module_on, ehr):
    set_setting("patient_access.jhe.enabled", "bool", False)
    r = launch(patient_browser(world), world)
    assert r.status_code == 503 and r.json() == {"reason": "no_backend"}
    assert not PatientAccessAuthAttempt.objects.exists()


def test_s3_on_without_a_bucket_refuses_the_launch_before_the_hospital_is_contacted(world, module_on, ehr, caplog):
    """Such a pull would sign in and download the whole record, then fail its delivery."""
    set_setting("patient_access.s3.enabled", "bool", True)
    before = len(ehr.calls)
    with caplog.at_level(logging.WARNING):
        r = launch(patient_browser(world), world)
    assert r.status_code == 503 and r.json() == {"reason": "no_backend"}
    assert not PatientAccessAuthAttempt.objects.exists() and len(ehr.calls) == before
    assert "patient_access.s3.bucket is not set" in caplog.text


def test_s3_on_with_a_rule_across_its_keys_broken_refuses_the_launch(world, module_on, ehr, caplog):
    set_setting("patient_access.s3.enabled", "bool", True)
    set_setting("patient_access.s3.bucket", "string", BUCKET)
    set_setting("patient_access.s3.access_key_id", "string", "AKIAEXAMPLE")  # without its secret
    with caplog.at_level(logging.WARNING):
        r = launch(patient_browser(world), world)
    assert r.status_code == 503 and r.json() == {"reason": "no_backend"}
    assert not PatientAccessAuthAttempt.objects.exists()
    assert "patient_access.s3 settings cannot be used together" in caplog.text and "AKIAEXAMPLE" not in caplog.text


def test_s3_settings_that_cannot_be_read_do_not_matter_while_s3_is_off(world, module_on, ehr):
    set_setting("patient_access.s3.access_key_id", "string", "AKIAEXAMPLE")  # without its secret, and no bucket
    assert launch(patient_browser(world), world).status_code == 200


def test_every_engine_error_has_a_reason():
    assert all(Reason(kind.value) for kind in FlowErrorKind)


# --- callback --------------------------------------------------------------------------------


def test_the_callback_creates_the_pull_and_its_records_and_clears_the_cookie(world, module_on, ehr):
    browser, state = launched(world)
    token_response(ehr)
    r = browser.get(CALLBACK, {"state": state, "code": "c1"})
    assert r.status_code == 302 and "route=status" in r["Location"]
    assert "no-store" in r["Cache-Control"]
    job = PatientAccessJob.objects.get()
    source = FhirSource.objects.get()
    assert source.ehr_brand_location == world["location"] and source.label == "SMART Sandbox - Example Health"
    assert (job.patient_id, job.fhir_source_id, job.data_source_id) == (world["patient"].id, source.id, world["ds"].id)
    assert job.body["participant"]["fhir_source_id"] == source.id
    assert job.body["participant"]["study_ids"] == [world["study"].id]
    assert [d["backend"] for d in job.body["deliveries"]] == ["jhe"]  # the default: JHE's own store
    assert PatientIdentifier.objects.filter(system=ISS, value="ehr-p1", patient=world["patient"]).exists()
    assert "ehr-token" not in job.credentials_enc
    cleared = r.cookies[cookie_name(state)]
    assert cleared.value == "" and cleared["max-age"] == 0 and cleared["path"] == CALLBACK


def test_s3_made_unusable_between_the_launch_and_the_callback_creates_no_pull(world, module_on, ehr, caplog):
    """The settings are read again when the patient comes back: no pull is created to download
    the record and then fail its delivery."""
    browser, state = launched(world)
    set_setting("patient_access.s3.enabled", "bool", True)  # and no bucket
    token_response(ehr)
    with caplog.at_level(logging.WARNING):
        assert refused(browser.get(CALLBACK, {"state": state, "code": "c1"})) == "no_backend"
    assert not PatientAccessJob.objects.exists() and not FhirSource.objects.exists()
    assert "patient_access.s3.bucket is not set" in caplog.text
    assert ehr.assert_call_count(TOKEN, 0)  # the code was not spent on a pull that cannot be delivered


def test_the_pull_records_the_backends_on_at_the_callback(world, module_on, ehr):
    set_setting("patient_access.s3.enabled", "bool", True)
    set_setting("patient_access.s3.bucket", "string", BUCKET)
    browser, state = launched(world)
    token_response(ehr)
    browser.get(CALLBACK, {"state": state, "code": "c1"})
    assert [d["backend"] for d in PatientAccessJob.objects.get().body["deliveries"]] == ["jhe", "s3"]


def test_a_second_pull_reuses_the_fhir_source(world, module_on, ehr):
    token_response(ehr)
    for _ in range(2):
        browser, state = launched(world)
        browser.get(CALLBACK, {"state": state, "code": "c"})
    assert FhirSource.objects.count() == 1 and PatientAccessJob.objects.count() == 2


def test_a_browser_without_the_callback_cookie_is_refused_and_the_code_never_spent(world, module_on, ehr):
    """Someone lured into finishing another participant's sign-in: their browser never launched,
    so it holds no cookie for the attempt. Nothing reaches the EHR's token endpoint, and nothing
    is recorded: no job, no FhirSource, no EHR identifier tied to the wrong patient."""
    _, state = launched(world)
    token_response(ehr)
    r = Client().get(CALLBACK, {"state": state, "code": "victims-code"})
    assert refused(r) == "browser_mismatch"
    assert not token_endpoint_called(ehr)
    assert not PatientAccessJob.objects.exists() and not FhirSource.objects.exists()
    assert not PatientIdentifier.objects.exists()
    assert PatientAccessAuthAttempt.objects.get().used_at is not None  # spent: the real patient starts again
    assert r.cookies[cookie_name(state)]["max-age"] == 0


def test_another_attempts_cookie_and_a_wrong_value_are_refused(world, module_on, ehr, organization):
    """Patients A and B both launch. B's browser holds a cookie, but for B's attempt; and a cookie
    with A's name carrying B's value is not A's either."""
    token_response(ehr)
    _, state_a = launched(world)
    other = JheUser.objects.create_user(email="other@example.org", password="x", user_type="patient")
    other.patient.organizations.add(organization)
    add_patient_to_study(other.patient, world["study"])
    browser_b, state_b = launched(dict(world, patient=other.patient))
    assert refused(browser_b.get(CALLBACK, {"state": state_a, "code": "c"})) == "browser_mismatch"
    _, state_a2 = launched(world)
    browser_b.cookies[cookie_name(state_a2)] = browser_b.cookies[cookie_name(state_b)].value
    assert refused(browser_b.get(CALLBACK, {"state": state_a2, "code": "c"})) == "browser_mismatch"
    assert not token_endpoint_called(ehr) and not PatientAccessJob.objects.exists()


def test_two_launches_in_one_browser_both_complete(world, module_on, ehr):
    """Each attempt has its own cookie, so a second launch (another tab, Back and connect again)
    leaves the first's in place."""
    token_response(ehr)
    browser, first = launched(world)
    _, second = launched(world, browser)
    for state in (second, first):
        assert "route=status" in browser.get(CALLBACK, {"state": state, "code": "c"})["Location"]
    assert PatientAccessJob.objects.count() == 2


def test_a_replayed_callback_is_refused_even_with_the_cookie(world, module_on, ehr):
    browser, state = launched(world)
    token_response(ehr)
    value = browser.cookies[cookie_name(state)].value
    browser.get(CALLBACK, {"state": state, "code": "c"})
    browser.cookies[cookie_name(state)] = value  # re-sent by hand
    r = browser.get(CALLBACK, {"state": state, "code": "c"})
    assert refused(r) == "attempt_invalid" and r.cookies[cookie_name(state)]["max-age"] == 0
    assert PatientAccessJob.objects.count() == 1


def test_an_expired_attempt_is_reported_as_expired_not_as_another_browser(world, module_on, ehr):
    browser, state = launched(world)
    PatientAccessAuthAttempt.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    r = browser.get(CALLBACK, {"state": state, "code": "c"})
    assert refused(r) == "attempt_invalid" and r.cookies[cookie_name(state)]["max-age"] == 0


@pytest.mark.parametrize(
    ("params", "reason"),
    [({"error": "access_denied", "error_description": "Call 555-0100 now"}, "declined"), ({}, "no_code")],
    ids=["declined", "no code"],
)
def test_a_declined_or_codeless_callback_creates_nothing_and_echoes_nothing(world, module_on, ehr, params, reason):
    browser, state = launched(world)
    r = browser.get(CALLBACK, {"state": state, **params})
    assert refused(r) == reason and "555" not in r["Location"]
    assert PatientAccessJob.objects.count() == 0 and FhirSource.objects.count() == 0
    assert r.cookies[cookie_name(state)]["max-age"] == 0


def test_the_callback_ignores_any_django_login(world, module_on, ehr, user, organization):
    """The patient is the attempt's. A practitioner's login without the cookie is refused; the
    cookie with someone else's login completes, for the patient who launched."""
    token_response(ehr)
    _, state = launched(world)
    practitioner = Client()
    practitioner.force_login(user)
    assert refused(practitioner.get(CALLBACK, {"state": state, "code": "c"})) == "browser_mismatch"
    browser, state = launched(world)
    other = JheUser.objects.create_user(email="other@example.org", password="x", user_type="patient")
    browser.force_login(other)
    assert "route=status" in browser.get(CALLBACK, {"state": state, "code": "c"})["Location"]
    assert PatientAccessJob.objects.get().patient_id == world["patient"].id


def test_an_ehr_patient_linked_to_someone_else_stops_the_pull(world, module_on, ehr):
    other = JheUser.objects.create_user(email="other@example.org", password="x", user_type="patient")
    PatientIdentifier.objects.create(patient=other.patient, system=ISS, value="ehr-p1")
    browser, state = launched(world)
    token_response(ehr)
    assert refused(browser.get(CALLBACK, {"state": state, "code": "c"})) == "identifier_conflict"
    assert PatientAccessJob.objects.count() == 0 and FhirSource.objects.count() == 0


def test_consent_withdrawn_before_the_callback_creates_nothing(world, module_on, ehr):
    browser, state = launched(world)
    StudyPatientScopeConsent.objects.update(consented=False)
    token_response(ehr)
    assert refused(browser.get(CALLBACK, {"state": state, "code": "c"})) == "consent_withdrawn"
    assert PatientAccessJob.objects.count() == 0
    assert ehr.assert_call_count(TOKEN, 0)  # no token is asked for once the patient stopped sharing


def test_a_data_source_removed_before_the_callback_creates_nothing(world, module_on, ehr):
    browser, state = launched(world)
    world["ds"].delete()
    token_response(ehr)
    assert refused(browser.get(CALLBACK, {"state": state, "code": "c"})) == "source_unavailable"
    assert PatientAccessJob.objects.count() == 0 and FhirSource.objects.count() == 0
    assert ehr.assert_call_count(TOKEN, 0)


def test_a_vendor_unregistered_before_the_callback_creates_nothing(world, module_on, ehr):
    browser, state = launched(world)
    EhrVendor.objects.update(ehr_client_id="")
    token_response(ehr)
    assert refused(browser.get(CALLBACK, {"state": state, "code": "c"})) == "not_configured"
    assert PatientAccessJob.objects.count() == 0 and ehr.assert_call_count(TOKEN, 0)


def test_a_facility_removed_before_the_callback_still_gets_its_pull(world, module_on, ehr):
    """The attempt carries the selection; the facility row is only the FhirSource's link to it."""
    browser, state = launched(world)
    world["location"].delete()
    token_response(ehr)
    assert browser.get(CALLBACK, {"state": state, "code": "c"}).status_code == 302
    assert PatientAccessJob.objects.count() == 1
    source = FhirSource.objects.get()
    assert source.ehr_brand_location is None and source.label == "SMART Sandbox - Example Health"


def test_a_facility_removed_before_the_callback_files_the_pull_with_the_patients_source_for_the_brand(
    world, module_on, ehr
):
    """The brand is found by the hospital's FHIR address, so the pull joins the source the patient
    already has for that hospital, through another of its facilities, rather than a new one."""
    picked = world["location"]
    kept = EhrBrandLocation.objects.create(brand=picked.brand, name="Example Hospital", address_text="2 Main St")
    world["location"] = kept
    browser, state = launched(world)
    token_response(ehr)
    assert browser.get(CALLBACK, {"state": state, "code": "c1"}).status_code == 302
    existing = FhirSource.objects.get()
    world["location"] = picked
    browser, state = launched(world)
    picked.delete()
    token_response(ehr)
    assert browser.get(CALLBACK, {"state": state, "code": "c2"}).status_code == 302
    assert list(FhirSource.objects.all()) == [existing]
    assert set(PatientAccessJob.objects.values_list("fhir_source_id", flat=True)) == {existing.id}


def test_every_api_answer_of_the_client_is_not_to_be_stored(world, module_on):
    browser = patient_browser(world)
    for r in (
        browser.get(CONNECT),
        browser.get(BRANDS),
        browser.get("/api/v1/uscdi-patient-access/jobs"),
        browser.get("/api/v1/uscdi-patient-access/jobs/nope"),
        Client().get(BRANDS),  # a refusal too
        browser.post(SIGN_OUT),
    ):
        assert "no-store" in r["Cache-Control"], r.request["PATH_INFO"]


def test_a_fault_in_jhe_at_the_callback_is_said_so(world, module_on, ehr, monkeypatch, caplog):
    from core.views import uscdi_patient_access as views

    browser, state = launched(world)
    token_response(ehr)

    def boom(*args, **kwargs):
        raise RuntimeError("a bug")

    monkeypatch.setattr(views, "register_fhir_source", boom)
    with caplog.at_level(logging.ERROR):
        assert refused(browser.get(CALLBACK, {"state": state, "code": "c"})) == "service_fault"
    assert "RuntimeError" in caplog.text and PatientAccessJob.objects.count() == 0


def test_the_pull_off_at_the_callback_is_not_available(world):
    assert refused(Client().get(CALLBACK, {"state": "s", "code": "c"})) == "not_available"


def test_the_flow_sets_no_django_cookie(world, module_on, ehr):
    """No session, no CSRF cookie: the only cookie this client ever sets is the callback's."""
    token_response(ehr)
    browser = patient_browser(world)
    page = browser.get(CONNECT)
    started = launch(browser, world)
    returned = browser.get(CALLBACK, {"state": state_of(authorize_url(started)), "code": "c"})
    names = [*page.cookies, *started.cookies, *returned.cookies]
    assert names and all(name.startswith(CALLBACK_COOKIE_PREFIX) for name in names)


# --- the job endpoints -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statuses", "extent"),
    [
        ((), "none"),
        ((DeliveryStatus.PENDING, DeliveryStatus.DELIVERING), "none"),
        ((DeliveryStatus.FAILED, DeliveryStatus.RETRYING), "none"),
        ((DeliveryStatus.DONE, DeliveryStatus.FAILED), "some"),
        ((DeliveryStatus.PENDING, DeliveryStatus.DONE), "some"),
        ((DeliveryStatus.DONE,), "all"),
        ((DeliveryStatus.DONE, DeliveryStatus.DONE), "all"),
    ],
)
def test_the_extent_of_a_pulls_delivery_counts_the_backends_that_hold_it(statuses, extent):
    backends = (BackendName.JHE, BackendName.S3)
    deliveries = [Delivery(backend=b, status=s) for b, s in zip(backends, statuses)]
    assert DeliveryExtent.of(deliveries).value == extent


def test_a_failed_pull_one_backend_holds_says_some_of_it_was_delivered(world, module_on, ehr):
    """What the page words a failure from: the job's kind, and that part of it was delivered."""
    s3_on()
    browser, state = launched(world)
    token_response(ehr)
    browser.get(CALLBACK, {"state": state, "code": "c"})
    row = PatientAccessJob.objects.get()
    job = module_on.jobs.get(row.id)
    jhe, s3 = job.deliveries
    jhe.status, s3.status = DeliveryStatus.DONE, DeliveryStatus.FAILED
    job.status, job.failure_kind = JobStatus.FAILED, FailureKind.CONTACT_STUDY
    row.body, row.status = job.model_dump(mode="json"), job.status.value
    row.save()
    view = browser.get(f"/api/v1/uscdi-patient-access/jobs/{row.id}").json()
    assert (view["status"], view["failureKind"], view["delivered"]) == ("failed", "contact_study", "some")


def test_the_job_endpoint_shows_only_the_patients_own_job(world, module_on, ehr):
    browser, state = launched(world)
    token_response(ehr)
    browser.get(CALLBACK, {"state": state, "code": "c"})
    job_id = PatientAccessJob.objects.get().id
    r = browser.get(f"/api/v1/uscdi-patient-access/jobs/{job_id}")
    assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["source"]["brand"] == "Example Health"
    assert r.json()["fhirSourceId"] == FhirSource.objects.get().id and "finishedAt" in r.json()
    assert r.json()["deliveries"] == [{"backend": "jhe", "status": "pending"}] and r.json()["delivered"] == "none"
    assert Client().get(f"/api/v1/uscdi-patient-access/jobs/{job_id}").status_code == 401
    other = JheUser.objects.create_user(email="other@example.org", password="x", user_type="patient")
    other_world = dict(world, patient=other.patient)
    assert patient_browser(other_world).get(f"/api/v1/uscdi-patient-access/jobs/{job_id}").status_code == 404


def test_the_job_endpoint_shows_a_pull_whose_credentials_no_longer_decrypt(world, module_on, ehr):
    """Its encryption key was removed. The status screen polls this endpoint: it reads the pull
    without its credentials, as the list does, until the sweep ends the pull."""
    browser, state = launched(world)
    token_response(ehr)
    browser.get(CALLBACK, {"state": state, "code": "c"})
    job_id = PatientAccessJob.objects.get().id
    PatientAccessJob.objects.filter(id=job_id).update(credentials_enc="not-a-token-any-key-opens")
    r = browser.get(f"/api/v1/uscdi-patient-access/jobs/{job_id}")
    assert r.status_code == 200 and r.json()["id"] == job_id
    assert browser.get("/api/v1/uscdi-patient-access/jobs").json()["results"][0]["id"] == job_id


def test_the_job_endpoint_answers_404_for_a_row_that_no_longer_reads_as_a_job(world, module_on):
    browser = patient_browser(world)
    row = PatientAccessJob.objects.create(
        patient=world["patient"], status="failed", body={"not": "a job"}, credentials_enc="", created_at=timezone.now()
    )
    assert browser.get(f"/api/v1/uscdi-patient-access/jobs/{row.id}").status_code == 404
    assert browser.get("/api/v1/uscdi-patient-access/jobs").status_code == 200


def test_a_malformed_source_filter_is_a_400_not_a_500(world):
    browser = patient_browser(world)
    assert browser.get("/api/v1/uscdi-patient-access/jobs", {"source": "²"}).status_code == 400
    assert browser.get("/api/v1/uscdi-patient-access/jobs", {"source": "abc"}).status_code == 400


def test_the_jobs_listing_is_the_patients_own_newest_first(world, module_on, ehr, organization):
    token_response(ehr)
    for _ in range(2):
        browser, state = launched(world)
        browser.get(CALLBACK, {"state": state, "code": "c"})
    listing = browser.get("/api/v1/uscdi-patient-access/jobs", {"source": world["ds"].id}).json()["results"]
    ids = list(PatientAccessJob.objects.order_by("-created_at").values_list("id", flat=True))
    assert [j["id"] for j in listing] == ids
    assert browser.get("/api/v1/uscdi-patient-access/jobs", {"source": 999999}).json()["results"] == []
    other = JheUser.objects.create_user(email="other@example.org", password="x", user_type="patient")
    assert (
        patient_browser(dict(world, patient=other.patient)).get("/api/v1/uscdi-patient-access/jobs").json()["results"]
        == []
    )
    assert Client().get("/api/v1/uscdi-patient-access/jobs").status_code == 401
    logged_in = Client()
    logged_in.force_login(other)  # a Django login is not a token: this API takes tokens only
    assert logged_in.get("/api/v1/uscdi-patient-access/jobs").status_code == 401


# --- sign-out --------------------------------------------------------------------------------


def test_sign_out_revokes_the_access_token_and_its_refresh_token(world):
    headers = bearer(world["patient"].jhe_user, world["app"])
    access = AccessToken.objects.get(token=headers["HTTP_AUTHORIZATION"].removeprefix("Bearer "))
    refresh = RefreshToken.objects.create(
        user=access.user, application=access.application, token="refresh-1", access_token=access
    )
    browser = Client(enforce_csrf_checks=True, **headers)
    assert browser.get("/api/v1/users/profile").status_code == 200
    assert browser.get(SIGN_OUT).status_code == 405
    assert browser.post(SIGN_OUT).status_code == 204
    assert browser.get("/api/v1/users/profile").status_code == 401
    refresh.refresh_from_db()
    assert refresh.revoked is not None and not AccessToken.objects.filter(id=access.id).exists()


def test_sign_out_without_a_refresh_token_revokes_the_access_token(world):
    browser = Client(**bearer(world["patient"].jhe_user, world["app"]))
    assert browser.post(SIGN_OUT).status_code == 204
    assert browser.get("/api/v1/users/profile").status_code == 401
    assert Client().post(SIGN_OUT).status_code == 401


# --- settings through the API -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value_type", "value", "message"),
    [
        ("patient_access.s3.layout", "string", "{job.id}/{attrs.patient_id}", "appended by the engine"),
        ("patient_access.s3.layout", "string", "{attrs.ssn}", "is unknown"),
        ("patient_access.s3.layout", "string", "{job.__init__}", "private"),
        ("patient_access.s3.bucket", "string", "Not A Bucket", "bucket name"),
        ("patient_access.s3.encryption", "string", "rot13", "one of"),
        ("patient_access.fhir.extension_base_url", "string", "http://x.org/sd", "https URL ending in /"),
        ("patient_access.documents.max_count", "int", -1, "0 or more"),
    ],
)
def test_settings_are_validated_when_saved_through_the_api(superuser, key, value_type, value, message):
    from rest_framework.test import APIClient

    api = APIClient()
    api.default_format = "json"
    api.force_authenticate(superuser)
    r = api.post("/api/v1/jhe_settings", {"key": key, "valueType": value_type, "value": value})
    assert r.status_code == 400, r.content
    assert message in json.dumps(r.json())


@pytest.mark.parametrize(("debug", "status"), [(False, 400), (True, 201)])
def test_an_http_endpoint_is_accepted_only_in_debug(superuser, debug, status):
    from rest_framework.test import APIClient

    api = APIClient()
    api.default_format = "json"
    api.force_authenticate(superuser)
    with override_settings(DEBUG=debug):
        r = api.post(
            "/api/v1/jhe_settings",
            {"key": "patient_access.s3.endpoint_url", "valueType": "string", "value": "http://s3:9000"},
        )
    assert r.status_code == status, r.content


# --- one pull, end to end --------------------------------------------------------------------


@pytest.fixture
def aws(monkeypatch):
    """Moto, started before the fake EHR: started after it, moto replaces the requests mock."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
        yield


def s3_on():
    set_setting("patient_access.s3.enabled", "bool", True)
    set_setting("patient_access.s3.bucket", "string", BUCKET)
    set_setting("patient_access.s3.access_key_id", "string", "k")
    set_setting("patient_access.s3.secret_access_key", "string", "s")
    set_setting("patient_access.s3.region", "string", "us-east-1")


def test_a_pull_lands_in_jhes_store_and_the_bucket_and_the_log_names_no_one(world, module_on, aws, ehr, caplog):
    s3_on()
    browser = patient_browser(world)
    state = state_of(authorize_url(launch(browser, world, scopes=("patient/Patient.read", "patient/Observation.read"))))
    token_response(ehr, scope="openid patient/Patient.read patient/Observation.read")
    ehr.add(
        responses.GET,
        f"{ISS}/Patient/ehr-p1",
        json={"resourceType": "Patient", "id": "ehr-p1", "name": [{"family": "Zwicky-Private"}]},
    )
    ehr.add(
        responses.GET,
        f"{ISS}/Observation",
        json={
            "resourceType": "Bundle",
            "entry": [
                {
                    "resource": {
                        "resourceType": "Observation",
                        "id": "o1",
                        "status": "final",
                        "code": {"text": "Weight"},
                        "subject": {"reference": "Patient/ehr-p1"},
                    }
                }
            ],
        },
    )
    browser.get(CALLBACK, {"state": state, "code": "c"})
    job_id = PatientAccessJob.objects.get().id
    with caplog.at_level(logging.DEBUG):
        assert module_on.runner.run(job_id)
    job = module_on.jobs.get(job_id)
    assert job.status is JobStatus.DONE, job.failure
    jhe, s3 = job.deliveries
    assert jhe.backend is BackendName.JHE and jhe.status is DeliveryStatus.DONE and jhe.receipt.created == 2
    source = FhirSource.objects.get()
    assert FhirAuxResource.objects.filter(fhir_source=source).count() == 2
    assert s3.status is DeliveryStatus.DONE and s3.receipt.key.startswith(f"{world['patient'].id}/{source.id}/")
    body = boto3.client("s3", region_name="us-east-1").get_object(Bucket=BUCKET, Key=s3.receipt.key)["Body"].read()
    composition = json.loads(body)["entry"][0]["resource"]
    assert composition["meta"]["source"].endswith(f"/fhir-source/{source.id}")
    view = browser.get(f"/api/v1/uscdi-patient-access/jobs/{job_id}").json()
    assert view["delivered"] == "all" and view["status"] == "done"
    assert PatientAccessJob.objects.get(id=job_id).failure_cause is None
    engine_log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("patient_access"))
    for marker in ("Zwicky-Private", "ehr-token", "ehr-p1"):
        assert marker not in engine_log and marker not in job.model_dump_json()


def test_a_pull_whose_consent_is_withdrawn_before_delivery_writes_nothing(world, module_on, aws, ehr):
    s3_on()
    browser, state = launched(world)
    token_response(ehr)
    ehr.add(responses.GET, f"{ISS}/Patient/ehr-p1", json={"resourceType": "Patient", "id": "ehr-p1"})
    ehr.add(responses.GET, f"{ISS}/Observation", json={"resourceType": "Bundle"})
    browser.get(CALLBACK, {"state": state, "code": "c"})
    StudyPatientScopeConsent.objects.update(consented=False)
    job_id = PatientAccessJob.objects.get().id
    assert module_on.runner.run(job_id)
    job = module_on.jobs.get(job_id)
    assert job.status is JobStatus.FAILED and job.failure_kind.value == "consent_withdrawn"
    assert PatientAccessJob.objects.get(id=job_id).failure_cause == "consent_withdrawn"
    assert boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0
    assert not FhirAuxResource.objects.exists()
    assert browser.get(f"/api/v1/uscdi-patient-access/jobs/{job_id}").json()["failureKind"] == "consent_withdrawn"


def test_the_check_command_probes_the_bucket(db, module_on, aws):
    from django.core.management.base import CommandError

    set_setting("patient_access.s3.enabled", "bool", True)
    with pytest.raises(CommandError, match="bucket"):
        call_command("patient_access_check", stdout=io.StringIO())
    s3_on()
    out = io.StringIO()
    call_command("patient_access_check", stdout=out)
    assert "writable" in out.getvalue() and "backends on: jhe, s3" in out.getvalue()
    assert boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0
    set_setting("patient_access.s3.bucket", "string", "missing-bucket")
    with pytest.raises(CommandError, match="missing-bucket"):
        call_command("patient_access_check", stdout=io.StringIO())


def test_the_seed_makes_the_client_invitable_for_the_demo_study(seeded):
    app = get_application_model().objects.get(name=CLIENT_NAME)
    ds = DataSource.objects.get(name=CLIENT_NAME)
    assert ClientDataSource.objects.filter(client=app, data_source=ds).exists()
    study_ids = set(StudyDataSource.objects.filter(data_source=ds).values_list("study_id", flat=True))
    assert study_ids and study_ids <= set(StudyClient.objects.filter(client=app).values_list("study_id", flat=True))
