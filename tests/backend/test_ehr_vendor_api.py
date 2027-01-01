"""Tests for the EHRs admin API: /api/v1/ehr_vendors, superuser-only like /api/v1/practitioners.

A vendor's detail lists its brands and their locations, read-only: those are edited at
/api/v1/ehr_brands and /api/v1/ehr_brand_locations (test_ehr_brand_api.py), and most come from
manage.py import_ehr_brands.
"""

import pytest
from rest_framework.test import APIClient

from core.models import EhrBrand, EhrBrandLocation, EhrVendor, SignInSettings

URL = "/api/v1/ehr_vendors"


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
def patient_client(patient):
    client = APIClient()
    client.default_format = "json"
    client.force_authenticate(patient.jhe_user)
    return client


@pytest.fixture
def vendor(db):
    v = EhrVendor.objects.create(
        name="Epic",
        ehr_client_id="epic-client-id",
        supported_scopes="patient/Patient.read patient/Condition.read",
    )
    brand = EhrBrand.objects.create(name="Mount Sinai", vendor=v, fhir_base_url="https://sinai.example.org/FHIR/R4")
    EhrBrandLocation.objects.create(
        brand=brand, name="Mount Sinai Hospital", address_text="1 Levy Pl, New York, NY", state="NY"
    )
    EhrBrandLocation.objects.create(brand=brand, name="Mount Sinai West", address_text="1000 10th Ave", state="NY")
    return v


def test_superuser_can_list(superuser_client, vendor):
    r = superuser_client.get(URL)
    assert r.status_code == 200
    row = next(row for row in r.json()["results"] if row["id"] == vendor.id)
    assert row["name"] == "Epic"
    assert row["ehrClientId"] == "epic-client-id"


def test_superuser_can_retrieve_with_brands_and_locations(superuser_client, vendor):
    r = superuser_client.get(f"{URL}/{vendor.id}")
    assert r.status_code == 200
    body = r.json()
    assert body["supportedScopes"] == "patient/Patient.read patient/Condition.read"
    assert len(body["brands"]) == 1
    brand = body["brands"][0]
    assert brand["name"] == "Mount Sinai"
    names = {loc["name"] for loc in brand["locations"]}
    assert names == {"Mount Sinai Hospital", "Mount Sinai West"}


def test_retrieve_orders_brands_and_their_locations_by_name(superuser_client, vendor):
    # The detail page lists each brand with its locations beneath it, so both come back sorted.
    zed = EhrBrand.objects.create(name="Zed Health", vendor=vendor, fhir_base_url="https://zed.example.org/R4")
    for name in ("Zed South", "Zed East"):
        EhrBrandLocation.objects.create(brand=zed, name=name)
    EhrBrand.objects.create(name="Alpha Care", vendor=vendor, fhir_base_url="https://alpha.example.org/R4")

    body = superuser_client.get(f"{URL}/{vendor.id}").json()

    assert [b["name"] for b in body["brands"]] == ["Alpha Care", "Mount Sinai", "Zed Health"]
    by_name = {b["name"]: b for b in body["brands"]}
    assert [loc["name"] for loc in by_name["Zed Health"]["locations"]] == ["Zed East", "Zed South"]
    assert [loc["name"] for loc in by_name["Mount Sinai"]["locations"]] == ["Mount Sinai Hospital", "Mount Sinai West"]
    assert by_name["Alpha Care"]["locations"] == []


def test_superuser_can_create(superuser_client):
    r = superuser_client.post(URL, {"name": "Cerner", "ehrClientId": "cerner-client-id"})
    assert r.status_code == 201, r.text
    assert EhrVendor.objects.filter(name="Cerner", ehr_client_id="cerner-client-id").exists()


def test_superuser_can_update(superuser_client, vendor):
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"ehrClientId": "rotated-client-id"})
    assert r.status_code == 200, r.text
    vendor.refresh_from_db()
    assert vendor.ehr_client_id == "rotated-client-id"


