import logging

from django.db.models import Prefetch, ProtectedError
from rest_framework.exceptions import ValidationError
from rest_framework.mixins import CreateModelMixin, DestroyModelMixin, RetrieveModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet, ModelViewSet

from core.models import EhrBrand, EhrBrandLocation, EhrVendor
from core.pagination import CustomPageNumberPagination
from core.permissions import IsSuperUser
from core.serializers import (
    EhrBrandDetailSerializer,
    EhrBrandLocationDetailSerializer,
    EhrVendorListSerializer,
    EhrVendorSerializer,
)

from .ehr_client_keys import ClientKeyActions

logger = logging.getLogger(__name__)


class EhrBrandViewSet(
    ClientKeyActions, CreateModelMixin, RetrieveModelMixin, UpdateModelMixin, DestroyModelMixin, GenericViewSet
):
    """One brand: create (under a vendor), read with its locations, update (its own fields and its
    confidential client override), delete (with its locations and its own keys), and its JWK Set.
    No list: Epic alone has thousands of brands, and the vendor detail lists its own. Most brands
    come from import_ehr_brands; this is for one the import does not cover, or a correction."""

    serializer_class = EhrBrandDetailSerializer
    queryset = EhrBrand.objects.select_related("vendor").prefetch_related(
        "client_keys", Prefetch("locations", queryset=EhrBrandLocation.objects.order_by("name", "id"))
    )
    permission_classes = [IsAuthenticated, IsSuperUser]
    client_key_owner = "brand"


class EhrBrandLocationViewSet(
    CreateModelMixin, RetrieveModelMixin, UpdateModelMixin, DestroyModelMixin, GenericViewSet
):
    """One location (the facility a patient picks): create (under a brand), read, update,
    delete. No list: the brand's detail lists its locations. A patient's FhirSource that named a
    deleted location keeps its records; it only loses the link."""

    serializer_class = EhrBrandLocationDetailSerializer
    queryset = EhrBrandLocation.objects.select_related("brand")
    permission_classes = [IsAuthenticated, IsSuperUser]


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
