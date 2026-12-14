import logging

from django.db.models import Prefetch, ProtectedError
from rest_framework.exceptions import ValidationError
from rest_framework.mixins import RetrieveModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet, ModelViewSet

from core.models import EhrBrand, EhrBrandLocation, EhrVendor
from core.pagination import CustomPageNumberPagination
from core.permissions import IsSuperUser
from core.serializers import EhrBrandDetailSerializer, EhrVendorListSerializer, EhrVendorSerializer

from .ehr_client_keys import ClientKeyActions

logger = logging.getLogger(__name__)


class EhrBrandViewSet(ClientKeyActions, RetrieveModelMixin, UpdateModelMixin, GenericViewSet):
    """One brand's confidential client settings: its client type override and its own JWK Set.
    No list (Epic alone has thousands of brands; the vendor detail lists them) and no create or
    delete (brands come from import_ehr_brands). Only `client_type_override` is writable."""

    serializer_class = EhrBrandDetailSerializer
    queryset = EhrBrand.objects.select_related("vendor").prefetch_related("client_keys")
    permission_classes = [IsAuthenticated, IsSuperUser]
    client_key_owner = "brand"


class EhrVendorViewSet(ClientKeyActions, ModelViewSet):
    serializer_class = EhrVendorSerializer
    client_key_owner = "vendor"
    queryset = EhrVendor.objects.all().order_by("name")
    permission_classes = [IsAuthenticated, IsSuperUser]
    pagination_class = CustomPageNumberPagination

    def get_serializer_class(self):
        # The list view's table never shows brands/locations, and a vendor can have thousands of
        # them (the real Epic import), so list skips that nested serialization entirely; only a
        # single vendor's detail view (retrieve) needs it.
        if self.action == "list":
            return EhrVendorListSerializer
        return EhrVendorSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "retrieve":
            # Ordered by name because the detail page lists each brand with its locations beneath it.
            queryset = queryset.prefetch_related(
                "client_keys",
                Prefetch("brands", queryset=EhrBrand.objects.order_by("name", "id")),
                Prefetch("brands__locations", queryset=EhrBrandLocation.objects.order_by("name", "id")),
            )
        return queryset

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            raise ValidationError("Cannot delete a vendor that still has EHR brands under it.")
