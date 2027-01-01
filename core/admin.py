from django import forms
from django.contrib import admin
from django.db import transaction

from core.models import (
    ClientDataSource,
    CodeableConcept,
    DataSource,
    DataSourceSupportedScope,
    EhrBrand,
    EhrBrandLocation,
    EhrClientKey,
    EhrVendor,
    FhirAuxResource,
    FhirSource,
    JheClient,
    JheSetting,
    JheUser,
    Observation,
    ObservationIdentifier,
    Organization,
    Patient,
    PatientAccessAuthAttempt,
    PatientAccessConnection,
    PatientAccessJob,
    PatientIdentifier,
    PatientInvitation,
    PatientOrganization,
    Practitioner,
    PractitionerClient,
    PractitionerIdentifier,
    PractitionerOrganization,
    Study,
    StudyClient,
    StudyDataSource,
    StudyPatient,
    StudyPatientScopeConsent,
    StudyScopeRequest,
)


@admin.register(JheUser)
class JheUserAdmin(admin.ModelAdmin):
    list_display = ("email", "first_name", "last_name", "is_staff", "is_active")
    search_fields = ("email", "first_name", "last_name")
    list_filter = ("is_staff", "is_active", "is_superuser")
    # The groups / user_permissions M2M tables were dropped (migration 0011), so the default
    # admin machinery crashes when it touches them. Hide the fields and route every delete path
    # through the model's safe JheUser.delete() (which never references those tables).
    exclude = ("groups", "user_permissions")

    def get_deleted_objects(self, objs, request):
        # Skip Django's collector (it walks the dropped M2M relations and raises
        # ProgrammingError). The cascade is handled by JheUser.delete().
        to_delete = [str(obj) for obj in objs]
        model_count = {JheUser._meta.verbose_name_plural: len(to_delete)}
        return to_delete, model_count, set(), []

    def delete_model(self, request, obj):
        obj.delete()

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            obj.delete()


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "part_of", "id")
    search_fields = ("name",)
    list_filter = ("type",)


class ProfileAdminMixin:
    """Delete the profile's JheUser along with the profile, as the API viewsets do.

    Without this, deleting a Practitioner/Patient here removes only the profile row and
    leaves its JheUser behind with no profile at all -- an account that can still log in,
    holds the email address hostage, and shows up nowhere in the UI.
    """

    def get_deleted_objects(self, objs, request):
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        # Django's collector walks Practitioner/Patient -> dependents; it has no way to know
        # we also drop the (now profile-less) JheUser, so spell that out on the confirmation
        # page instead of surprising the operator.
        users = [user for user in (self._orphaned_user(obj) for obj in objs) if user]
        if users:
            to_delete = list(to_delete) + [f"JHE user: {user.email}" for user in users]
            model_count = dict(model_count)
            model_count[JheUser._meta.verbose_name_plural] = len(users)
        return to_delete, model_count, perms_needed, protected

    @staticmethod
    def _orphaned_user(obj):
        """The JheUser that deleting `obj` would leave with no profile at all (else None)."""
        user = obj.jhe_user
        if user is None or user.is_superuser:
            return None
        # jhe_user is a OneToOne on both profiles, so the only profile that could keep the
        # user alive is one of the other kind.
        other = Patient if isinstance(obj, Practitioner) else Practitioner
        if other.objects.filter(jhe_user_id=user.id).exists():
            return None
        return user

    def delete_model(self, request, obj):
        self._delete_with_user(obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            self._delete_with_user(obj)

    @staticmethod
    def _delete_with_user(obj):
        user = obj.jhe_user
        with transaction.atomic():
            obj.delete()
            if user:
                user.delete_if_unused()


@admin.register(Practitioner)
class PractitionerAdmin(ProfileAdminMixin, admin.ModelAdmin):
    list_display = ("__str__", "email", "id")
    search_fields = ("name_given", "name_family", "jhe_user__email", "identifiers__value")

    @admin.display(description="Email")
    def email(self, obj):
        return obj.jhe_user.email if obj.jhe_user else None


@admin.register(Patient)
class PatientAdmin(ProfileAdminMixin, admin.ModelAdmin):
    list_display = ("__str__", "email", "birth_date", "id")
    search_fields = ("name_given", "name_family", "jhe_user__email", "identifiers__value")

    @admin.display(description="Email")
    def email(self, obj):
        return obj.jhe_user.email if obj.jhe_user else None


@admin.register(CodeableConcept)
class CodeableConceptAdmin(admin.ModelAdmin):
    list_display = ("text", "coding_code", "coding_system", "id")
    search_fields = ("coding_code", "text")


@admin.register(Study)
class StudyAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "id")
    search_fields = ("name",)


