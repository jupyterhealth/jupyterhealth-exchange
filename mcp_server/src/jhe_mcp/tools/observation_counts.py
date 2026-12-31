from __future__ import annotations

import asyncio

from jhe_mcp.fhir.capabilities import preflight_observation_dates
from jhe_mcp.fhir.client import JheClient
from jhe_mcp.fhir.observation_query import (
    build_observation_params,
    count_observations,
    resolve_observation_params,
)
from jhe_mcp.tools.study import list_study_patients

# Bound on concurrent per-patient count requests for the by_patient path, so a
# large study doesn't open one connection per patient at once.
_MAX_CONCURRENT_PATIENT_COUNTS = 10


async def count_patient_observations(
    *,
    patient_id: str,
    data_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    base_url: str,
) -> int:
    """Exact number of observations for a patient (optionally filtered)."""
    await preflight_observation_dates(base_url, start, end)
    async with JheClient(base_url) as client:
        params = await resolve_observation_params(
            client, patient_id=patient_id, data_type=data_type, start=start, end=end
        )
        return await count_observations(client, params)


async def count_study_observations(
    *,
    study_id: str,
    data_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    by_patient: bool = False,
    base_url: str,
) -> int | dict[str, int]:
    """Observation count for a whole study, or per-patient when by_patient=True."""
    await preflight_observation_dates(base_url, start, end)
    if not by_patient:
        async with JheClient(base_url) as client:
            params = await resolve_observation_params(
                client, study_id=study_id, data_type=data_type, start=start, end=end
            )
            return await count_observations(client, params)

    patients = await list_study_patients(study_id=study_id, base_url=base_url)
    sem = asyncio.Semaphore(_MAX_CONCURRENT_PATIENT_COUNTS)
    async with JheClient(base_url) as client:
        # Resolved once for the whole study, so a patient whose rows sit only under the other schema counts 0
        study_params = await resolve_observation_params(
            client, study_id=study_id, data_type=data_type, start=start, end=end
        )
        code = {"code": study_params["code"]} if "code" in study_params else {}

        async def _count(patient_id: str) -> int:
            async with sem:
                # study_id too: without it the count is everything the patient has, in any study
                params = build_observation_params(patient_id=patient_id, study_id=study_id, start=start, end=end)
                return await count_observations(client, {**params, **code})

        results = await asyncio.gather(*(_count(p.patient_id) for p in patients))
    return {p.patient_id: c for p, c in zip(patients, results, strict=True)}
