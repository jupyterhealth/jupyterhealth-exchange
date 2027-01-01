"""The EHRs admin API for brands and locations: /api/v1/ehr_brands and /api/v1/ehr_brand_locations,
superuser-only like /api/v1/ehr_vendors. Create under a parent, read, update, delete; no lists (a
vendor's detail lists its brands, a brand's its locations)."""

import pytest
from rest_framework.test import APIClient

from core.models import EhrBrand, EhrBrandLocation, EhrVendor, FhirSource
from core.patient_access import directory

BRANDS = "/api/v1/ehr_brands"
LOCATIONS = "/api/v1/ehr_brand_locations"


def api(user):
    client = APIClient()
    client.default_format = "json"
    client.force_authenticate(user)
    return client


@pytest.fixture
def superuser_client(superuser):
    return api(superuser)


@pytest.fixture
def practitioner_client(user):
    return api(user)


@pytest.fixture
def vendor(db):
    return EhrVendor.objects.create(name="Epic", ehr_client_id="epic-client-id")


@pytest.fixture
def brand(vendor):
    return EhrBrand.objects.create(name="Mount Sinai", vendor=vendor, fhir_base_url="https://sinai.example.org/R4")


@pytest.fixture
def location(brand):
    return EhrBrandLocation.objects.create(brand=brand, name="Mount Sinai West", city="New York", state="NY")


# --- brands ------------------------------------------------------------------------------------


def test_a_brand_is_created_under_a_vendor(superuser_client, vendor):
    r = superuser_client.post(
        BRANDS,
        {"vendor": vendor.id, "name": "NYU Langone", "fhirBaseUrl": " https://nyu.example.org/R4/ ", "npiType2": "123"},
    )
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["vendorName"] == "Epic" and body["effectiveClientType"] == "public" and body["locations"] == []
    created = EhrBrand.objects.get(id=body["id"])
    assert created.vendor == vendor and created.fhir_base_url == "https://nyu.example.org/R4/"  # trimmed, as given


@pytest.mark.parametrize("url", ["nyu.example.org/R4", "ftp://nyu.example.org", "https://", ""])
def test_a_brand_needs_an_absolute_http_url(superuser_client, vendor, url):
    r = superuser_client.post(BRANDS, {"vendor": vendor.id, "name": "NYU", "fhirBaseUrl": url})
    assert r.status_code == 400 and "fhirBaseUrl" in r.json()


@pytest.mark.parametrize(
    ("existing", "given"),
    [
        ("https://x.example.org/R4", "https://x.example.org/R4/"),
        ("https://x.example.org/R4/", "https://x.example.org/R4"),
    ],
)
def test_a_base_url_is_unique_whatever_its_trailing_slash(superuser_client, vendor, existing, given):
    EhrBrand.objects.create(
        name="Imported", vendor=vendor, fhir_base_url=existing
    )  # import keeps the bundle's spelling
    r = superuser_client.post(BRANDS, {"vendor": vendor.id, "name": "Copy", "fhirBaseUrl": given})
    assert r.status_code == 400 and "fhirBaseUrl" in r.json()


def test_a_brand_keeps_its_own_base_url_when_updated(superuser_client, brand):
    r = superuser_client.patch(BRANDS + f"/{brand.id}", {"fhirBaseUrl": f"{brand.fhir_base_url}/", "name": "Renamed"})
    assert r.status_code == 200, r.content


def test_a_brand_needs_a_name_and_a_vendor(superuser_client, vendor):
    r = superuser_client.post(BRANDS, {"fhirBaseUrl": "https://x.example.org"})
    assert r.status_code == 400 and {"name", "vendor"} <= set(r.json())


def test_a_brand_reads_with_its_locations_by_name(superuser_client, brand, location):
    EhrBrandLocation.objects.create(brand=brand, name="Mount Sinai Brooklyn")
    body = superuser_client.get(f"{BRANDS}/{brand.id}").json()
    assert [loc["name"] for loc in body["locations"]] == ["Mount Sinai Brooklyn", "Mount Sinai West"]


