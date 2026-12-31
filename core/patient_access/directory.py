"""The engine's view of JHE's EhrVendor / EhrBrand / EhrBrandLocation rows.

JHE's schema has three levels (vendor, brand with its base URL, location), so the engine's endpoint
is the brand. Selection ids are location pks, what the picker already sends. The vendor row
carries the deployment's part of a sign-in: its `ehr_client_id` (the same registration the EHR
Patient Portal uses), the scopes its sign-in needs beyond the standard, and whether the vendor's
own screen asks the patient which record types to share. The query table comes from the engine's
registry, joined to the row by its display name (`VENDOR_KEYS`). This is the only module that
reads those tables for the engine, so a schema change touches it and nothing else.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from core.models import EhrBrandLocation, EhrVendor
from patient_access.core.models import Brand, Endpoint, Facility, Selection
from patient_access.core.source_settings import SourceSettings
from patient_access.core.vendors import VENDORS, VendorKey
from patient_access.core.vocab import TypeChoice

# The engine's registry key for each vendor row whose query table is not the standard one, matched
# on the row's display name: the EhrVendor table has no stable key column. Renaming a row in the
# admin unmaps it, and the row is then pulled with the standard table. "SMART Sandbox" is the dev
# seed's vendor; the mapping ships everywhere but only acts where a row of that name exists.
VENDOR_KEYS: Mapping[str, VendorKey] = MappingProxyType(
    {
        EhrVendor.EPIC_SANDBOX: VendorKey.EPIC,
        EhrVendor.EPIC_PRODUCTION: VendorKey.EPIC,
        "SMART Sandbox": VendorKey.SMART_REFERENCE,
    }
)


def selection_for(location: EhrBrandLocation) -> Selection:
    brand = location.brand
    endpoint = Endpoint(
        id=str(brand.id), iss=brand.fhir_base_url, vendor=brand.vendor.name, fhir_version=brand.fhir_version
    )
    return Selection(
        id=str(location.id),
        brand=Brand(id=str(brand.id), name=brand.name, endpoint=endpoint, npi=brand.npi_type_2 or None),
        facility=Facility(
            id=str(location.id),
            name=location.name,
            address=location.address_text,
            city=location.city,
            state=location.state,
            postal_code=location.postal_code,
        ),
    )


def location(selection_id: str) -> EhrBrandLocation | None:
    """The facility row a picker id refers to, with its brand and vendor, or None: the id names
    nothing, or the row has been removed since the id was handed out."""
    if not selection_id.isdigit():
        return None
    return EhrBrandLocation.objects.select_related("brand__vendor").filter(id=int(selection_id)).first()


def selection(selection_id: str) -> Selection:
    """The selection a picker id refers to. Raises KeyError when unknown."""
    row = location(selection_id)
    if row is None:
        raise KeyError(selection_id)
    return selection_for(row)


def type_choice_of(row: EhrVendor | None) -> TypeChoice:
    return TypeChoice.EHR if row is not None and row.skip_type_checklist else TypeChoice.HOST


def source_settings(vendor_name: str) -> SourceSettings:
    """The registration and query table for a vendor row. Called at launch, at the callback and
    once per worker run, never stored, so a changed client id takes effect on the next call.
    Raises KeyError when the row is missing or has no client id: the vendor is not set up."""
    row = EhrVendor.objects.filter(name=vendor_name).first()
    if row is None or not row.ehr_client_id:
        raise KeyError(vendor_name)
    return VENDORS[VENDOR_KEYS.get(vendor_name, VendorKey.STANDARD)].settings(
        vendor_name=vendor_name,
        client_id=row.ehr_client_id,
        extra_scopes=tuple(row.extra_scopes.split()),
        type_choice=type_choice_of(row),
    )


def offered_scopes(vendor_name: str) -> tuple[str, ...]:
    """The checklist the vendor row offers: what the patient could have chosen."""
    row = EhrVendor.objects.filter(name=vendor_name).first()
    return tuple((row.supported_scopes or "").split()) if row else ()
