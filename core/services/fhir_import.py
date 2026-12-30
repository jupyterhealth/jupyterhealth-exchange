"""Import an R4 resource into JHE from inside the process.

The R4 import endpoint (``core/views/fhir_import.py``) and in-process callers share what happens
to a resource once it has arrived: conversion to R5 (``core.fhir.cross_version``), defaults for
the fields R5 requires and R4 leaves optional, the choice between the mapped OMH Observation
model and the general ``FhirAuxResource`` store, validation, and the write. The endpoint keeps
what is HTTP: parsing the request, finding the source named by the header or by ``meta.source``,
and rendering the batch-response Bundle.

A write happens under a ``WriteContext``: the acting user, the patient, and the ``FhirSource``
the records belong under. ``WriteContext.authorized`` applies the check the endpoint applies to a
request, so an in-process caller cannot write under a source its user may not use.

The write primitives (``import_aux_resource``, ``create_observation`` and the store choice) live
in ``core.views.fhir`` beside the R5 endpoint that also uses them.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import DataError, IntegrityError
from django.db import Error as DatabaseFault
from pydantic import BaseModel, ConfigDict
from rest_framework import status as http_status
from rest_framework.exceptions import MethodNotAllowed, NotFound
from rest_framework.exceptions import ValidationError as DRFValidationError

from core.fhir.config import is_supported_resource
from core.fhir.cross_version import XVerError, dropped_field_paths, transform_to_r5
from core.fhir.fhir_validation import validate_fhir_resource
from core.models import FhirSource, JheUser, Patient
from core.serializers import FHIRAuxResourceSerializer
from core.views.fhir import (
    AuxWrite,
    Store,
    authorize_source_write,
    create_observation,
    create_store,
    extract_upstream_id,
    import_aux_resource,
)

logger = logging.getLogger(__name__)

JsonObject = dict[str, Any]


class WriteContext(BaseModel):
    """Who is writing, and the patient and source the records belong under."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    user: JheUser
    patient: Patient
    fhir_source: FhirSource

    @classmethod
    def authorized(cls, user: JheUser, fhir_source: FhirSource) -> WriteContext:
        """A context for ``user`` writing under ``fhir_source``, or ``PermissionDenied``.

        A patient user may write under their own sources. A practitioner may write under a source
        of a patient they share an organization with, if their role includes "patient.manage_data".
        """
        return cls(user=user, patient=authorize_source_write(user, fhir_source), fhir_source=fhir_source)


class Converted(BaseModel):
    """An R4 resource converted to R5, with what the conversion changed."""

    model_config = ConfigDict(frozen=True)

    resource_type: str
    r5: JsonObject
    # R4 field paths with no R5 home, dropped in conversion.
    dropped: tuple[str, ...]
    # OperationOutcome issues for R5-mandatory fields that were defaulted (see ``_enrich_r5``).
    enriched: tuple[JsonObject, ...]


class Imported(BaseModel):
    """A resource written to JHE."""

    model_config = ConfigDict(frozen=True)

    resource_type: str
    # The stored resource as JHE serves it.
    resource: JsonObject
    # True for a new record; False for one already stored under the source, refreshed or unchanged.
    created: bool
    # True when the record already stored was identical, so nothing was written.
    unchanged: bool = False
    dropped: tuple[str, ...] = ()
    enriched: tuple[JsonObject, ...] = ()


class Rejected(BaseModel):
    """A resource JHE did not write, with the HTTP-style status and the OperationOutcome issues."""

    model_config = ConfigDict(frozen=True)

    resource_type: str | None
    status: int
    code: str
    issues: tuple[JsonObject, ...]
    dropped: tuple[str, ...] = ()
    enriched: tuple[JsonObject, ...] = ()

    @classmethod
    def of(
        cls,
        exc: Exception,
        resource_type: str | None = None,
        dropped: tuple[str, ...] = (),
        enriched: tuple[JsonObject, ...] = (),
    ) -> Rejected:
        """The rejection an exception raised on the import path describes.

        An exception may carry a whole OperationOutcome as its detail (a duplicate record does, so
        its issue keeps the FHIR ``duplicate`` code); those issues are kept rather than
        stringified. Any other exception becomes one ``processing`` issue. ``resource_type`` is
        whatever the body said it was, so it is kept only when it is a string: a number or a list
        there is one bad resource, not a reason to fail the caller.
        """
        detail = getattr(exc, "detail", None) or str(exc)
        if isinstance(detail, dict) and detail.get("resourceType") == "OperationOutcome":
            issues = tuple(dict(issue) for issue in detail.get("issue") or [])
        else:
            issues = ({"severity": "error", "code": "processing", "diagnostics": str(detail)},)
        return cls(
            resource_type=resource_type if isinstance(resource_type, str) else None,
            status=getattr(exc, "status_code", http_status.HTTP_400_BAD_REQUEST),
            code=getattr(exc, "default_code", "error"),
            issues=issues,
            dropped=dropped,
            enriched=enriched,
        )


