"""Confidential EHR client configuration: the client type on vendors and brands, the key actions on
/api/v1/ehr_vendors/<id>/client_keys and /api/v1/ehr_brands/<id>/client_keys, and the public JWK
Sets at /.well-known/jwks/. Superuser-only like the rest of the EHRs admin API."""

import jwt
import pytest
from cryptography.fernet import Fernet
from rest_framework.test import APIClient

from core.models import EhrBrand, EhrClientKey, EhrVendor
from core.patient_access import client_keys

VENDORS = "/api/v1/ehr_vendors"
BRANDS = "/api/v1/ehr_brands"


@pytest.fixture(autouse=True)
def fernet_key(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(client_keys, "encryption_keys", lambda: [key])
    return key


@pytest.fixture
def superuser_client(superuser):
    client = APIClient()
    client.default_format = "json"
    client.force_authenticate(superuser)
    return client


@pytest.fixture
def practitioner_client(user):
    client = APIClient()
    client.default_format = "json"
    client.force_authenticate(user)
    return client


@pytest.fixture
def vendor(db):
    return EhrVendor.objects.create(name="Epic", ehr_client_id="epic-client-id")


@pytest.fixture
def brand(vendor):
    return EhrBrand.objects.create(name="NY Hospital", vendor=vendor, fhir_base_url="https://ny.example.org/R4")


def test_a_vendor_starts_public_and_can_be_made_confidential(superuser_client, vendor):
    body = superuser_client.get(f"{VENDORS}/{vendor.id}").json()
    assert body["clientType"] == "public"
    assert body["jwksUrl"].endswith(f"/.well-known/jwks/ehr-vendor/{vendor.id}.json")
    assert body["clientKeys"] == []
    r = superuser_client.patch(f"{VENDORS}/{vendor.id}", {"clientType": "confidential"})
    assert r.status_code == 200
    vendor.refresh_from_db()
    assert vendor.client_type == "confidential"


def test_an_unknown_client_type_is_refused(superuser_client, vendor):
    assert superuser_client.patch(f"{VENDORS}/{vendor.id}", {"clientType": "secret"}).status_code == 400


def test_generate_returns_the_private_key_once_and_keeps_it_encrypted(superuser_client, vendor):
    r = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "RS384"})
    assert r.status_code == 201
    assert r["Cache-Control"] == "no-store"
    body = r.json()
    pem = body["privateKeyPem"]
    key = EhrClientKey.objects.get(pk=body["id"])
    assert key.vendor == vendor and key.alg == "RS384" and key.kid == body["kid"]
    assert pem not in key.private_key_encrypted
    assert client_keys.decrypt_private_key(key.private_key_encrypted) == pem
    # Never again: not on the vendor, not in the key list.
    listed = superuser_client.get(f"{VENDORS}/{vendor.id}/client_keys").json()
    assert listed == [{k: v for k, v in body.items() if k != "privateKeyPem"}]
    assert "privateKeyPem" not in str(superuser_client.get(f"{VENDORS}/{vendor.id}").json())
    assert listed[0]["hasPrivateKey"] is True


def test_generate_adds_to_the_set_rather_than_replacing_it(superuser_client, vendor):
    superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "RS384"})
    superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "ES384"})
    assert sorted(vendor.client_keys.values_list("alg", flat=True)) == ["ES384", "RS384"]


def test_generate_without_encryption_keys_is_refused(superuser_client, vendor, monkeypatch):
    monkeypatch.setattr(client_keys, "encryption_keys", lambda: [])
    r = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "RS384"})
    assert r.status_code == 400
    assert "PATIENT_ACCESS_ENCRYPTION_KEYS" in str(r.json())
    assert not vendor.client_keys.exists()


def test_generate_refuses_an_unknown_algorithm(superuser_client, vendor):
    r = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "RS256"})
    assert r.status_code == 400


