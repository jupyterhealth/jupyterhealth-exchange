from django.conf import settings
from django.urls import reverse
from rest_framework import serializers

from core.models import EhrBrand, EhrBrandLocation, EhrClientKey, EhrVendor
from core.models.ehr_brand import normalize_scopes


def vendor_jwks_url(vendor_id: int) -> str:
    """The fixed JWK Set URL for a vendor (see core.views.ehr_client_keys)."""
    return settings.SITE_URL + reverse("jwks-ehr-vendor", args=[vendor_id])


def brand_jwks_url(brand_id: int) -> str:
    """The fixed JWK Set URL for a brand that overrides its vendor."""
    return settings.SITE_URL + reverse("jwks-ehr-brand", args=[brand_id])


class EhrClientKeySerializer(serializers.ModelSerializer):
    """A key in a JWK Set, without its private key: that is returned once, by the generate action."""

    has_private_key = serializers.BooleanField(read_only=True)

    class Meta:
        model = EhrClientKey
        fields = ["id", "kid", "alg", "has_private_key", "public_jwk", "created"]
        read_only_fields = fields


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
        fields = [
            "id",
            "name",
            "fhir_base_url",
            "fhir_version",
            "npi_type_2",
            "logo_url",
            "client_type_override",
            "locations",
            "last_updated",
        ]
        read_only_fields = fields


class EhrBrandDetailSerializer(serializers.ModelSerializer):
    """One brand's confidential client settings, for /api/v1/ehr_brands/<id>. Only
    `client_type_override` is writable: null follows the vendor, a value overrides it."""

    vendor_name = serializers.CharField(source="vendor.name", read_only=True)
    vendor_client_type = serializers.CharField(source="vendor.client_type", read_only=True)
    effective_client_type = serializers.CharField(read_only=True)
    jwks_url = serializers.SerializerMethodField()
    client_keys = EhrClientKeySerializer(many=True, read_only=True)

    class Meta:
        model = EhrBrand
        fields = [
            "id",
            "name",
            "vendor",
            "vendor_name",
            "vendor_client_type",
            "fhir_base_url",
            "client_type_override",
            "effective_client_type",
            "jwks_url",
            "client_keys",
            "last_updated",
        ]
        read_only_fields = [f for f in fields if f != "client_type_override"]

    def get_jwks_url(self, brand) -> str:
        return brand_jwks_url(brand.id)


class EhrVendorListSerializer(serializers.ModelSerializer):
    # The vendor list (thousands of brands/locations nested under some vendors) is expensive to
    # serialize and unused by the list table, which only shows name/client id/scopes/sign-in
    # settings -- brands are fetched separately, per vendor, by EhrVendorSerializer on the detail view.
    name = serializers.CharField()
    extra_scopes = ExtraScopesField()
    jwks_url = serializers.SerializerMethodField()

    class Meta:
        model = EhrVendor
        fields = [
            "id",
            "name",
            "ehr_client_id",
            "supported_scopes",
            "skip_type_checklist",
            "extra_scopes",
            "client_type",
            "jwks_url",
            "last_updated",
        ]
        read_only_fields = ["id", "jwks_url", "last_updated"]

    def get_jwks_url(self, vendor) -> str | None:
        return vendor_jwks_url(vendor.id) if vendor.id else None


class EhrVendorSerializer(serializers.ModelSerializer):
    # name is nullable on the model but required when creating a vendor via the API
    name = serializers.CharField()
    extra_scopes = ExtraScopesField()
    brands = EhrBrandSerializer(many=True, read_only=True)
    jwks_url = serializers.SerializerMethodField()
    client_keys = EhrClientKeySerializer(many=True, read_only=True)

    class Meta:
        model = EhrVendor
        fields = [
            "id",
            "name",
            "ehr_client_id",
            "supported_scopes",
            "skip_type_checklist",
            "extra_scopes",
            "client_type",
            "jwks_url",
            "client_keys",
            "brands",
            "last_updated",
        ]
        read_only_fields = ["id", "jwks_url", "client_keys", "brands", "last_updated"]

    def get_jwks_url(self, vendor) -> str | None:
        return vendor_jwks_url(vendor.id) if vendor.id else None
