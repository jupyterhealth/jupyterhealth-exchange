"""R4 ingestion endpoint.

``POST /fhir-import/R4/<resource>`` accepts a single R4 FHIR resource; ``POST /fhir-import/R4``
accepts a Bundle of R4 resources. Each body goes through :mod:`core.services.fhir_import`: the
cross-version conversion to R5 (:mod:`core.fhir.cross_version`) and then the *normal* create
routing -- so mapped-vs-aux routing, R5 validation, the ``X-JHE-FHIR-Source-ID`` write context,
and JHE provenance stamping are all reused unchanged.

Because this is an **import** (a lossy R4 -> R5 conversion), not a pure FHIR create, *both*
endpoints always return a ``batch-response`` **Bundle**, and every entry carries an
``OperationOutcome`` at ``response.outcome``: warnings naming any R4 fields dropped in conversion,
an "informational, no loss" note when nothing was dropped, or the error when an entry failed. The
conversion is best-effort and lossy; R5 validation on the create path is the gate that rejects
anything the transform could not produce cleanly.

Re-posting a record already stored under the same FhirSource (same type and upstream ``id``)
**overwrites** it instead of failing with 409, because reconnecting an EHR reuses the patient's
source for that brand and should refresh what is stored. The entry status says which happened:
``201 Created`` for a new record, ``200 OK`` for one already stored. A plain FHIR create on
``FHIR/R5/<resource>`` still refuses a stored record with 409.
"""

from rest_framework import status as http_status
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response

from core.services.fhir_import import Imported, Rejected, WriteContext, convert_r4, write

from .fhir import (
    FHIR_SOURCE_ID_HEADER,
    FHIRResourceView,
    _camelized,
    _source_id_from_body,
    resolve_fhir_source_context,
    source_for_write,
)


def _names_a_source(data):
    """True when the posted body (single resource or Bundle entries) carries a parseable meta.source."""
    body = data if isinstance(data, dict) else {}
    if body.get("resourceType") == "Bundle" or "entry" in body:
        return any(
            _source_id_from_body(entry.get("resource")) for entry in body.get("entry") or [] if isinstance(entry, dict)
        )
    return _source_id_from_body(body) is not None


class FHIRImportView(FHIRResourceView):
    """Create-only R4 endpoint: convert R4 -> R5, then delegate to the normal create routing,
    returning a batch-response Bundle with a per-entry OperationOutcome."""

    # Import is create-only; the inherited read/update/delete verbs are refused.
    def get(self, request, *args, **kwargs):
        raise MethodNotAllowed("GET", detail="The R4 import endpoint only supports create (POST).")

    def put(self, request, *args, **kwargs):
        raise MethodNotAllowed("PUT", detail="The R4 import endpoint only supports create (POST).")

    def patch(self, request, *args, **kwargs):
        raise MethodNotAllowed("PATCH", detail="The R4 import endpoint only supports create (POST).")

    def delete(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE", detail="The R4 import endpoint only supports create (POST).")

    def post(self, request, resource=None, id=None):
        if resource is not None and id is not None:
            raise MethodNotAllowed("POST")
        # A present source header gates the whole request up front (an unknown/forbidden
        # source fails fast as a request-level 400/403). Without the header, bodies may name
        # their own meta.source — resolution then happens per entry, so the error text's "or
        # set the resource's meta.source" holds for bundles too. Only when nothing names a
        # source anywhere is the request-level 400 raised.
        if request.headers.get(FHIR_SOURCE_ID_HEADER) or not _names_a_source(request.data):
            resolve_fhir_source_context(request, request.user)
        if resource is None:
            entries = self._process_bundle(request.data)
        else:
            entries = [self._process_resource(resource, request.data)]
        return Response(
            {"resourceType": "Bundle", "type": "batch-response", "entry": entries},
            status=http_status.HTTP_200_OK,
        )

    # -- per-entry processing --

    def _process_bundle(self, data):
        bundle = _camelized(data)
        if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
            raise DRFValidationError("Expected a Bundle at /fhir-import/R4.")
        entries = []
        for entry in bundle.get("entry", []) or []:
            # A malformed entry (string, list, non-dict resource) must fail as ITS entry, not
            # abort the bundle -- earlier entries are already committed (no ATOMIC_REQUESTS),
            # so a whole-request error would misreport what was actually written.
            resource = entry.get("resource") if isinstance(entry, dict) else None
            if not isinstance(resource, dict):
                entries.append(
                    _error_entry(
                        Rejected.of(DRFValidationError("Bundle entry is not an object with a 'resource' object."))
                    )
                )
                continue
            entries.append(self._process_resource(resource.get("resourceType"), resource, already_camel=True))
        return entries

    def _process_resource(self, resource_type, body, already_camel=False):
        """Convert one R4 resource and create it; return a Bundle entry (success or error)."""
        dropped = ()
        enriched = ()
        try:
            if not resource_type:
                raise DRFValidationError("Bundle entry is missing a resource / resourceType.")
            converted = convert_r4(resource_type, body if already_camel else _camelized(body))
            dropped, enriched = converted.dropped, converted.enriched
            # Every entry writes under a source: the header, or its own meta.source.
            context = WriteContext.authorized(self.request.user, source_for_write(self.request, converted.r5))
            return _success_entry(write(converted, context))
        except Exception as exc:  # per-entry best-effort, mirroring batch semantics.
            # Include any drops and enrichments even on failure: a dropped *required* field is
            # usually *why* the create failed, and a defaulted field narrows what was tried.
            return _error_entry(Rejected.of(exc, resource_type, dropped, enriched))


def _success_entry(imported: Imported):
    # 201 for a new record, 200 for one already stored under this source (overwritten, or left
    # alone when unchanged), so the client can tell new records from refreshed ones.
    return {
        "response": {
            "status": "201 Created" if imported.created else "200 OK",
            "outcome": _outcome(imported.resource_type, imported.dropped, imported.enriched),
        },
        "resource": imported.resource,
    }


def _dropped_issues(resource_type, dropped):
    return [
        {
            "severity": "warning",
            "code": "not-supported",
            "diagnostics": f"R4 field '{resource_type}.{path}' has no R5 equivalent and was dropped in conversion.",
            "expression": [f"{resource_type}.{path}"],
        }
        for path in dropped
    ]


def _outcome(resource_type, dropped, enriched):
    """An OperationOutcome: enrichment + dropped-field warnings, or an informational "no loss" note."""
    issues = list(enriched) + _dropped_issues(resource_type, dropped)
    issues = issues or [
        {
            "severity": "information",
            "code": "informational",
            "diagnostics": "Converted R4 -> R5 with no detected field loss.",
        }
    ]
    return {"resourceType": "OperationOutcome", "issue": issues}


def _error_entry(rejected: Rejected):
    # The error first, then enrichment + dropped-field warnings (a dropped required field is
    # often the cause, and a defaulted field narrows what was attempted).
    issues = list(rejected.issues) + list(rejected.enriched) + _dropped_issues(rejected.resource_type, rejected.dropped)
    return {
        "response": {
            "status": f"{rejected.status} {rejected.code}",
            "outcome": {"resourceType": "OperationOutcome", "issue": issues},
        }
    }
