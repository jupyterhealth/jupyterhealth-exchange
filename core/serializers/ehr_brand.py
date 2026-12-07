from rest_framework import serializers

from core.models import EhrBrand, EhrBrandLocation, EhrVendor
from core.models.ehr_brand import normalize_scopes


class ExtraScopesField(serializers.CharField):
    """``EhrVendor.extra_scopes`` as the row stores it: whatever separated the scopes on the way in
    (the admin page's text box, an API client), one space separates them in the column."""

    def __init__(self, **kwargs):
        super().__init__(allow_blank=True, required=False, **kwargs)

    def to_internal_value(self, data):
        return normalize_scopes(super().to_internal_value(data))


class EhrBrandLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = EhrBrandLocation
        fields = ["id", "name", "address_text", "city", "state", "postal_code", "country"]


class EhrBrandSerializer(serializers.ModelSerializer):
    # Read-only: EhrBrand/EhrBrandLocation are managed by manage.py import_ehr_brands and the
    # plain Django admin, not the EHRs admin page -- only EhrVendor is editable there.
    locations = EhrBrandLocationSerializer(many=True, read_only=True)

    class Meta:
        model = EhrBrand
        fields = ["id", "name", "fhir_base_url", "fhir_version", "npi_type_2", "logo_url", "locations", "last_updated"]
        read_only_fields = fields


class EhrVendorListSerializer(serializers.ModelSerializer):
    # The vendor list (thousands of brands/locations nested under some vendors) is expensive to
    # serialize and unused by the list table, which only shows name/client id/scopes/sign-in
    # settings -- brands are fetched separately, per vendor, by EhrVendorSerializer on the detail view.
    name = serializers.CharField()
    extra_scopes = ExtraScopesField()

    class Meta:
        model = EhrVendor
        fields = [
            "id",
            "name",
            "ehr_client_id",
            "supported_scopes",
            "skip_type_checklist",
            "extra_scopes",
            "last_updated",
        ]
        read_only_fields = ["id", "last_updated"]


class EhrVendorSerializer(serializers.ModelSerializer):
    # name is nullable on the model but required when creating a vendor via the API
    name = serializers.CharField()
    extra_scopes = ExtraScopesField()
    brands = EhrBrandSerializer(many=True, read_only=True)

    class Meta:
        model = EhrVendor
        fields = [
            "id",
            "name",
            "ehr_client_id",
            "supported_scopes",
            "skip_type_checklist",
            "extra_scopes",
            "brands",
            "last_updated",
        ]
        read_only_fields = ["id", "brands", "last_updated"]