def test_a_brand_is_updated_but_stays_with_its_vendor(superuser_client, brand):
    other = EhrVendor.objects.create(name="Oracle Health")
    r = superuser_client.patch(f"{BRANDS}/{brand.id}", {"name": "Mount Sinai Health", "fhirVersion": "4.0.1"})
    assert r.status_code == 200
    brand.refresh_from_db()
    assert (brand.name, brand.fhir_version) == ("Mount Sinai Health", "4.0.1")
    r = superuser_client.patch(f"{BRANDS}/{brand.id}", {"vendor": other.id})
    assert r.status_code == 400 and "vendor" in r.json()


def test_deleting_a_brand_deletes_its_locations_and_keeps_patients_sources(
    superuser_client, brand, location, patient, device
):
    source = FhirSource.objects.create(patient=patient, data_source=device, label="Sinai", ehr_brand_location=location)
    assert superuser_client.delete(f"{BRANDS}/{brand.id}").status_code == 204
    assert not EhrBrandLocation.objects.exists()
    source.refresh_from_db()
    assert source.ehr_brand_location is None  # the record stays; only the link goes


def test_a_vendor_can_be_deleted_once_its_brands_are(superuser_client, vendor, brand):
    assert superuser_client.delete(f"/api/v1/ehr_vendors/{vendor.id}").status_code == 400
    superuser_client.delete(f"{BRANDS}/{brand.id}")
    assert superuser_client.delete(f"/api/v1/ehr_vendors/{vendor.id}").status_code == 204


def test_a_deleted_brand_is_not_set_up_for_the_pull(vendor, brand):
    assert directory.source_settings(vendor.name, str(brand.id)).registration.client_id == "epic-client-id"
    brand_id = str(brand.id)
    brand.delete()
    with pytest.raises(KeyError):
        directory.source_settings(vendor.name, brand_id)
    assert directory.source_settings(vendor.name).registration.client_id == "epic-client-id"  # the vendor still is


# --- locations ---------------------------------------------------------------------------------


def test_a_location_is_created_under_a_brand(superuser_client, brand):
    r = superuser_client.post(
        LOCATIONS,
        {"brand": brand.id, "name": "Mount Sinai Queens", "addressText": "25-10 30th Ave", "state": "NY"},
    )
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["brandName"] == "Mount Sinai" and body["vendor"] == brand.vendor_id
    assert EhrBrandLocation.objects.get(id=body["id"]).brand == brand


def test_a_location_needs_a_name_and_a_brand(superuser_client):
    r = superuser_client.post(LOCATIONS, {"city": "Boston"})
    assert r.status_code == 400 and {"name", "brand"} <= set(r.json())


def test_a_location_is_read_updated_and_stays_with_its_brand(superuser_client, vendor, location):
    assert superuser_client.get(f"{LOCATIONS}/{location.id}").json()["city"] == "New York"
    r = superuser_client.patch(f"{LOCATIONS}/{location.id}", {"postalCode": "10019"})
    assert r.status_code == 200
    location.refresh_from_db()
    assert location.postal_code == "10019"
    other = EhrBrand.objects.create(name="Other", vendor=vendor, fhir_base_url="https://other.example.org")
    r = superuser_client.patch(f"{LOCATIONS}/{location.id}", {"brand": other.id})
    assert r.status_code == 400 and "brand" in r.json()


def test_deleting_a_location_keeps_patients_sources(superuser_client, brand, location, patient, device):
    source = FhirSource.objects.create(patient=patient, data_source=device, label="Sinai", ehr_brand_location=location)
    assert superuser_client.delete(f"{LOCATIONS}/{location.id}").status_code == 204
    source.refresh_from_db()
    assert source.ehr_brand_location is None


def test_locations_are_not_listed(superuser_client, location):
    assert superuser_client.get(LOCATIONS).status_code == 405


# --- who may ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", BRANDS, {"name": "x", "fhirBaseUrl": "https://x.example.org"}),
        ("delete", f"{BRANDS}/{{brand}}", {}),
        ("get", f"{LOCATIONS}/{{location}}", {}),
        ("post", LOCATIONS, {"name": "x"}),
        ("patch", f"{LOCATIONS}/{{location}}", {"name": "x"}),
        ("delete", f"{LOCATIONS}/{{location}}", {}),
    ],
)
def test_non_superusers_are_refused(practitioner_client, brand, location, method, path, body):
    url = path.format(brand=brand.id, location=location.id)
    assert getattr(practitioner_client, method)(url, body).status_code == 403
    assert EhrBrand.objects.filter(id=brand.id).exists() and EhrBrandLocation.objects.filter(id=location.id).exists()