def convert_r4(resource_type: str, body: JsonObject) -> Converted:
    """Convert an R4 resource body (FHIR camelCase) to R5 and apply the import defaults.

    Raises ``NotFound`` for a resource type JHE does not serve and ``ValidationError`` for a body
    the cross-version engine cannot convert.
    """
    if not is_supported_resource(resource_type):
        raise NotFound(f"Unsupported FHIR resource type: {resource_type}.")
    try:
        r5 = transform_to_r5(resource_type, body)
    except XVerError as exc:
        raise DRFValidationError(str(exc))
    dropped = tuple(dropped_field_paths(body, r5))
    if dropped:
        logger.warning(
            "cross_version import: %s dropped R4 fields with no R5 home: %s", resource_type, ", ".join(dropped)
        )
    enriched = tuple(_enrich_r5(resource_type, r5))
    return Converted(resource_type=resource_type, r5=r5, dropped=dropped, enriched=enriched)


def write(converted: Converted, context: WriteContext) -> Imported:
    """Write a converted resource under ``context``.

    An OMH / IEEE 1752 Observation is a plain create on the mapped model. Anything else lands in
    the general store, where a record already stored under the source for the same upstream id is
    overwritten (``created`` False) rather than refused, so reconnecting an EHR refreshes what is
    stored. Raises what the store raises; the caller decides whether that ends the batch.
    """
    resource_type, r5 = converted.resource_type, converted.r5
    store = create_store(resource_type, r5)
    if store is None:
        raise MethodNotAllowed("POST", detail=f"The 'create' interaction is not allowed for {resource_type}.")
    if store is Store.MAPPED:
        resource, outcome = create_observation(r5, context.user), AuxWrite.CREATED
    else:
        data, upstream_id = extract_upstream_id(resource_type, r5, context.fhir_source)
        validate_fhir_resource(resource_type, data)
        instance, outcome = import_aux_resource(resource_type, data, context.fhir_source, upstream_id=upstream_id)
        resource = FHIRAuxResourceSerializer().to_representation(instance)
    return Imported(
        resource_type=resource_type,
        resource=resource,
        created=outcome is AuxWrite.CREATED,
        unchanged=outcome is AuxWrite.UNCHANGED,
        dropped=converted.dropped,
        enriched=converted.enriched,
    )


def import_r4_resource(resource_type: str, body: JsonObject, context: WriteContext) -> Imported | Rejected:
    """Convert and write one R4 resource (FHIR camelCase) under ``context``.

    Never raises for a bad resource: a rejection is returned with the same status, code and
    issues the import endpoint would put in that entry's response, so a caller importing many
    resources can count and carry on. Embedded content (a document's data, say) is stored as it
    arrives; what the conversion changes is on the result as ``dropped`` and ``enriched``.

    Raises when the store itself cannot be written to: a lost connection, or an error in our
    own SQL. A caller counting rejections would otherwise count every resource after the fault
    as a bad resource and call the import done. A ``DataError`` or ``IntegrityError`` is one
    resource the store will not take (a NUL byte in a JSON column, a duplicate) and is rejected.
    """
    dropped: tuple[str, ...] = ()
    enriched: tuple[JsonObject, ...] = ()
    try:
        converted = convert_r4(resource_type, body)
        dropped, enriched = converted.dropped, converted.enriched
        return write(converted, context)
    except DatabaseFault as exc:  # django.db.Error: InterfaceError is beside DatabaseError, not under it
        if not isinstance(exc, DataError | IntegrityError):
            raise
        return Rejected.of(exc, resource_type, dropped, enriched)
    except Exception as exc:  # per-resource best effort, as for an entry of the import endpoint.
        return Rejected.of(exc, resource_type, dropped, enriched)


def _enrich_r5(resource_type: str, r5: JsonObject) -> list[JsonObject]:
    """Default R5-mandatory fields that are optional in R4 and absent at the source.

    Returns the warning issues describing what was defaulted (empty when nothing was).
    Today: R4 Condition.clinicalStatus is 0..1 but R5 requires it; Epic emits many
    encounter-diagnosis/health-concern Conditions without one. Rather than reject the
    record, default to the value-set's own escape hatch 'unknown' and say so per record.
    """
    if resource_type == "Condition" and not r5.get("clinicalStatus"):
        r5["clinicalStatus"] = {
            "coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "unknown"}]
        }
        return [
            {
                "severity": "warning",
                "code": "informational",
                "diagnostics": (
                    "clinicalStatus was absent in the R4 source (optional in R4, required in R5); "
                    "defaulted to 'unknown'."
                ),
                "expression": ["Condition.clinicalStatus"],
            }
        ]
    if resource_type == "Device" and r5.get("udiCarrier"):
        # R4 Device.udiCarrier.issuer is 0..1; R5 requires it (1..1). Epic can emit carriers
        # with only deviceIdentifier/carrierHRF. No issuer can honestly be invented, so drop
        # the incomplete carrier entries (per record, with a warning) rather than reject the
        # whole Device.
        kept = [carrier for carrier in r5["udiCarrier"] if isinstance(carrier, dict) and carrier.get("issuer")]
        dropped_count = len(r5["udiCarrier"]) - len(kept)
        if dropped_count:
            if kept:
                r5["udiCarrier"] = kept
            else:
                del r5["udiCarrier"]
            return [
                {
                    "severity": "warning",
                    "code": "informational",
                    "diagnostics": (
                        f"{dropped_count} udiCarrier entr{'y' if dropped_count == 1 else 'ies'} had no issuer "
                        "(optional in R4, required in R5) and were dropped; the Device itself was kept."
                    ),
                    "expression": ["Device.udiCarrier"],
                }
            ]
    return []
