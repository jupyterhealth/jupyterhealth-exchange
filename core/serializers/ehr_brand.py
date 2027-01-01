from urllib.parse import urlsplit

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


class FhirBaseUrlField(serializers.CharField):
    """A brand's FHIR base URL, the SMART `iss` a patient is sent to: an absolute http(s) URL,
    kept as given (trimmed), as import_ehr_brands keeps the bundle's."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data).strip()
        parts = urlsplit(value)
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise serializers.ValidationError("Enter an absolute https:// URL.")
        return value


class EhrBrandLocationSerializer(serializers.ModelSerializer):
    """A location as its brand's detail lists it."""

    class Meta:
        model = EhrBrandLocation
        fields = ["id", "name", "address_text", "city", "state", "postal_code", "country"]


class EhrBrandLocationDetailSerializer(serializers.ModelSerializer):
    """One location, for /api/v1/ehr_brand_locations/<id>. Its brand is set when it is created
    and cannot change; `vendor` is for the admin page's way back."""

    brand_name = serializers.CharField(source="brand.name", read_only=True)
    vendor = serializers.IntegerField(source="brand.vendor_id", read_only=True)

    class Meta:
        model = EhrBrandLocation
        fields = [
            "id",
            "brand",
            "brand_name",
            "vendor",
            "name",
            "address_text",
            "city",
            "state",
            "postal_code",
            "country",
            "last_updated",
        ]
        read_only_fields = ["id", "brand_name", "vendor", "last_updated"]

    def validate_brand(self, brand):
        if self.instance is not None and brand != self.instance.brand:
            raise serializers.ValidationError("A location cannot move to another brand.")
        return brand


class EhrBrandSerializer(serializers.ModelSerializer):
    # Read-only, as the vendor's detail lists its brands: a brand is edited at /api/v1/ehr_brands.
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
    """One brand, for /api/v1/ehr_brands/<id>: its own fields, its confidential client override
    (null follows the vendor, a value overrides it), its keys and its locations. Its vendor is set
    when it is created and cannot change."""

    name = serializers.CharField()
    fhir_base_url = FhirBaseUrlField()
    vendor_name = serializers.CharField(source="vendor.name", read_only=True)
    vendor_client_type = serializers.CharField(source="vendor.client_type", read_only=True)
    effective_client_type = serializers.CharField(read_only=True)
    jwks_url = serializers.SerializerMethodField()
    client_keys = EhrClientKeySerializer(many=True, read_only=True)
    locations = EhrBrandLocationSerializer(many=True, read_only=True)

    class Meta:
        model = EhrBrand
        fields = [
            "id",
            "name",
            "vendor",
            "vendor_name",
            "vendor_client_type",
            "fhir_base_url",
            "fhir_version",
            "npi_type_2",
            "client_type_override",
            "effective_client_type",
            "jwks_url",
            "client_keys",
            "locations",
            "last_updated",
        ]
        read_only_fields = [
            "id",
            "vendor_name",
            "vendor_client_type",
            "effective_client_type",
            "jwks_url",
            "client_keys",
            "locations",
            "last_updated",
        ]

    def validate_vendor(self, vendor):
        if self.instance is not None and vendor != self.instance.vendor:
            raise serializers.ValidationError("A brand cannot move to another vendor.")
        return vendor

    def validate_fhir_base_url(self, url):
        """Unique, with or without a trailing slash: imported brands keep the bundle's spelling
        (often `.../R4/`), and the same server typed as `.../R4` is the same brand (import_ehr_brands
        matches base URLs the same way)."""
        bare = url.rstrip("/")
        taken = EhrBrand.objects.filter(fhir_base_url__in=[bare, f"{bare}/"])
        if self.instance is not None:
            taken = taken.exclude(id=self.instance.id)
        if taken.exists():
            raise serializers.ValidationError("Another brand already has this FHIR base URL.")
        return url

    def get_jwks_url(self, brand) -> str | None:
        return brand_jwks_url(brand.id) if brand.id else None


class EhrVendorSettingsMixin:
    """The check on the USCDI Patient Access query overrides (imported here, not at import time, so
    loading the serializers does not need the patient_access engine)."""

    def validate_query_overrides(self, value):
        from core.patient_access.vendor_rows import query_override_errors

        if errors := query_override_errors(value):
            raise serializers.ValidationError(errors)
        return value


class EhrVendorListSerializer(EhrVendorSettingsMixin, serializers.ModelSerializer):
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
            "scope_version",
            "query_overrides",
            "client_type",
            "jwks_url",
            "last_updated",
        ]
        read_only_fields = ["id", "jwks_url", "last_updated"]

    def get_jwks_url(self, vendor) -> str | None:
        return vendor_jwks_url(vendor.id) if vendor.id else None


class EhrVendorSerializer(EhrVendorSettingsMixin, serializers.ModelSerializer):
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
            "scope_version",
            "query_overrides",
            "client_type",
            "jwks_url",
            "client_keys",
            "brands",
            "last_updated",
        ]
        read_only_fields = ["id", "jwks_url", "client_keys", "brands", "last_updated"]

    def get_jwks_url(self, vendor) -> str | None:
        return vendor_jwks_url(vendor.id) if vendor.id else None