@admin.register(DataSource)
class DataSourceAdmin(admin.ModelAdmin):
    list_display = ("name", "type", "id")
    search_fields = ("name",)
    list_filter = ("type",)


@admin.register(Observation)
class ObservationAdmin(admin.ModelAdmin):
    list_display = ("id", "patient_name", "user_id", "scope", "source_name", "status", "ow_key_short", "last_updated")
    search_fields = ("ow_key", "subject_patient__name_family", "subject_patient__name_given")
    list_filter = ("status", "codeable_concept", "data_source")
    raw_id_fields = ("subject_patient", "codeable_concept", "data_source")

    @admin.display(description="Patient")
    def patient_name(self, obj):
        p = obj.subject_patient
        return f"{p.name_family}, {p.name_given}"

    @admin.display(description="User ID")
    def user_id(self, obj):
        # The patient's JHE-generated account id (jheUserId), distinct from the Patient record id.
        return obj.subject_patient.jhe_user_id

    @admin.display(description="Scope")
    def scope(self, obj):
        return obj.codeable_concept.text or obj.codeable_concept.coding_code

    @admin.display(description="Source")
    def source_name(self, obj):
        return obj.data_source.name if obj.data_source else None

    @admin.display(description="OW Key")
    def ow_key_short(self, obj):
        if obj.ow_key:
            return "..." + obj.ow_key[-40:]
        return None


@admin.register(JheClient)
class JheClientAdmin(admin.ModelAdmin):
    list_display = ("application", "invitation_url")
    search_fields = ("application__name",)


@admin.register(PractitionerClient)
class PractitionerClientAdmin(admin.ModelAdmin):
    list_display = ("id", "practitioner", "application", "label")
    search_fields = ("label", "application__name", "practitioner__name_family", "practitioner__name_given")
    raw_id_fields = ("application", "practitioner")


@admin.register(JheSetting)
class JheSettingAdmin(admin.ModelAdmin):
    list_display = ("key", "value_type", "last_updated")
    search_fields = ("key",)
    list_filter = ("value_type",)


# FHIR-native resources (auxiliary store + the patient-registered source records). These are the
# records we create/inspect remotely instead of asking the operator to run a SQL script.
@admin.register(FhirSource)
class FhirSourceAdmin(admin.ModelAdmin):
    list_display = ("id", "label", "patient", "data_source", "ehr_brand_location", "last_updated")
    search_fields = ("label", "patient__name_family", "patient__name_given")
    raw_id_fields = ("patient", "data_source", "ehr_brand_location")


@admin.register(FhirAuxResource)
class FhirAuxResourceAdmin(admin.ModelAdmin):
    list_display = ("id", "resource_type", "fhir_resource_id", "patient_fhir_id", "fhir_source", "last_updated")
    search_fields = ("resource_type", "fhir_resource_id", "patient_fhir_id")
    list_filter = ("resource_type",)
    raw_id_fields = ("fhir_source",)


@admin.register(PatientIdentifier)
class PatientIdentifierAdmin(admin.ModelAdmin):
    list_display = ("id", "patient", "system", "value")
    search_fields = ("system", "value", "patient__name_family", "patient__name_given")
    raw_id_fields = ("patient",)


@admin.register(PractitionerIdentifier)
class PractitionerIdentifierAdmin(admin.ModelAdmin):
    list_display = ("id", "practitioner", "system", "value")
    search_fields = ("system", "value", "practitioner__name_family", "practitioner__name_given")
    raw_id_fields = ("practitioner",)


@admin.register(PatientOrganization)
class PatientOrganizationAdmin(admin.ModelAdmin):
    list_display = ("id", "patient", "organization")
    search_fields = ("patient__name_family", "patient__name_given", "organization__name")
    raw_id_fields = ("patient", "organization")


@admin.register(PatientInvitation)
class PatientInvitationAdmin(admin.ModelAdmin):
    list_display = ("id", "patient", "client", "status", "last_updated")
    search_fields = ("patient__name_family", "patient__name_given")
    list_filter = ("status",)
    raw_id_fields = ("patient", "client")


@admin.register(ObservationIdentifier)
class ObservationIdentifierAdmin(admin.ModelAdmin):
    list_display = ("id", "observation", "system", "value")
    search_fields = ("system", "value")
    raw_id_fields = ("observation",)