def test_import_adds_public_keys_without_a_private_key(superuser_client, vendor):
    public_jwk, _ = client_keys.generate("ES384")
    r = superuser_client.post(
        f"{VENDORS}/{vendor.id}/client_keys/import", {"jwks": f'{{"keys": [{_json(public_jwk)}]}}'}
    )
    assert r.status_code == 201
    [key] = r.json()
    assert key["kid"] == public_jwk["kid"] and key["hasPrivateKey"] is False
    assert EhrClientKey.objects.get(pk=key["id"]).private_key_encrypted == ""


def test_import_refuses_a_kid_the_set_already_has(superuser_client, vendor):
    public_jwk, _ = client_keys.generate("RS384")
    jwks = f'{{"keys": [{_json(public_jwk)}]}}'
    assert superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/import", {"jwks": jwks}).status_code == 201
    r = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/import", {"jwks": jwks})
    assert r.status_code == 400
    assert vendor.client_keys.count() == 1


def test_import_refuses_a_private_jwk(superuser_client, vendor):
    r = superuser_client.post(
        f"{VENDORS}/{vendor.id}/client_keys/import", {"jwks": '{"kty": "RSA", "n": "x", "e": "AQAB", "d": "y"}'}
    )
    assert r.status_code == 400
    assert "private key members" in str(r.json())


def test_remove_deletes_only_that_owners_key(superuser_client, vendor, brand):
    vendor_key = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {}).json()
    brand_key = superuser_client.post(f"{BRANDS}/{brand.id}/client_keys/generate", {}).json()
    # A key id under the wrong owner is not found.
    assert superuser_client.delete(f"{VENDORS}/{vendor.id}/client_keys/{brand_key['id']}").status_code == 404
    assert superuser_client.delete(f"{VENDORS}/{vendor.id}/client_keys/{vendor_key['id']}").status_code == 204
    assert not vendor.client_keys.exists() and brand.client_keys.count() == 1


def test_the_vendor_jwks_serves_public_keys_that_verify_its_signatures(client, superuser_client, vendor):
    body = superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {"alg": "RS384"}).json()
    r = client.get(f"/.well-known/jwks/ehr-vendor/{vendor.id}.json")  # anonymous
    assert r.status_code == 200
    assert "max-age" in r["Cache-Control"]
    [served] = r.json()["keys"]
    assert served["kid"] == body["kid"] and "d" not in served
    assertion = jwt.encode(
        {"iss": "epic-client-id"}, body["privateKeyPem"], algorithm="RS384", headers={"kid": body["kid"]}
    )
    assert jwt.decode(assertion, jwt.PyJWK(served).key, algorithms=["RS384"])["iss"] == "epic-client-id"


def test_a_missing_owner_has_no_jwks(client, db):
    assert client.get("/.well-known/jwks/ehr-vendor/999999.json").status_code == 404
    assert client.get("/.well-known/jwks/ehr-brand/999999.json").status_code == 404


def test_a_brand_follows_its_vendor_until_overridden(superuser_client, vendor, brand):
    vendor.client_type = "confidential"
    vendor.save()
    body = superuser_client.get(f"{BRANDS}/{brand.id}").json()
    assert body["clientTypeOverride"] is None
    assert body["effectiveClientType"] == "confidential"
    assert body["vendorClientType"] == "confidential"
    assert body["jwksUrl"].endswith(f"/.well-known/jwks/ehr-brand/{brand.id}.json")
    r = superuser_client.patch(f"{BRANDS}/{brand.id}", {"clientTypeOverride": "public"})
    assert r.status_code == 200 and r.json()["effectiveClientType"] == "public"
    r = superuser_client.patch(f"{BRANDS}/{brand.id}", {"clientTypeOverride": None})
    assert r.json()["effectiveClientType"] == "confidential"


def test_the_override_is_written_with_the_brands_own_fields(superuser_client, brand):
    r = superuser_client.patch(f"{BRANDS}/{brand.id}", {"clientTypeOverride": "confidential", "name": "Renamed"})
    assert r.status_code == 200
    brand.refresh_from_db()
    assert brand.client_type_override == "confidential" and brand.name == "Renamed"


