from __future__ import annotations

from typing import Any

from django.db import models
from pydantic import BaseModel, ConfigDict, field_validator


def normalize_scopes(text: str) -> str:
    """Scopes as the row stores them: space-separated, each once, in the order given, whatever
    separated them going in (spaces, commas, newlines). The one spelling every reader splits."""
    return " ".join(dict.fromkeys(text.replace(",", " ").split()))


class SignInSettings(BaseModel):
    """How a vendor's sign-in and pull differ from the plain SMART flow and the engine's query table:
    the USCDI Patient Access columns on ``EhrVendor``."""

    model_config = ConfigDict(frozen=True)

    skip_type_checklist: bool = False
    extra_scopes: str = ""
    scope_version: str = "v1"
    # [{"row": <query-table row id>, "query": <search>}], as the row stores it (checked by
    # core.patient_access.vendor_rows when the API or the Django admin saves it).
    query_overrides: list[Any] = []

    @field_validator("extra_scopes")
    @classmethod
    def _normalized(cls, value: str) -> str:
        return normalize_scopes(value)


# How JHE authenticates at an EHR's token endpoint. Confidential means SMART's
# client-confidential-asymmetric: private_key_jwt assertions, checked against the JWK Set JHE
# serves for the vendor (or for a brand that overrides it). Client secrets are not offered.
CLIENT_TYPE_PUBLIC = "public"
CLIENT_TYPE_CONFIDENTIAL = "confidential"
CLIENT_TYPES = [
    (CLIENT_TYPE_PUBLIC, "Public client"),
    (CLIENT_TYPE_CONFIDENTIAL, "Confidential client (JWKS)"),
]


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

    # The vendor row names code refers to. The only place runtime code spells them; migrations
    # 0053 and 0059 repeat them, as migrations must.
    EPIC_SANDBOX = "Epic Sandbox"
    EPIC_PRODUCTION = "Epic Production"
    ORACLE_HEALTH_SANDBOX = "Oracle Health Sandbox"
    ORACLE_HEALTH_PRODUCTION = "Oracle Health Production"
    SMART_SANDBOX = "SMART Sandbox"  # the SMART Health IT sandbox, for development

    # Epic's own authorization screen asks the patient which record types to share and ignores
    # a narrower request, and `profile` is the sign-in scope JHE has always sent Epic.
    EPIC_DEFAULTS = SignInSettings(skip_type_checklist=True, extra_scopes="profile")
    # Oracle Health (Cerner Millennium) serves a document's content only to a token that also
    # carries patient/Binary.read.
    ORACLE_HEALTH_DEFAULTS = SignInSettings(extra_scopes="patient/Binary.read")
    # The SMART reference server leaves DocumentReference.category empty, so the Documents row's
    # clinical-note filter would hide every note there.
    SMART_SANDBOX_DEFAULTS = SignInSettings(query_overrides=[{"row": "documents", "query": "DocumentReference"}])
    # The settings a row gets when `import_ehr_brands` creates it, by the row's name; migrations
    # 0053 and 0059 set the same on rows that already existed. Defaults only: an operator's
    # edits on the EHRs admin page always win. This is for a deviation every deployment of that
    # vendor shares; anything particular to one deployment is set on its row instead, so keep
    # this list short. A row under any other name starts with none.
    DEFAULTS_BY_NAME = {
        EPIC_SANDBOX: EPIC_DEFAULTS,
        EPIC_PRODUCTION: EPIC_DEFAULTS,
        ORACLE_HEALTH_SANDBOX: ORACLE_HEALTH_DEFAULTS,
        ORACLE_HEALTH_PRODUCTION: ORACLE_HEALTH_DEFAULTS,
        SMART_SANDBOX: SMART_SANDBOX_DEFAULTS,
    }

    @classmethod
    def defaults_for(cls, name: str) -> SignInSettings:
        """The sign-in settings a new row named ``name`` starts with (see DEFAULTS_BY_NAME)."""
        return cls.DEFAULTS_BY_NAME.get(name, SignInSettings()).model_copy(deep=True)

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
    # The engine's ScopeVersion values, spelled out so defining the model does not import it.
    SCOPE_VERSIONS = [("v1", "v1 (patient/X.read)"), ("v2", "v2 (patient/X.rs)")]
    scope_version = models.CharField(
        max_length=2,
        choices=SCOPE_VERSIONS,
        default="v1",
        help_text="The SMART App Launch version the EHR's scopes are spelled in.",
    )
    # Checked by the EHRs API and the Django admin form (core.patient_access.vendor_rows), not by
    # the model, so defining the model does not import the patient_access engine.
    query_overrides = models.JSONField(
        blank=True,
        default=list,
        help_text="Replacement searches for rows of the query table, for an EHR that answers a row "
        'differently: a list of {"row": <row id>, "query": <search relative to the FHIR base>}.',
    )
    client_type = models.CharField(
        max_length=16,
        choices=CLIENT_TYPES,
        default=CLIENT_TYPE_PUBLIC,
        help_text="How JHE authenticates at the EHR's token endpoint. Confidential uses the vendor's JWK Set; "
        "a brand can override it.",
    )
    last_updated = models.DateTimeField(auto_now=True)

    @property
    def sign_in_settings(self) -> SignInSettings:
        return SignInSettings(
            skip_type_checklist=self.skip_type_checklist,
            extra_scopes=self.extra_scopes,
            scope_version=self.scope_version,
            query_overrides=self.query_overrides if isinstance(self.query_overrides, list) else [],
        )

    def __str__(self):
        return self.name or f"EhrVendor {self.pk}"

    def query_override_map(self) -> dict[str, str]:
        """`query_overrides` as row id -> search, what the engine takes. An entry that is not a
        {row, query} pair of strings is left out; the engine drops a search it refuses."""
        items = self.query_overrides if isinstance(self.query_overrides, list) else []
        return {
            o["row"]: o["query"]
            for o in items
            if isinstance(o, dict) and isinstance(o.get("row"), str) and isinstance(o.get("query"), str)
        }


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
    # Null: the vendor's client type and JWK Set apply. Set: this brand's own, for an organization
    # whose registration differs from the vendor's (an Epic customer that does not use the app-level
    # JWK Set URL). A confidential override uses the brand's own keys, never the vendor's.
    client_type_override = models.CharField(
        max_length=16,
        choices=CLIENT_TYPES,
        null=True,
        blank=True,
        help_text="Empty: use the vendor's client type. Confidential: this brand's own JWK Set.",
    )
    last_updated = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name or f"EhrBrand {self.pk}"

    @property
    def effective_client_type(self) -> str:
        return self.client_type_override or self.vendor.client_type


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