def test_superuser_delete_is_blocked_while_brands_exist(superuser_client, vendor):
    r = superuser_client.delete(f"{URL}/{vendor.id}")
    assert r.status_code == 400
    assert EhrVendor.objects.filter(id=vendor.id).exists()


def test_superuser_can_delete_a_vendor_with_no_brands(superuser_client):
    v = EhrVendor.objects.create(name="Unused Vendor")
    r = superuser_client.delete(f"{URL}/{v.id}")
    assert r.status_code == 204
    assert not EhrVendor.objects.filter(id=v.id).exists()


def test_practitioner_is_denied(practitioner_client, vendor):
    assert practitioner_client.get(URL).status_code == 403
    assert practitioner_client.get(f"{URL}/{vendor.id}").status_code == 403
    assert practitioner_client.post(URL, {"name": "X"}).status_code == 403
    assert practitioner_client.delete(f"{URL}/{vendor.id}").status_code == 403


def test_patient_is_denied(patient_client, vendor):
    assert patient_client.get(URL).status_code == 403


def test_anonymous_is_401(db, vendor):
    assert APIClient().get(URL).status_code == 401


def test_superuser_can_set_the_sign_in_settings(superuser_client, vendor):
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"skipTypeChecklist": True, "extraScopes": "profile"})
    assert r.status_code == 200, r.text
    vendor.refresh_from_db()
    assert vendor.skip_type_checklist is True and vendor.extra_scopes == "profile"
    row = next(row for row in superuser_client.get(URL).json()["results"] if row["id"] == vendor.id)
    assert row["skipTypeChecklist"] is True and row["extraScopes"] == "profile"


@pytest.mark.parametrize(
    "given", ["profile,patient/Binary.read", "profile, patient/Binary.read", " profile\n patient/Binary.read profile "]
)
def test_extra_scopes_are_stored_one_space_apart_whatever_separated_them(superuser_client, vendor, given):
    # The admin page's text box and an API client may send commas or stray whitespace; the row
    # holds the one spelling every reader splits on, so no sign-in ever asks for "profile,patient/Binary.read".
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"extraScopes": given})
    assert r.status_code == 200, r.text
    vendor.refresh_from_db()
    assert vendor.extra_scopes == "profile patient/Binary.read"
    created = superuser_client.post(URL, {"name": "Acme EHR", "extraScopes": given})
    assert created.status_code == 201, created.text
    assert EhrVendor.objects.get(name="Acme EHR").extra_scopes == "profile patient/Binary.read"


def test_sign_in_settings_normalize_their_scopes():
    assert SignInSettings(extra_scopes="a,b, c  a").extra_scopes == "a b c"
    assert SignInSettings().extra_scopes == ""


def test_migration_0053_sets_the_known_vendors_sign_in_settings_and_keeps_an_operators_scopes(db):
    # The data step of 0053 moves what the code knew about Epic and Oracle Health onto rows that
    # already existed; rows under any other name are left as they are.
    import importlib

    from django.apps import apps as django_apps

    migration = importlib.import_module("core.migrations.0053_ehrvendor_sign_in_settings")
    EhrVendor.objects.create(name="Epic Production")
    EhrVendor.objects.create(name="Oracle Health Sandbox", extra_scopes="profile")
    EhrVendor.objects.create(name="Other EHR")

    migration.set_sign_in_defaults(django_apps, None)

    by_name = {vendor.name: vendor.sign_in_settings for vendor in EhrVendor.objects.all()}
    assert by_name["Epic Production"] == EhrVendor.EPIC_DEFAULTS
    assert by_name["Oracle Health Sandbox"].extra_scopes == "profile patient/Binary.read"
    assert by_name["Other EHR"] == SignInSettings()


