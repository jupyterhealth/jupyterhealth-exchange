import logging

from django.shortcuts import render
from django.urls import reverse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.models import OW_USER_ID_SYSTEM, EhrVendor, PatientIdentifier
from core.services.ehr_locations import DEFAULT_LIMIT, search_locations
from core.views.patient_facing import patient_facing_config

logger = logging.getLogger(__name__)

EHR_PATIENT_PORTAL_CLIENT_NAME = "EHR Patient Portal"


def _config():
    config = patient_facing_config(
        EHR_PATIENT_PORTAL_CLIENT_NAME, "ehr-patient-portal", reverse("ehr-patient-portal-connect")
    )
    # The consent screen (shown before the patient has picked a hospital) and the receipt
    # screen both need an "expected data types" list; the actual scope is now vendor-specific
    # and not known this early, so this is every type the client can ever pull, regardless of
    # which brand/vendor or which of its scopes the patient goes on to select.
    config["expectedResourceTypes"] = sorted(
        {token.removeprefix("patient/").removesuffix(".read") for token in EhrVendor.SUPPORTED_SCOPES}
    )
    return config


def ehr_patient_portal_connect(request):
    """Patient-facing start page: invitation -> hub -> consent -> hospital picker -> Epic authorize."""
    return render(request, "clients/ehr-patient-portal/connect.html", {"config": _config()})


def ehr_patient_portal_callback(request):
    """Epic's return page: finish the SMART handshake, import the records, then hand off to the done screen."""
    return render(request, "clients/ehr-patient-portal/callback.html", {"config": _config()})


def _parse_limit(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def brands_search(request):
    """GET /api/v1/ehr-patient-portal/brands?q=&state=&postal=&limit= -- searches facilities by name/city/brand (`q`) and state/postal; each result carries the brand's fhir_base_url (the SMART `iss`) plus its vendor's ehr_client_id, supported_scopes and sign-in settings, everything the browser needs to authorize."""
    params = request.query_params
    found = search_locations(
        q=params.get("q") or "",
        state=params.get("state") or "",
        postal=params.get("postal") or "",
        limit=_parse_limit(params.get("limit")),
    )

    results = [
        {
            # The id is what the client sends back as FhirSource.ehr_brand_location, recording which facility the patient picked (the connection itself cannot tell them apart).
            "id": loc.id,
            "facility_name": loc.name,
            "address_text": loc.address_text,
            "city": loc.city,
            "state": loc.state,
            "postal_code": loc.postal_code,
            "brand_name": loc.brand.name,
            "fhir_base_url": loc.brand.fhir_base_url,
            "ehr_client_id": loc.brand.vendor.ehr_client_id,
            "supported_scopes": loc.brand.vendor.supported_scopes,
            "skip_type_checklist": loc.brand.vendor.skip_type_checklist,
            "extra_scopes": loc.brand.vendor.extra_scopes,
        }
        for loc in found
    ]
    return Response({"results": results})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def save_patient_identifier(request):
    """POST /api/v1/ehr-patient-portal/identifier {system, value} -- additively attaches an external identifier to the authenticated patient; get_or_create keeps it idempotent and never replaces other identifiers (unlike the practitioner PATCH path)."""
    patient = request.user.get_patient()
    if patient is None:
        return Response({"error": "Authenticated user is not a patient"}, status=400)

    system = request.data.get("system")
    value = request.data.get("value")
    if not system or not value:
        return Response({"error": "system and value are required"}, status=400)
    if system == OW_USER_ID_SYSTEM:
        return Response({"error": "The Open Wearables link is set by connecting Open Wearables"}, status=400)

    identifier, created = PatientIdentifier.objects.get_or_create(
        system=system, value=value, defaults={"patient": patient}
    )
    # (system, value) is globally unique, so the existing row may belong to someone else; reporting 200 there would tell the caller it was attached when it was not.
    if not created and identifier.patient_id != patient.id:
        return Response({"error": "Identifier is already assigned to another patient"}, status=409)
    return Response({"system": system, "value": value})
