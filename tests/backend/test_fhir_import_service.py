"""The in-process import (core/services/fhir_import.py) and source registration (core/services/fhir_source.py).

Both are what the HTTP endpoints do, callable without a request. The endpoint tests in
test_fhir_r4_import.py and test_fhir_source_practitioner.py stay the guard on HTTP behaviour; these
check that a caller inside the process gets the same writes and the same refusals.
"""

import pytest
from django.db import InterfaceError, OperationalError
from rest_framework.exceptions import PermissionDenied

from core.models import (
    EhrBrand,
    EhrBrandLocation,
    EhrVendor,
    FhirAuxResource,
    FhirSource,
    JheUser,
    PractitionerOrganization,
    fhir_source_uri,
)
from core.services import fhir_import as fhir_import_service
from core.services.fhir_import import Imported, Rejected, WriteContext, import_r4_resource
from core.services.fhir_source import register_fhir_source


@pytest.fixture
def fhir_source(patient, device):
    return FhirSource.objects.create(patient=patient, data_source=device, label="Patient EHR")


def _condition(patient, resource_id="epic-cond-1", text="HTN"):
    return {
        "resourceType": "Condition",
        "id": resource_id,
        "clinicalStatus": {
            "coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]
        },
        "code": {"text": text},
        "subject": {"reference": f"Patient/{patient.id}"},
    }


def _header(fhir_source):
    return {"HTTP_X_JHE_FHIR_SOURCE_ID": str(fhir_source.id)}


# -- importing in process --


def test_in_process_import_stores_what_the_endpoint_stores(api_client, patient, fhir_source):
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    result = import_r4_resource("Condition", _condition(patient), context)
    assert isinstance(result, Imported), result
    assert result.created and result.resource_type == "Condition"
    assert result.dropped == () and result.enriched == ()
    row = FhirAuxResource.objects.get(fhir_source=fhir_source)
    assert result.resource["id"] == str(row.pk)

    # The endpoint then finds the stored record identical to what it would write itself: it
    # answers 200 and leaves the row alone.
    again = api_client.post("/fhir-import/R4/Condition", _condition(patient), **_header(fhir_source))
    entry = again.json()["entry"][0]
    assert entry["response"]["status"] == "200 OK", again.text
    assert entry["resource"] == result.resource
    assert FhirAuxResource.objects.get(pk=row.pk).last_updated == row.last_updated


def test_in_process_reimport_refreshes_the_record(patient, fhir_source):
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    first = import_r4_resource("Condition", _condition(patient), context)
    again = import_r4_resource("Condition", _condition(patient, text="HTN (updated)"), context)
    assert isinstance(first, Imported) and isinstance(again, Imported)
    assert first.created and not again.created
    assert again.resource["id"] == first.resource["id"]
    assert FhirAuxResource.objects.get(fhir_source=fhir_source).fhir_data["code"] == {"text": "HTN (updated)"}


def test_in_process_import_reports_conversion_warnings(patient, fhir_source):
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    # No clinicalStatus: defaulted to 'unknown' (enriched); CarePlan.activity.detail: dropped.
    condition = import_r4_resource(
        "Condition", {"resourceType": "Condition", "subject": {"reference": f"Patient/{patient.id}"}}, context
    )
    assert isinstance(condition, Imported)
    assert [issue["expression"] for issue in condition.enriched] == [["Condition.clinicalStatus"]]
    care_plan = import_r4_resource(
        "CarePlan",
        {
            "resourceType": "CarePlan",
            "status": "active",
            "intent": "plan",
            "subject": {"reference": f"Patient/{patient.id}"},
            "activity": [{"detail": {"status": "in-progress", "description": "Walk 30 min daily"}}],
        },
        context,
    )
    assert isinstance(care_plan, Imported)
    assert care_plan.dropped == ("activity",)


def test_in_process_import_returns_the_rejection_instead_of_raising(patient, fhir_source):
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    unsupported = import_r4_resource("NotAResource", {"resourceType": "NotAResource"}, context)
    assert isinstance(unsupported, Rejected)
    assert (unsupported.status, unsupported.code) == (404, "not_found")
    assert unsupported.issues[0]["severity"] == "error"

    # R4 Coverage.payor is dropped and its loss makes the R5 Coverage invalid: the rejection
    # carries the error and the drop, as the endpoint's error entry does.
    invalid = import_r4_resource(
        "Coverage",
        {
            "resourceType": "Coverage",
            "status": "active",
            "beneficiary": {"reference": f"Patient/{patient.id}"},
            "payor": [{"reference": "Organization/1"}],
        },
        context,
    )
    assert isinstance(invalid, Rejected)
    assert invalid.status == 400 and invalid.dropped == ("payor",)
    assert not FhirAuxResource.objects.exists()


