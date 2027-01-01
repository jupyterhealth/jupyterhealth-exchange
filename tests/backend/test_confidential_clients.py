"""Confidential EHR clients in the pull: JHE signs its token requests with the EHRs admin page's
keys, asks for offline access, keeps the refresh token as a connection, and ends the connection
when the patient's consent goes."""

import json
from datetime import timedelta
from urllib.parse import parse_qs

import jwt
import pytest
import responses
from django.utils import timezone
from pydantic import SecretStr

from core.models import EhrClientKey, PatientAccessConnection, PatientAccessJob, StudyPatientScopeConsent
from core.patient_access import client_keys, directory
from core.patient_access.signing_keys import EhrClientSigningKeys
from core.patient_access.stores import OrmConnectionStore
from patient_access.core.credentials import PUBLIC, AuthMethodName, CredentialError
from patient_access.core.models import Connection, ConnectionStatus, Source

from . import test_uscdi_patient_access as upa
from .test_uscdi_patient_access import CALLBACK, TOKEN, authorize_url, launch, patient_browser, state_of

# The pull tests' fixtures, shared (assigned rather than imported, so a test's parameter of the same
# name is not a redefinition).
ehr = upa.ehr
world = upa.world
module_on = upa.module_on
client_rows = upa.client_rows
fresh_settings_cache = upa.fresh_settings_cache


def held_key(kid="k1", **owner):
    public_jwk, pem = client_keys.generate("RS384")
    public_jwk["kid"] = kid
    EhrClientKey.objects.create(
        kid=kid,
        alg="RS384",
        public_jwk=public_jwk,
        private_key_encrypted=client_keys.encrypt_private_key(pem),
        **owner,
    )
    return public_jwk


def confidential(world):
    vendor = world["location"].brand.vendor
    vendor.client_type = "confidential"
    vendor.save()
    return held_key(vendor=vendor)


def settings_for(world):
    brand = world["location"].brand
    return directory.source_settings(brand.vendor.name, str(brand.id))


# --- signing and the directory ---------------------------------------------------------------


def test_a_held_key_signs_an_assertion_its_public_half_verifies(world, module_on):
    public_jwk = confidential(world)
    keys = EhrClientSigningKeys()
    assert keys.kids() == {"k1"}
    token = keys.sign("k1", {"iss": "c", "sub": "c", "aud": TOKEN}, "RS384")
    assert jwt.get_unverified_header(token)["kid"] == "k1"
    verifier = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(public_jwk))
    assert jwt.decode(token, verifier, algorithms=["RS384"], audience=TOKEN)["iss"] == "c"
    with pytest.raises(CredentialError):
        keys.sign("nope", {}, "RS384")


def test_one_kid_on_two_different_keys_is_refused_not_guessed(world, module_on):
    confidential(world)
    held_key(brand=world["location"].brand)  # same kid "k1", another key
    with pytest.raises(CredentialError, match="different keys"):
        EhrClientSigningKeys().sign("k1", {"aud": TOKEN}, "RS384")


def test_a_public_vendor_signs_nothing_and_asks_for_no_refresh_token(world, module_on):
    settings = settings_for(world)
    assert settings.registration.methods == (PUBLIC,)
    assert "offline_access" not in settings.registration.base_scopes


def test_a_confidential_vendor_signs_with_its_newest_held_key_and_asks_for_offline_access(world, module_on):
    vendor = world["location"].brand.vendor
    confidential(world)
    held_key("k2", vendor=vendor)
    EhrClientKey.objects.create(vendor=vendor, kid="public-only", alg="RS384", public_jwk={"kty": "RSA"})
    registration = settings_for(world).registration
    assert [(m.method, m.kid) for m in registration.methods] == [
        (AuthMethodName.PRIVATE_KEY_JWT, "k2"),
        (AuthMethodName.PRIVATE_KEY_JWT, "k1"),
    ]
    assert "offline_access" in registration.base_scopes


def test_a_brand_override_uses_the_brands_own_keys_only(world, module_on):
    brand = world["location"].brand
    confidential(world)
    brand.client_type_override = "confidential"
    brand.save()
    assert settings_for(world).registration.methods == ()  # none of its own
    held_key("brand-k", brand=brand)
    methods = settings_for(world).registration.methods
    assert [m.kid for m in methods] == ["brand-k"]
    brand.client_type_override = "public"
    brand.save()
    assert settings_for(world).registration.methods == (PUBLIC,)


def test_a_confidential_client_without_a_held_key_cannot_launch(world, module_on, ehr):
    vendor = world["location"].brand.vendor
    vendor.client_type = "confidential"
    vendor.save()
    r = launch(patient_browser(world), world)
    assert r.status_code == 400


# --- the pull --------------------------------------------------------------------------------


def connected(world, ehr):
    public_jwk = confidential(world)
    browser = patient_browser(world)
    url = authorize_url(launch(browser, world))
    assert "offline_access" in parse_qs(url.split("?", 1)[1])["scope"][0].split()
    ehr.add(
        responses.POST,
        TOKEN,
        json={
            "access_token": "ehr-token",
            "token_type": "Bearer",
            "patient": "ehr-p1",
            "scope": "openid offline_access patient/Observation.read",
            "refresh_token": "ehr-refresh",
            "expires_in": 570,
        },
    )
    r = browser.get(CALLBACK, {"state": state_of(url), "code": "c1"})
    assert r.status_code == 302 and "route=status" in r["Location"]
    return public_jwk