def test_a_brand_has_its_own_jwks(client, superuser_client, vendor, brand):
    superuser_client.post(f"{VENDORS}/{vendor.id}/client_keys/generate", {})
    brand_key = superuser_client.post(f"{BRANDS}/{brand.id}/client_keys/generate", {"alg": "ES384"}).json()
    served = client.get(f"/.well-known/jwks/ehr-brand/{brand.id}.json").json()["keys"]
    assert [k["kid"] for k in served] == [brand_key["kid"]]


def test_the_vendor_detail_marks_overridden_brands(superuser_client, vendor, brand):
    brand.client_type_override = "confidential"
    brand.save()
    [listed] = superuser_client.get(f"{VENDORS}/{vendor.id}").json()["brands"]
    assert listed["clientTypeOverride"] == "confidential"


def test_brands_are_not_listed(superuser_client, brand):
    assert superuser_client.get(BRANDS).status_code == 405  # the vendor's detail lists its brands


def test_deleting_a_brand_deletes_its_own_keys(superuser_client, brand):
    superuser_client.post(f"{BRANDS}/{brand.id}/client_keys/generate", {})
    assert superuser_client.delete(f"{BRANDS}/{brand.id}").status_code == 204
    assert not EhrClientKey.objects.exists()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "{VENDORS}/{vendor}/client_keys"),
        ("post", "{VENDORS}/{vendor}/client_keys/generate"),
        ("post", "{VENDORS}/{vendor}/client_keys/import"),
        ("get", "{BRANDS}/{brand}"),
        ("patch", "{BRANDS}/{brand}"),
        ("post", "{BRANDS}/{brand}/client_keys/generate"),
    ],
)
def test_non_superusers_are_refused(practitioner_client, vendor, brand, method, path):
    url = path.format(VENDORS=VENDORS, BRANDS=BRANDS, vendor=vendor.id, brand=brand.id)
    assert getattr(practitioner_client, method)(url, {}).status_code == 403


def test_a_key_has_exactly_one_owner(vendor, brand):
    from django.db import IntegrityError, transaction

    with pytest.raises(IntegrityError), transaction.atomic():
        EhrClientKey.objects.create(vendor=vendor, brand=brand, kid="k", alg="RS384", public_jwk={})
    with pytest.raises(IntegrityError), transaction.atomic():
        EhrClientKey.objects.create(kid="k", alg="RS384", public_jwk={})


def _json(value) -> str:
    import json

    return json.dumps(value)


def _import_private(client, path, pem, kid=None):
    return client.post(f"{path}/client_keys/import_private", {"privateKey": pem, "kid": kid})


def test_an_imported_private_key_is_added_held_and_never_returned(client, superuser_client, vendor):
    public_jwk, pem = client_keys.generate("RS384")
    r = _import_private(superuser_client, f"{VENDORS}/{vendor.id}", pem, "registered-1")
    assert r.status_code == 201
    body = r.json()
    assert body["kid"] == "registered-1" and body["hasPrivateKey"] is True
    assert "privateKeyPem" not in body
    key = EhrClientKey.objects.get(pk=body["id"])
    assert pem not in key.private_key_encrypted
    assert client_keys.decrypt_private_key(key.private_key_encrypted) == pem
    [served] = client.get(f"/.well-known/jwks/ehr-vendor/{vendor.id}.json").json()["keys"]
    assertion = jwt.encode({"iss": "x"}, pem, algorithm="RS384", headers={"kid": "registered-1"})
    assert served["kid"] == "registered-1"
    assert jwt.decode(assertion, jwt.PyJWK(served).key, algorithms=["RS384"]) == {"iss": "x"}


def test_a_private_key_attaches_to_its_pasted_public_key(superuser_client, vendor):
    public_jwk, pem = client_keys.generate("ES384")
    path = f"{VENDORS}/{vendor.id}"
    [pasted] = superuser_client.post(
        f"{path}/client_keys/import", {"jwks": _json({**public_jwk, "kid": "from-ehr"})}
    ).json()
    assert pasted["hasPrivateKey"] is False
    r = _import_private(superuser_client, path, pem)
    assert r.status_code == 200
    assert r.json()["id"] == pasted["id"] and r.json()["kid"] == "from-ehr" and r.json()["hasPrivateKey"] is True
    assert vendor.client_keys.count() == 1