@admin.register(PractitionerOrganization)
class PractitionerOrganizationAdmin(admin.ModelAdmin):
    list_display = ("id", "practitioner", "organization", "role")
    search_fields = ("practitioner__name_family", "practitioner__name_given", "organization__name")
    list_filter = ("role",)
    raw_id_fields = ("practitioner", "organization")


@admin.register(StudyPatient)
class StudyPatientAdmin(admin.ModelAdmin):
    list_display = ("id", "study", "patient")
    search_fields = ("study__name", "patient__name_family", "patient__name_given")
    raw_id_fields = ("study", "patient")


@admin.register(StudyPatientScopeConsent)
class StudyPatientScopeConsentAdmin(admin.ModelAdmin):
    list_display = ("id", "study_patient", "scope_code", "scope_actions", "consented", "consented_time")
    list_filter = ("consented",)
    raw_id_fields = ("study_patient", "scope_code")


@admin.register(StudyScopeRequest)
class StudyScopeRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "study", "scope_code", "scope_actions")
    search_fields = ("study__name",)
    raw_id_fields = ("study", "scope_code")


@admin.register(StudyDataSource)
class StudyDataSourceAdmin(admin.ModelAdmin):
    list_display = ("id", "study", "data_source")
    search_fields = ("study__name", "data_source__name")
    raw_id_fields = ("study", "data_source")


@admin.register(StudyClient)
class StudyClientAdmin(admin.ModelAdmin):
    list_display = ("id", "study", "client")
    search_fields = ("study__name",)
    raw_id_fields = ("study", "client")


@admin.register(DataSourceSupportedScope)
class DataSourceSupportedScopeAdmin(admin.ModelAdmin):
    list_display = ("id", "data_source", "scope_code")
    search_fields = ("data_source__name",)
    raw_id_fields = ("data_source", "scope_code")


@admin.register(ClientDataSource)
class ClientDataSourceAdmin(admin.ModelAdmin):
    list_display = ("id", "client", "data_source")
    search_fields = ("data_source__name",)
    raw_id_fields = ("client", "data_source")


class EhrVendorAdminForm(forms.ModelForm):
    class Meta:
        model = EhrVendor
        fields = "__all__"

    def clean_query_overrides(self):
        from core.patient_access.vendor_rows import query_override_errors

        value = self.cleaned_data["query_overrides"]
        if errors := query_override_errors(value):
            raise forms.ValidationError(errors)
        return value


@admin.register(EhrVendor)
class EhrVendorAdmin(admin.ModelAdmin):
    form = EhrVendorAdminForm
    list_display = (
        "name",
        "ehr_client_id",
        "skip_type_checklist",
        "extra_scopes",
        "scope_version",
        "client_type",
        "id",
    )
    search_fields = ("name",)


@admin.register(EhrClientKey)
class EhrClientKeyAdmin(admin.ModelAdmin):
    """Read-only: keys are generated, imported and removed on the EHRs admin page. The encrypted
    private key is never shown here."""

    list_display = ("kid", "alg", "vendor", "brand", "has_private_key", "created")
    list_filter = ("alg",)
    search_fields = ("kid", "vendor__name", "brand__name")
    exclude = ("private_key_encrypted",)
    readonly_fields = ("vendor", "brand", "kid", "alg", "public_jwk", "has_private_key", "created")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(boolean=True, description="Private key held")
    def has_private_key(self, obj):
        return obj.has_private_key


@admin.register(EhrBrand)
class EhrBrandAdmin(admin.ModelAdmin):
    list_display = ("name", "vendor", "fhir_base_url", "client_type_override", "npi_type_2", "id")
    search_fields = ("name", "fhir_base_url", "npi_type_2")
    list_filter = ("vendor",)
    raw_id_fields = ("vendor",)


@admin.register(EhrBrandLocation)
class EhrBrandLocationAdmin(admin.ModelAdmin):
    list_display = ("name", "brand", "city", "state", "postal_code", "id")
    search_fields = ("name", "city", "state", "postal_code", "brand__name")
    list_filter = ("state",)
    raw_id_fields = ("brand",)


# --- USCDI Patient Access: read-only pages, so an operator can see a pull's state and failures
# without the database. A pull is read through the engine's job model and shown as chosen fields,
# never as its raw JSON: while it runs, the row's body holds the hospital's patient id and the
# list of documents, which no page shows. A running pull cannot be deleted from its own page or
# list (its worker would lose it mid-pull); deleting its patient is not held up by it. A sign-in
# attempt's page has nothing secret to show: the table keeps the OAuth state's hash, not the state.