def test_in_process_import_rejects_a_resource_the_store_will_not_take(patient, fhir_source):
    # A NUL byte is valid JSON text and invalid in a Postgres jsonb column: the store refuses
    # this one resource (a DataError), so it is a rejection and the caller carries on. The
    # write is its own atomic block, so the refusal leaves the connection usable (here, inside
    # the test's transaction, as in the process without one). No transactional test marker: its
    # flush would drop the rows the migrations create, for every later test under --reuse-db.
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    result = import_r4_resource("Condition", _condition(patient, text="HTN\u0000"), context)
    assert isinstance(result, Rejected), result
    assert result.status == 400 and result.resource_type == "Condition"
    assert not FhirAuxResource.objects.exists()
    # The store still works afterwards.
    assert isinstance(import_r4_resource("Condition", _condition(patient), context), Imported)


def test_in_process_import_raises_when_the_store_cannot_be_written(patient, fhir_source, monkeypatch):
    # A lost connection is the store failing, not a bad resource: it is raised, so a caller
    # counting rejections does not count every resource after the fault and call the import done.
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    for fault in (OperationalError("server closed the connection unexpectedly"), InterfaceError("connection closed")):

        def lost(converted, ctx, fault=fault):
            raise fault

        monkeypatch.setattr(fhir_import_service, "write", lost)
        with pytest.raises(type(fault)):
            import_r4_resource("Condition", _condition(patient), context)


# -- who may write under a source --


def test_patient_writes_under_their_own_source_only(patient, device, fhir_source):
    context = WriteContext.authorized(patient.jhe_user, fhir_source)
    assert context.patient == patient and context.fhir_source == fhir_source

    other = JheUser.objects.create_user(email="other@example.org", user_type="patient").patient
    other_source = FhirSource.objects.create(patient=other, data_source=device, label="Other EHR")
    with pytest.raises(PermissionDenied):
        WriteContext.authorized(patient.jhe_user, other_source)


def test_practitioner_needs_manage_data_to_write_under_a_source(user, organization, fhir_source):
    # The ``user`` fixture is a practitioner with manage_data in the patient's organization.
    context = WriteContext.authorized(user, fhir_source)
    assert context.patient == fhir_source.patient

    viewer = JheUser.objects.create_user(email="viewer@example.org", password="unused", user_type="practitioner")
    PractitionerOrganization.objects.create(practitioner=viewer.practitioner, organization=organization, role="viewer")
    with pytest.raises(PermissionDenied):
        WriteContext.authorized(viewer, fhir_source)


def test_endpoint_requires_a_source_for_every_entry(api_client, patient, device, fhir_source):
    # With no header, each entry names its own source. An entry that names none is refused, an
    # OMH Observation (the mapped store, which does not link to a source) included.
    bundle = {
        "resourceType": "Bundle",
        "type": "batch",
        "entry": [
            {"resource": {**_condition(patient), "meta": {"source": fhir_source_uri(fhir_source.pk)}}},
            {
                "resource": {
                    "resourceType": "Observation",
                    "status": "final",
                    "code": {"coding": [{"system": "https://w3id.org/openmhealth", "code": "omh:blood-glucose:4.0"}]},
                    "subject": {"reference": f"Patient/{patient.id}"},
                }
            },
        ],
    }
    r = api_client.post("/fhir-import/R4", bundle)
    assert r.status_code == 200, r.text
    statuses = [entry["response"]["status"] for entry in r.json()["entry"]]
    assert statuses == ["201 Created", "400 invalid"], r.text
    assert "FhirSource is required" in r.json()["entry"][1]["response"]["outcome"]["issue"][0]["diagnostics"]


# -- registering a source --


@pytest.fixture
def location():
    vendor = EhrVendor.objects.create(name="Epic")
    brand = EhrBrand.objects.create(name="Mercy", vendor=vendor, fhir_base_url="https://mercy.example.org/FHIR/R4")
    return EhrBrandLocation.objects.create(brand=brand, name="Mercy St. Louis")


def test_register_reuses_the_patients_source_for_the_brand(patient, device, location):
    first = register_fhir_source(patient=patient, data_source=device, location=location)
    assert first.created
    assert first.source.label == "Epic - Mercy" and first.source.ehr_brand_location == location

    # The same brand found from the SMART ``iss`` (trailing slash and all), no facility picked.
    again = register_fhir_source(patient=patient, data_source=device, base_url=location.brand.fhir_base_url + "/")
    assert not again.created and again.source == first.source
    assert FhirSource.objects.filter(patient=patient).count() == 1


def test_register_keeps_a_given_label(patient, device, location):
    registered = register_fhir_source(patient=patient, data_source=device, location=location, label="My hospital")
    assert registered.created and registered.source.label == "My hospital"


def test_register_without_a_brand_always_creates(patient, device):
    first = register_fhir_source(patient=patient, data_source=device, label="Upload")
    second = register_fhir_source(patient=patient, data_source=device, label="Upload")
    assert first.created and second.created and first.source != second.source
    assert first.source.ehr_brand_location is None
