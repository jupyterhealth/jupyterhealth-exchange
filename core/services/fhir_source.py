"""Registering a ``FhirSource``: one per patient, data source and EHR brand.

Aux rows are only unique within a source, so reconnecting an EHR must reuse the patient's
source for that brand rather than stack a second copy of every record under a fresh one. The
REST endpoint (``FhirSourceViewSet.create``) and in-process callers both register through
``register_fhir_source`` so the rule lives once.
"""

from __future__ import annotations

from django.db.models import Q
from pydantic import BaseModel, ConfigDict

from core.models import DataSource, EhrBrand, EhrBrandLocation, FhirSource, Patient


class Registered(BaseModel):
    """The source a registration resolved to, and whether it was created by it."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    source: FhirSource
    created: bool


def brand_for(location: EhrBrandLocation | None, base_url: str) -> EhrBrand | None:
    """The EhrBrand a registration is for: the picked facility's brand, else the one served at ``base_url``.

    ``base_url`` is matched with and without a trailing slash, since the SMART ``iss`` comes
    from the launch rather than the brands table and the two may differ only in that.
    """
    if location is not None:
        return location.brand
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url:
        return None
    return EhrBrand.objects.filter(Q(fhir_base_url=base_url) | Q(fhir_base_url=base_url + "/")).order_by("id").first()


def default_label(brand: EhrBrand) -> str:
    """The label a new EHR source gets when none was given: patient-facing, so vendor and brand, nothing technical."""
    return " - ".join(filter(None, [brand.vendor.name, brand.name]))


def register_fhir_source(
    *,
    patient: Patient,
    data_source: DataSource,
    location: EhrBrandLocation | None = None,
    base_url: str = "",
    label: str = "",
) -> Registered:
    """Register a source for ``patient``, or return the one they already have for the same EHR brand.

    The brand comes from the picked facility, or from ``base_url`` (the SMART ``iss``) when none
    was picked. A source that resolves to no brand is not an EHR connection and always creates.
    """
    brand = brand_for(location, base_url)
    if brand is not None:
        existing = (
            FhirSource.objects.filter(patient=patient, data_source=data_source, ehr_brand_location__brand=brand)
            .order_by("id")
            .first()
        )
        if existing is not None:
            return Registered(source=existing, created=False)
        label = label or default_label(brand)
    source = FhirSource.objects.create(
        patient=patient, data_source=data_source, ehr_brand_location=location, label=label
    )
    return Registered(source=source, created=True)
