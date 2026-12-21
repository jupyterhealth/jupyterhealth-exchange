from __future__ import annotations

from django.db import models
from pydantic import BaseModel, ConfigDict, field_validator


def normalize_scopes(text: str) -> str:
    """Scopes as the row stores them: space-separated, each once, in the order given, whatever
    separated them going in (spaces, commas, newlines). The one spelling every reader splits."""
    return " ".join(dict.fromkeys(text.replace(",", " ").split()))


class SignInSettings(BaseModel):
    """How a vendor's sign-in differs from the plain SMART flow: the two columns on ``EhrVendor``."""

    model_config = ConfigDict(frozen=True)

    skip_type_checklist: bool = False
    extra_scopes: str = ""

    @field_validator("extra_scopes")
    @classmethod
    def _normalized(cls, value: str) -> str:
        return normalize_scopes(value)


class EhrVendor(models.Model):
    """
    An EHR vendor (e.g. Epic). JHE's OAuth client registration and supported scopes are
    per-vendor, not per-brand: a single vendor app registration (e.g. Epic App Orchard)
    works across every brand (hospital/health system) running that vendor's EHR, discovered
    per-brand via the SMART `iss` -- see EhrBrand.
    """

    # Non-resource plumbing scopes every connection needs regardless of which data types the
    # patient agrees to share; always requested, with the vendor row's extra_scopes, in addition
    # to whichever of SUPPORTED_SCOPES the patient picks in the "choose what to share" step.
    BASE_SCOPES = "openid fhirUser launch/patient"

    # The vendor row names code refers to. The only place runtime code spells them; migration
    # 0053 repeats them, as a migration must.
    EPIC_SANDBOX = "Epic Sandbox"
    EPIC_PRODUCTION = "Epic Production"
    ORACLE_HEALTH_SANDBOX = "Oracle Health Sandbox"
    ORACLE_HEALTH_PRODUCTION = "Oracle Health Production"

    # Epic's own authorization screen asks the patient which record types to share and ignores
    # a narrower request, and `profile` is the sign-in scope JHE has always sent Epic.
    EPIC_DEFAULTS = SignInSettings(skip_type_checklist=True, extra_scopes="profile")
    # Oracle Health (Cerner Millennium) serves a document's content only to a token that also
    # carries patient/Binary.read.
    ORACLE_HEALTH_DEFAULTS = SignInSettings(extra_scopes="patient/Binary.read")
    # The sign-in settings a row gets when `import_ehr_brands` creates it, by the row's name;
    # migration 0053 set the same on rows that already existed. Defaults only: an operator's
    # edits on the EHRs admin page always win. This is for a deviation every deployment of that
    # vendor shares; anything particular to one deployment is set on its row instead, so keep
    # this list short. A row under any other name starts with none.
    DEFAULTS_BY_NAME = {
        EPIC_SANDBOX: EPIC_DEFAULTS,
        EPIC_PRODUCTION: EPIC_DEFAULTS,
        ORACLE_HEALTH_SANDBOX: ORACLE_HEALTH_DEFAULTS,
        ORACLE_HEALTH_PRODUCTION: ORACLE_HEALTH_DEFAULTS,
    }

    @classmethod
    def defaults_for(cls, name: str) -> SignInSettings:
        """The sign-in settings a new row named ``name`` starts with (see DEFAULTS_BY_NAME)."""
        return cls.DEFAULTS_BY_NAME.get(name, SignInSettings())

    # patient/<resource>.read scope -> friendly label, for the "choose what to
    # share" checklist (EhrVendor.supported_scopes is a space-delimited subset
    # of these keys). Keep in sync with EHR_PATIENT_PORTAL_PULLS in
    # client-ehr-patient-portal.js, which drives the actual per-type pulls.
    SUPPORTED_SCOPES = {
        "patient/Patient.read": "Demographics",
        "patient/Condition.read": "Conditions",
        "patient/MedicationRequest.read": "Medications",
        "patient/MedicationDispense.read": "Medication Dispenses",
        "patient/AllergyIntolerance.read": "Allergies",
        "patient/Immunization.read": "Immunizations",
        "patient/Procedure.read": "Procedures",
        "patient/Observation.read": "Labs & Vital Signs",
        "patient/DiagnosticReport.read": "Diagnostic Reports",
        "patient/DocumentReference.read": "Documents",
        "patient/Encounter.read": "Encounters",
        "patient/CarePlan.read": "Care Plans",
        "patient/CareTeam.read": "Care Teams",
        "patient/Goal.read": "Goals",
        "patient/ServiceRequest.read": "Service Requests",
        "patient/Device.read": "Devices",
        "patient/QuestionnaireResponse.read": "Questionnaire Responses",
    }

    name = models.CharField(unique=True)
    ehr_client_id = models.CharField(null=True, blank=True)
    supported_scopes = models.TextField(null=True, blank=True)
    skip_type_checklist = models.BooleanField(
        default=False,
        help_text="The EHR's own authorization screen asks the patient which record types to share, so the "
        "server-side pull skips JHE's checklist and requests every supported scope (Epic). The EHR Patient "
        "Portal shows its checklist regardless.",
    )
    extra_scopes = models.TextField(
        blank=True,
        default="",
        help_text="Scopes requested in addition to openid fhirUser launch/patient, for an EHR whose sign-in or "
        "records need more (Epic: profile; Oracle Health: patient/Binary.read). Stored space-separated.",
    )
    last_updated = models.DateTimeField(auto_now=True)

    @property
    def sign_in_settings(self) -> SignInSettings:
        return SignInSettings(skip_type_checklist=self.skip_type_checklist, extra_scopes=self.extra_scopes)

    def __str__(self):
        return self.name or f"EhrVendor {self.pk}"


class EhrBrand(models.Model):
    """
    A patient-recognizable EHR organization/brand (SMART App Launch 2.2
    "user-access brand"). fhir_base_url is the SMART `iss` the patient is sent to; the
    authorize/token endpoints are discovered from it via
    `{fhir_base_url}/.well-known/smart-configuration`. The OAuth client id and supported
    scopes used to connect live on `vendor`, not here -- see EhrVendor.
    """

    name = models.CharField()
    vendor = models.ForeignKey(EhrVendor, on_delete=models.PROTECT, related_name="brands")
    fhir_base_url = models.TextField(unique=True)
    fhir_version = models.CharField(null=True, blank=True)
    npi_type_2 = models.CharField(null=True, blank=True)
    logo_url = models.TextField(null=True, blank=True)  # reserved; Epic brands file has no logo
    last_updated = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name or f"EhrBrand {self.pk}"


class EhrBrandLocation(models.Model):
    """
    A physical care facility under a brand -- the row a patient searches and
    picks. All locations of a brand share the brand's fhir_base_url.
    """

    brand = models.ForeignKey(EhrBrand, on_delete=models.CASCADE, related_name="locations")
    name = models.CharField()
    address_text = models.TextField(blank=True, default="")
    city = models.CharField(null=True, blank=True)
    state = models.CharField(null=True, blank=True)
    postal_code = models.CharField(null=True, blank=True)
    country = models.CharField(null=True, blank=True)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["state"]),
            models.Index(fields=["postal_code"]),
            models.Index(fields=["name"]),
        ]

    def __str__(self):
        return self.name or f"EhrBrandLocation {self.pk}"
