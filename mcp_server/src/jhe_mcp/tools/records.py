"""Imported clinical records (EHR pulls, questionnaire responses) via JHE's FHIR search."""

from __future__ import annotations

import asyncio
from typing import Any

from jhe_mcp.fhir.capabilities import check_search_support, get_capabilities
from jhe_mcp.fhir.client import JheClient
from jhe_mcp.fhir.paging import bundle_total, clamp_paging, page_envelope

# JHE keeps imported records apart from its own data and searches them only when a search names
# their source; this prefix names every import source at once.
_IMPORTED = {"_source:below": "https://jupyterhealth.org/fhir/fhir-source/"}


def _params(patient_id: str) -> dict[str, Any]:
    # JHE drops a blank patient filter and would answer with every visible patient's records
    if not (patient_id.isascii() and patient_id.isdigit()):
        raise ValueError(f"patient_id must be a JHE patient id (an integer); got {patient_id!r}")
    return {**_IMPORTED, "patient": patient_id}


async def get_patient_records(
    *, patient_id: str, resource_type: str, limit: int = 50, page: int = 1, base_url: str
) -> dict[str, Any]:
    """One page of a patient's imported records of one FHIR resource type, as raw FHIR."""
    check_search_support(await get_capabilities(base_url), resource_type, ["_source"])
    page_size, page = clamp_paging(limit, page)
    async with JheClient(base_url) as client:
        bundle = await client.fhir_get(
            resource_type, params={**_params(patient_id), "_count": page_size, "_page": page}
        )
    records = [entry["resource"] for entry in bundle.get("entry", []) or []]
    return page_envelope(total=bundle_total(bundle), page=page, page_size=page_size, items_key="records", items=records)


async def summarize_patient_records(*, patient_id: str, base_url: str) -> dict[str, int]:
    """{resource_type: count} of a patient's imported records, for the types they have any of."""
    capabilities = await get_capabilities(base_url)
    if capabilities is None:
        raise ValueError("This JHE instance does not list its resource types (no /FHIR/R5/metadata).")
    params = _params(patient_id)
    types = sorted(name for name, resource in capabilities.resources.items() if "_source" in resource.search_params)
    sem = asyncio.Semaphore(10)  # one count request per type; don't send them all at once
    async with JheClient(base_url) as client:

        async def count(name: str) -> int:
            async with sem:
                return bundle_total(await client.fhir_get(name, params={**params, "_summary": "count"}))

        totals = await asyncio.gather(*(count(name) for name in types))
    return {name: total for name, total in zip(types, totals, strict=True) if total}