class EhrClientKey(models.Model):
    """
    One key in the JWK Set JHE publishes for a vendor or for a brand that overrides its vendor:
    exactly one of `vendor` and `brand` is set. `public_jwk` is what the JWK Set serves (public
    members only). `private_key_encrypted` is the PEM private key under the PATIENT_ACCESS
    encryption keys, set for a key JHE generated and empty for one an admin imported from a JWK Set
    whose private key is held elsewhere. The private key is never served back by any API: it is
    shown once, in the response to the request that generated it.
    """

    ALGORITHMS = [("RS384", "RS384 (RSA)"), ("ES384", "ES384 (EC P-384)")]

    vendor = models.ForeignKey(EhrVendor, null=True, blank=True, on_delete=models.CASCADE, related_name="client_keys")
    brand = models.ForeignKey(EhrBrand, null=True, blank=True, on_delete=models.CASCADE, related_name="client_keys")
    kid = models.CharField(max_length=255)
    alg = models.CharField(max_length=8, choices=ALGORITHMS)
    public_jwk = models.JSONField()
    private_key_encrypted = models.TextField(blank=True, default="")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(vendor__isnull=False, brand__isnull=True))
                | (models.Q(vendor__isnull=True, brand__isnull=False)),
                name="ehrclientkey_one_owner",
            ),
            models.UniqueConstraint(fields=["vendor", "kid"], name="ehrclientkey_vendor_kid"),
            models.UniqueConstraint(fields=["brand", "kid"], name="ehrclientkey_brand_kid"),
        ]

    def __str__(self):
        return f"{self.kid} ({self.alg})"

    @property
    def has_private_key(self) -> bool:
        return bool(self.private_key_encrypted)