class _PatientAccessReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


def _pull(row):
    """The row as the engine's job, or None when the row no longer loads."""
    from pydantic import ValidationError

    from core.patient_access.stores import OrmJobStore

    try:
        return OrmJobStore.view(row)
    except ValidationError:
        return None


@admin.register(PatientAccessJob)
class PatientAccessJobAdmin(_PatientAccessReadOnly):
    list_display = ("id", "status", "failure_cause", "patient", "brand", "deliveries", "created_at", "finished_at")
    list_filter = ("status", "failure_cause")
    search_fields = ("id", "patient__id")
    # The page's fields, named one by one: `body` and `credentials_enc` are never among them.
    fields = (
        "id",
        "status",
        "patient",
        "brand",
        "fhir_source",
        "data_source",
        "deliveries",
        "failure_cause",
        "failure",
        "counts",
        "timings",
        "created_at",
        "updated_at",
        "finished_at",
        "retry_at",
        "lease_owner",
        "lease_expires_at",
        "crashes",
    )
    readonly_fields = ("brand", "deliveries", "failure", "counts", "timings", "updated_at")

    def get_deleted_objects(self, objs, request):
        """Deleting pulls themselves, from a pull's page or the list's bulk action: refused for
        one that is still running, as a protected object. A cascade does not come through here
        (a patient's deletion is collected by the patient's admin), so a running pull never
        blocks deleting its patient; its worker stops when the row is gone."""
        from patient_access.core.models import JobStatus

        deleted, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        running = [f"{obj}: still running" for obj in objs if not JobStatus(obj.status).terminal]
        return deleted, counts, perms_needed, [*protected, *running]

    @admin.display(description="health system")
    def brand(self, obj):
        job = _pull(obj)
        return job.source.brand_name if job else ""

    @admin.display(description="deliveries")
    def deliveries(self, obj):
        job = _pull(obj)
        return ", ".join(f"{d.backend.value}: {d.status.value} ({d.attempts})" for d in job.deliveries) if job else ""

    @admin.display(description="failure")
    def failure(self, obj):
        job = _pull(obj)
        if job is None:
            return "(the row could not be read as a pull)"
        if job.failure is None:
            return ""
        return f"{job.failure} [{job.failure_kind.value}]" if job.failure_kind else job.failure

    @admin.display(description="counts")
    def counts(self, obj):
        """Per record type, and the documents as totals: never a record's or a document's id."""
        job = _pull(obj)
        if job is None:
            return ""
        types = [f"{o.label}: {o.count} ({o.status.value})" for o in job.outcomes]
        documents = job.documents
        stored = documents.summary.stored if documents.summary else len(documents.stored)
        size = documents.summary.bytes if documents.summary else documents.bytes
        return "; ".join([*types, f"documents: {stored} stored, {size} bytes ({documents.status.value})"])

    @admin.display(description="timings")
    def timings(self, obj):
        job = _pull(obj)
        if job is None:
            return ""
        fetch = sum(o.seconds for o in job.outcomes) + job.documents.seconds
        return f"{job.runs} run(s); fetch {fetch:.0f} s"


@admin.register(PatientAccessAuthAttempt)
class PatientAccessAuthAttemptAdmin(_PatientAccessReadOnly):
    list_display = ("id", "patient", "created_at", "expires_at", "used_at")
    search_fields = ("patient__id",)
    fields = ("patient", "created_at", "expires_at", "used_at")
    readonly_fields = ("created_at",)


@admin.register(PatientAccessConnection)
class PatientAccessConnectionAdmin(_PatientAccessReadOnly):
    """A kept refresh token's record. Not deletable here: deleting the row would drop the token
    without revoking it at the hospital; a connection ends through consent, the patient's
    deletion, or the hospital refusing the token, and the sweep revokes it."""

    list_display = ("id", "status", "patient_id", "brand", "retries", "next_retry_at", "created_at", "ended_at")
    list_filter = ("status",)
    search_fields = ("id", "patient_id")
    # The page's fields, named one by one: `body` and `refresh_token_enc` are never among them.
    fields = (
        "id",
        "status",
        "patient_id",
        "brand",
        "retries",
        "next_retry_at",
        "last_job_id",
        "ended_reason",
        "created_at",
        "updated_at",
        "ended_at",
    )
    readonly_fields = ("brand", "updated_at")

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="health system")
    def brand(self, obj):
        source = obj.body.get("source") if isinstance(obj.body, dict) else None
        return source.get("brand_name", "") if isinstance(source, dict) else ""
