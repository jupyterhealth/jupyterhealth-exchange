"""The USCDI query table every vendor is pulled with.

Each row's `id` is what JHE stores against it (a vendor's replacement search names its row by
id), so it never changes once shipped; the label is for display and may. A vendor that answers a
row differently gets a replacement search on its EhrVendor row (`vendors.vendor_settings`).
"""

from __future__ import annotations

from .source_settings import FetchProfile, QuerySpec
from .vocab import Keep

# USCDI for a patient-facing pull: one row per type (two for Observation, by category; two for
# DocumentReference: the clinical notes and the generated C-CDA).
USCDI: tuple[QuerySpec, ...] = (
    QuerySpec(
        id="demographics",
        label="Demographics",
        resource_type="Patient",
        query="Patient",
        scope="patient/Patient.read",
        single=True,
    ),
    QuerySpec(
        id="conditions",
        label="Conditions",
        resource_type="Condition",
        query="Condition",
        scope="patient/Condition.read",
    ),
    QuerySpec(
        id="medications",
        label="Medications",
        resource_type="MedicationRequest",
        query="MedicationRequest",
        scope="patient/MedicationRequest.read",
    ),
    QuerySpec(
        id="medication-dispenses",
        label="Medication Dispenses",
        resource_type="MedicationDispense",
        query="MedicationDispense",
        scope="patient/MedicationDispense.read",
    ),
    QuerySpec(
        id="allergies",
        label="Allergies",
        resource_type="AllergyIntolerance",
        query="AllergyIntolerance",
        scope="patient/AllergyIntolerance.read",
    ),
    QuerySpec(
        id="immunizations",
        label="Immunizations",
        resource_type="Immunization",
        query="Immunization",
        scope="patient/Immunization.read",
    ),
    QuerySpec(
        id="procedures",
        label="Procedures",
        resource_type="Procedure",
        query="Procedure",
        scope="patient/Procedure.read",
    ),
    QuerySpec(
        id="labs",
        label="Labs",
        resource_type="Observation",
        query="Observation?category=laboratory",
        scope="patient/Observation.read",
    ),
    QuerySpec(
        id="vital-signs",
        label="Vital Signs",
        resource_type="Observation",
        query="Observation?category=vital-signs",
        scope="patient/Observation.read",
    ),
    QuerySpec(
        id="diagnostic-reports",
        label="Diagnostic Reports",
        resource_type="DiagnosticReport",
        query="DiagnosticReport",
        scope="patient/DiagnosticReport.read",
    ),
    QuerySpec(
        id="documents",
        label="Documents",
        resource_type="DocumentReference",
        query="DocumentReference?category=clinical-note",
        scope="patient/DocumentReference.read",
    ),
    # The generated C-CDA (the patient summary every certified EHR can produce). Vendors expose
    # it under different requests, and which one a server answers is not something its metadata
    # reliably says, so the row carries each known spelling and the server's answer picks:
    # Epic's own document category, then the US Core operation (Oracle Health), then the
    # summary-of-episode document type (eClinicalWorks, athenahealth). A server that files the
    # C-CDA among its clinical notes has already sent it in the row above.
    QuerySpec(
        id="summary-documents",
        label="Summary Documents",
        resource_type="DocumentReference",
        query="DocumentReference?category=summary-document",
        alternatives=(
            "DocumentReference/$docref",
            "DocumentReference?type=http://loinc.org|34133-9",
        ),
        keep=Keep.CCDA,
        scope="patient/DocumentReference.read",
    ),
    QuerySpec(
        id="encounters",
        label="Encounters",
        resource_type="Encounter",
        query="Encounter",
        scope="patient/Encounter.read",
    ),
    QuerySpec(
        id="care-plans",
        label="Care Plans",
        resource_type="CarePlan",
        query="CarePlan?category=assess-plan",
        scope="patient/CarePlan.read",
    ),
    QuerySpec(
        id="care-teams",
        label="Care Teams",
        resource_type="CareTeam",
        query="CareTeam?status=active",
        scope="patient/CareTeam.read",
    ),
    QuerySpec(id="goals", label="Goals", resource_type="Goal", query="Goal", scope="patient/Goal.read"),
    QuerySpec(
        id="service-requests",
        label="Service Requests",
        resource_type="ServiceRequest",
        query="ServiceRequest",
        scope="patient/ServiceRequest.read",
    ),
    QuerySpec(id="devices", label="Devices", resource_type="Device", query="Device", scope="patient/Device.read"),
    QuerySpec(
        id="questionnaire-responses",
        label="Questionnaire Responses",
        resource_type="QuestionnaireResponse",
        query="QuestionnaireResponse",
        scope="patient/QuestionnaireResponse.read",
    ),
)

USCDI_PROFILE = FetchProfile(name="uscdi", queries=USCDI)
