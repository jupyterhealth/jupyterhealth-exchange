"""The checks on an EhrVendor row's USCDI Patient Access settings, and the lists the EHRs admin page
offers for them.

They live in the adapter rather than on the model so that defining `EhrVendor` does not import the
engine. Callers outside this package (the EHRs API serializer, the Django admin
form, the context processor) import this module where they use it, not at import time.
"""

from __future__ import annotations

import logging

from patient_access.core.vendors import check_query_override, overridable_rows
from patient_access.core.vocab import ScopeVersion

log = logging.getLogger(__name__)


def query_override_errors(value: object) -> list[str]:
    """What is wrong with an `EhrVendor.query_overrides` value; empty when it is a list of
    {"row": <query-table row id>, "query": <search>} objects, at most one per row, each search one
    `check_query_override` accepts."""
    if not isinstance(value, list):
        return ["Query overrides must be a list of {row, query} objects."]
    errors: list[str] = []
    seen: set[str] = set()
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"row", "query"}
            or not all(isinstance(v, str) for v in item.values())
        ):
            errors.append("Each query override must be a {row, query} object of two strings.")
            continue
        if item["row"] in seen:
            errors.append("A query row has more than one override.")
            continue
        seen.add(item["row"])
        try:
            check_query_override(item["row"], item["query"])
        except ValueError as e:
            errors.append(str(e))
    return errors


def scope_version_of(vendor_name: str, value: str) -> ScopeVersion:
    """The row's scope version, or v1 (logged) for a value written past the field's choices."""
    try:
        return ScopeVersion(value)
    except ValueError:
        log.warning("vendor %r: unknown scope version %r; using v1", vendor_name, value)
        return ScopeVersion.V1


def query_rows() -> list[dict[str, str]]:
    """The query-table rows an override may name, for the EHRs admin page: id, label and the search
    the row runs when it has no override."""
    return [{"id": q.id, "label": q.label, "query": q.query} for q in overridable_rows()]