def test_superuser_can_set_the_scope_version_and_query_overrides(superuser_client, vendor):
    overrides = [{"row": "summary-documents", "query": "DocumentReference/$docref"}]
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"scopeVersion": "v2", "queryOverrides": overrides})
    assert r.status_code == 200, r.text
    vendor.refresh_from_db()
    assert vendor.scope_version == "v2" and vendor.query_overrides == overrides
    row = next(row for row in superuser_client.get(URL).json()["results"] if row["id"] == vendor.id)
    assert row["scopeVersion"] == "v2" and row["queryOverrides"] == overrides


def test_a_new_vendor_gets_v1_and_no_overrides(superuser_client):
    r = superuser_client.post(URL, {"name": "Cerner"})
    assert r.status_code == 201, r.text
    assert r.json()["scopeVersion"] == "v1" and r.json()["queryOverrides"] == []


@pytest.mark.parametrize(
    "overrides",
    [
        [{"row": "documents", "query": "Observation"}],  # off the row's resource type
        [{"row": "documents", "query": "https://evil.example/DocumentReference"}],
        [{"row": "documents", "query": "DocumentReference/%2e%2e/Observation"}],
        [{"row": "documents", "query": "DocumentReference?date=ge2020&date=le2021"}],
        [{"row": "no-such-row", "query": "DocumentReference"}],
        [{"row": "documents", "query": "DocumentReference"}, {"row": "documents", "query": "DocumentReference"}],
        [{"row": "documents"}],
        {"documents": "DocumentReference"},
    ],
)
def test_a_bad_query_override_is_refused(superuser_client, vendor, overrides):
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"queryOverrides": overrides})
    assert r.status_code == 400, r.text
    assert "queryOverrides" in r.json()
    vendor.refresh_from_db()
    assert vendor.query_overrides == []


def test_an_unknown_scope_version_is_refused(superuser_client, vendor):
    r = superuser_client.patch(f"{URL}/{vendor.id}", {"scopeVersion": "v3"})
    assert r.status_code == 400, r.text


def test_the_django_admin_form_refuses_a_bad_override(vendor):
    from core.admin import EhrVendorAdminForm

    data = {"name": vendor.name, "scope_version": "v1", "extra_scopes": "", "client_type": "public"}
    bad = EhrVendorAdminForm(
        {**data, "query_overrides": '[{"row": "documents", "query": "Observation"}]'}, instance=vendor
    )
    assert not bad.is_valid() and "must be DocumentReference" in str(bad.errors["query_overrides"])
    good = EhrVendorAdminForm(
        {**data, "query_overrides": '[{"row": "documents", "query": "DocumentReference"}]'}, instance=vendor
    )
    assert good.is_valid(), good.errors


def test_the_smart_sandbox_defaults_carry_its_documents_override():
    """What import_ehr_brands gives a new row of that name (EhrVendor.defaults_for)."""
    assert EhrVendor.defaults_for(EhrVendor.SMART_SANDBOX).query_overrides == [
        {"row": "documents", "query": "DocumentReference"}
    ]
    EhrVendor.defaults_for(EhrVendor.SMART_SANDBOX).query_overrides.clear()  # a copy each time
    assert EhrVendor.defaults_for(EhrVendor.SMART_SANDBOX).query_overrides


def test_migration_0059_gives_a_smart_sandbox_row_its_override_and_keeps_an_operators(db):
    import importlib

    from django.apps import apps as django_apps

    migration = importlib.import_module("core.migrations.0059_ehrvendor_scope_version_query_overrides")
    EhrVendor.objects.create(name="SMART Sandbox")
    EhrVendor.objects.create(name="Epic Production")
    migration.set_smart_sandbox_overrides(django_apps, None)
    assert EhrVendor.objects.get(name="SMART Sandbox").query_overrides == [
        {"row": "documents", "query": "DocumentReference"}
    ]
    assert EhrVendor.objects.get(name="Epic Production").query_overrides == []
    mine = [{"row": "documents", "query": "DocumentReference?category=notes"}]
    EhrVendor.objects.filter(name="SMART Sandbox").update(query_overrides=mine)
    migration.set_smart_sandbox_overrides(django_apps, None)
    assert EhrVendor.objects.get(name="SMART Sandbox").query_overrides == mine