def test_a_private_key_is_not_imported_twice(superuser_client, vendor):
    _, pem = client_keys.generate("RS384")
    path = f"{VENDORS}/{vendor.id}"
    assert _import_private(superuser_client, path, pem).status_code == 201
    r = _import_private(superuser_client, path, pem)
    assert r.status_code == 400 and "already holds" in str(r.json())


def test_a_kid_contradicting_the_pasted_entry_is_refused(superuser_client, vendor):
    public_jwk, pem = client_keys.generate("RS384")
    path = f"{VENDORS}/{vendor.id}"
    superuser_client.post(f"{path}/client_keys/import", {"jwks": _json({**public_jwk, "kid": "from-ehr"})})
    r = _import_private(superuser_client, path, pem, "something-else")
    assert r.status_code == 400 and "from-ehr" in str(r.json())
    assert not vendor.client_keys.get().has_private_key


def test_a_kid_used_by_another_key_is_refused(superuser_client, vendor):
    path = f"{VENDORS}/{vendor.id}"
    assert _import_private(superuser_client, path, client_keys.generate("RS384")[1], "k1").status_code == 201
    r = _import_private(superuser_client, path, client_keys.generate("RS384")[1], "k1")
    assert r.status_code == 400 and "different key with kid k1" in str(r.json())


def test_a_brand_imports_its_own_private_key(superuser_client, vendor, brand):
    r = _import_private(superuser_client, f"{BRANDS}/{brand.id}", client_keys.generate("ES384")[1])
    assert r.status_code == 201
    assert brand.client_keys.count() == 1 and not vendor.client_keys.exists()


def test_a_bad_private_key_import_is_refused(superuser_client, vendor):
    r = _import_private(superuser_client, f"{VENDORS}/{vendor.id}", "-----BEGIN PRIVATE KEY-----\nnope")
    assert r.status_code == 400 and not vendor.client_keys.exists()


def test_import_private_without_encryption_keys_is_refused(superuser_client, vendor, monkeypatch):
    monkeypatch.setattr(client_keys, "encryption_keys", lambda: [])
    r = _import_private(superuser_client, f"{VENDORS}/{vendor.id}", client_keys.generate("RS384")[1])
    assert r.status_code == 400 and "PATIENT_ACCESS_ENCRYPTION_KEYS" in str(r.json())
    assert not vendor.client_keys.exists()


def test_non_superusers_cannot_import_a_private_key(practitioner_client, vendor):
    r = _import_private(practitioner_client, f"{VENDORS}/{vendor.id}", client_keys.generate("RS384")[1])
    assert r.status_code == 403


def test_a_private_jwk_set_imports_with_its_kid(client, superuser_client, vendor):
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**RSAAlgorithm.to_jwk(key, as_dict=True), "kid": "epic-nonprod-20261212", "use": "sig", "alg": "RS384"}
    r = _import_private(superuser_client, f"{VENDORS}/{vendor.id}", _json({"keys": [jwk]}))
    assert r.status_code == 201
    assert r.json()["kid"] == "epic-nonprod-20261212" and r.json()["hasPrivateKey"] is True
    [served] = client.get(f"/.well-known/jwks/ehr-vendor/{vendor.id}.json").json()["keys"]
    assert served["kid"] == "epic-nonprod-20261212" and not {"d", "p", "q"} & served.keys()


def test_a_jwk_kid_contradicting_the_pasted_entry_is_refused(superuser_client, vendor):
    from jwt.algorithms import RSAAlgorithm

    public_jwk, pem = client_keys.generate("RS384")
    path = f"{VENDORS}/{vendor.id}"
    superuser_client.post(f"{path}/client_keys/import", {"jwks": _json({**public_jwk, "kid": "from-ehr"})})
    from cryptography.hazmat.primitives import serialization

    private = serialization.load_pem_private_key(pem.encode(), password=None)
    jwk = {**RSAAlgorithm.to_jwk(private, as_dict=True), "kid": "other"}
    r = _import_private(superuser_client, path, _json(jwk))
    assert r.status_code == 400 and "from-ehr" in str(r.json())