def test_the_callback_authenticates_with_the_key_and_keeps_the_refresh_token(world, module_on, ehr):
    public_jwk = connected(world, ehr)
    body = parse_qs(ehr.calls[-1].request.body)
    assert "client_id" not in body
    verifier = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(public_jwk))
    claims = jwt.decode(body["client_assertion"][0], verifier, algorithms=["RS384"], audience=TOKEN)
    assert claims["iss"] == claims["sub"] == "client-1"
    row = PatientAccessConnection.objects.get()
    assert "ehr-refresh" not in row.refresh_token_enc and row.status == ConnectionStatus.ACTIVE.value
    assert PatientAccessJob.objects.get().body["connection_id"] == row.id
    assert row.patient_id == world["patient"].id


def test_withdrawing_consent_ends_the_connection_at_once(world, module_on, ehr, django_capture_on_commit_callbacks):
    connected(world, ehr)
    with django_capture_on_commit_callbacks(execute=True):
        StudyPatientScopeConsent.objects.filter(study_patient__patient=world["patient"]).delete()
    row = PatientAccessConnection.objects.get()
    assert row.status == ConnectionStatus.ENDING.value and row.revoke  # the sweep revokes it


def test_a_consent_change_that_leaves_a_study_consented_keeps_the_connection(
    world, module_on, ehr, django_capture_on_commit_callbacks
):
    connected(world, ehr)
    consent = StudyPatientScopeConsent.objects.filter(study_patient__patient=world["patient"]).first()
    with django_capture_on_commit_callbacks(execute=True):
        consent.save()
    assert PatientAccessConnection.objects.get().status == ConnectionStatus.ACTIVE.value


def test_deleting_the_patient_ends_the_connection(world, module_on, ehr, django_capture_on_commit_callbacks):
    connected(world, ehr)
    with django_capture_on_commit_callbacks(execute=True):
        world["patient"].delete()
    assert PatientAccessConnection.objects.get().status == ConnectionStatus.ENDING.value
    # The row stays, without the patient: the sweep still revokes its token.
    assert PatientAccessConnection.objects.get().refresh_token_enc


# --- the ORM store -----------------------------------------------------------------------------


def a_connection(world, module_on, refresh="rt-1"):
    from patient_access.tests.helpers import attempt, participant, token

    brand = world["location"].brand
    a = attempt(auth_method=AuthMethodName.PRIVATE_KEY_JWT, key_id="k1")
    a = a.model_copy(
        update={
            "selection": a.selection.model_copy(
                update={"brand": a.selection.brand.model_copy(update={"id": str(brand.id)})}
            )
        }
    )
    return Connection(
        id="",
        participant=participant(patient_id=world["patient"].id),
        source=Source.of(a, token()),
        refresh_token=SecretStr(refresh),
        created_at=timezone.now(),
    )


def test_the_store_keeps_the_token_encrypted_and_a_new_sign_in_replaces_the_old(world, module_on):
    store = OrmConnectionStore(module_on.crypto)
    first = store.create(a_connection(world, module_on))
    row = PatientAccessConnection.objects.get(id=first.id)
    assert "rt-1" not in row.refresh_token_enc and first.refresh_token.get_secret_value() == "rt-1"
    second = store.create(a_connection(world, module_on, "rt-2"))
    old = store.get(first.id)
    assert old.status is ConnectionStatus.ENDED and old.refresh_token is None and not old.revoke
    assert old.source.ehr_patient_id is None  # the hospital's id for the patient goes with the token
    assert [c.id for c in store.active_for(world["patient"].id)] == [second.id]


def test_the_store_schedules_claims_and_resets_retries_as_the_memory_store_does(world, module_on):
    store = OrmConnectionStore(module_on.crypto)
    conn = store.create(a_connection(world, module_on))
    now = timezone.now()
    assert store.claim_due(now) is None
    assert store.schedule_retry(conn.id, "job-1", now - timedelta(seconds=1), max_retries=1) == 1
    assert store.schedule_retry(conn.id, "job-2", now, max_retries=1) is None  # out of retries
    claimed = store.claim_due(now)
    assert claimed.id == conn.id and claimed.last_job_id == "job-1" and store.claim_due(now) is None
    store.succeeded(conn.id, "job-3")
    assert store.get(conn.id).retries == 0


def test_the_store_renews_ends_and_revokes(world, module_on):
    store = OrmConnectionStore(module_on.crypto)
    conn = store.create(a_connection(world, module_on))
    now = timezone.now()
    store.renewed(conn.id, SecretStr("rt-2"), now)
    store.renewed(conn.id, None, now)  # not rotated: kept
    assert store.get(conn.id).refresh_token.get_secret_value() == "rt-2"
    store.end(conn.id, "consent withdrawn", revoke=True, now=now)
    assert [c.id for c in store.ending()] == [conn.id] and store.active_for(world["patient"].id) == []
    store.renewed(conn.id, SecretStr("rt-3"), now)  # a late renewal cannot bring it back
    assert store.get(conn.id).refresh_token.get_secret_value() == "rt-2"
    store.revoked(conn.id, now)
    ended = store.get(conn.id)
    assert ended.status is ConnectionStatus.ENDED and ended.refresh_token is None and store.ending() == []
