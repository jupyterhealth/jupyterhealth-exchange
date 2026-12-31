from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from jhe_mcp.fhir.client import JheClient, JheClientError
from jhe_mcp.fhir.models import Demographics, StudyMeta, StudyPatient


async def get_study_count(*, base_url: str) -> int:
    """Total number of studies the caller can see."""
    async with JheClient(base_url) as client:
        data = await client.admin_get("studies", params={"page_size": 1})
        if not isinstance(data, dict) or "count" not in data:
            raise JheClientError(0, f"Expected a paginated studies response with 'count', got: {str(data)[:200]}")
        return int(data["count"])


async def _admin_get_all(client: JheClient, path: str) -> list[dict[str, Any]]:
    """Every item of a paginated Admin API list, following `next` links."""
    results: list[dict[str, Any]] = []
    params: dict[str, Any] = {}
    while True:
        data = await client.admin_get(path, params=params or None)
        results.extend(data.get("results", []))
        next_url = data.get("next")
        if not next_url:
            return results
        # Forward ALL query params from the next URL so pagination works with any
        # scheme (?page=, ?cursor=, ?offset=&limit=, etc.). parse_qs returns lists;
        # take the first value of each key to produce a flat dict for admin_get.
        next_qs = parse_qs(urlparse(next_url).query)
        params = {k: v[0] for k, v in next_qs.items()}


async def list_studies(*, base_url: str) -> list[StudyMeta]:
    """Studies the caller can see (slim summaries)."""
    async with JheClient(base_url) as client:
        return [StudyMeta.from_admin(item) for item in await _admin_get_all(client, "studies")]


async def get_study_metadata(*, study_id: str, base_url: str) -> StudyMeta | None:
    """Metadata for one study; None if not found or not authorized."""
    async with JheClient(base_url) as client:
        try:
            data = await client.admin_get(f"studies/{study_id}", treat_404_as_none=True)
        except JheClientError as exc:
            # JHE answers 403 for a study that does not exist as well as one the caller cannot see
            if exc.status == 403:
                return None
            raise
        return StudyMeta.from_admin(data) if data is not None else None


async def list_study_patients(*, study_id: str, base_url: str) -> list[StudyPatient]:
    """Patients enrolled in a study."""
    async with JheClient(base_url) as client:
        return [StudyPatient.from_admin(item) for item in await _admin_get_all(client, f"studies/{study_id}/patients")]


async def get_patient_demographics(*, patient_id: str, base_url: str) -> Demographics | None:
    """Patient demographics via JHE's Admin API.

    Uses `/api/v1/patients/{id}` because the FHIR `/Patient/{id}` detail view
    rejects direct ID lookup with a 400; the Admin API endpoint works correctly.
    """
    async with JheClient(base_url) as client:
        data = await client.admin_get(f"patients/{patient_id}", treat_404_as_none=True)
        return Demographics.from_admin(data) if data is not None else None


def _scope(code: dict[str, Any]) -> dict[str, Any]:
    return {"code": code.get("codingCode"), "text": code.get("text")}


async def get_patient_consents(*, patient_id: str, base_url: str) -> dict[str, Any] | None:
    """What a patient has agreed to share, per study; None if not found or not authorized."""
    async with JheClient(base_url) as client:
        try:
            data = await client.admin_get(f"patients/{patient_id}/consents", treat_404_as_none=True)
        except JheClientError as exc:
            # JHE answers 403 for a patient outside the caller's organizations
            if exc.status == 403:
                return None
            raise
    if data is None:
        return None

    def study(item: dict[str, Any], scopes_key: str) -> dict[str, Any]:
        return {
            "study_id": str(item["id"]),
            "name": item.get("name"),
            "scopes": [
                {
                    **_scope(s.get("code") or {}),
                    "consented": s.get("consented"),
                    "consented_time": s.get("consentedTime"),
                }
                for s in item.get(scopes_key, [])
            ],
        }

    return {
        "consented_scopes": [_scope(code) for code in data.get("consolidatedConsentedScopes", [])],
        "studies": [study(item, "scopeConsents") for item in data.get("studies", [])],
        "studies_pending_consent": [
            study(item, "pendingScopeConsents") for item in data.get("studiesPendingConsent", [])
        ],
    }


async def list_organizations(*, base_url: str) -> list[dict[str, Any]]:
    """Organizations the caller can see, with the caller's role in each."""
    async with JheClient(base_url) as client:
        items = await _admin_get_all(client, "organizations")
    return [
        {
            "organization_id": str(item["id"]),
            "name": item.get("name"),
            "type": item.get("type"),
            "part_of": str(item["partOf"]) if item.get("partOf") else None,
            "role": item.get("currentUserRole"),
        }
        for item in items
        if item.get("type") != "root"  # JHE's placeholder parent of every top-level organization
    ]
