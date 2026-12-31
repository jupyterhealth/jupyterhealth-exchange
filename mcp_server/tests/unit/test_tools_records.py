from unittest.mock import AsyncMock

import pytest
from jhe_mcp.auth.context import AuthContext, set_current_auth
from jhe_mcp.fhir.capabilities import ServerCapabilities
from jhe_mcp.tools.records import get_patient_records, summarize_patient_records

IMPORTED = {"_source:below": "https://jupyterhealth.org/fhir/fhir-source/"}


@pytest.fixture
def auth():
    token = set_current_auth(AuthContext(bearer_token="t", subject="u", expires_at=0))
    yield
    from jhe_mcp.auth.context import _current

    _current.reset(token)


@pytest.fixture
def fake_client(monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    monkeypatch.setattr("jhe_mcp.tools.records.JheClient", lambda _base_url: client)
    return client


@pytest.fixture(autouse=True)
def capabilities(monkeypatch):
    def resource(name, *params):
        return {"type": name, "searchParam": [{"name": p, "type": "token"} for p in params]}

    caps = ServerCapabilities.from_capability_statement(
        {
            "resourceType": "CapabilityStatement",
            # Group has no _source param here: not an imported-record type
            "rest": [
                {"resource": [resource("Condition", "_source"), resource("Encounter", "_source"), resource("Group")]}
            ],
        }
    )

    async def _caps(base_url):
        return caps

    monkeypatch.setattr("jhe_mcp.tools.records.get_capabilities", _caps)


@pytest.mark.asyncio
async def test_get_patient_records_pages_the_imported_store(auth, fake_client):
    fake_client.fhir_get.return_value = {"total": 3, "entry": [{"resource": {"resourceType": "Condition", "id": "a"}}]}
    result = await get_patient_records(
        patient_id="7", resource_type="Condition", limit=1, page=2, base_url="http://jhe"
    )
    assert result == {
        "total": 3,
        "page": 2,
        "page_size": 1,
        "returned": 1,
        "has_more": True,
        "records": [{"resourceType": "Condition", "id": "a"}],
    }
    fake_client.fhir_get.assert_awaited_once_with(
        "Condition", params={**IMPORTED, "patient": "7", "_count": 1, "_page": 2}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", ["../Patient", "Condition?x=1", "", "Nonsense", "Group"])
async def test_get_patient_records_refuses_a_type_jhe_does_not_serve_as_imported(auth, fake_client, resource_type):
    with pytest.raises(ValueError):
        await get_patient_records(patient_id="7", resource_type=resource_type, base_url="http://jhe")
    fake_client.fhir_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_summarize_patient_records_counts_each_imported_type_and_drops_empty_ones(auth, fake_client):
    totals = {"Condition": 2, "Encounter": 0}

    async def count(resource_type, params):
        assert params == {**IMPORTED, "patient": "7", "_summary": "count"}
        return {"total": totals[resource_type]}  # KeyError if Group were asked for

    fake_client.fhir_get.side_effect = count
    assert await summarize_patient_records(patient_id="7", base_url="http://jhe") == {"Condition": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("patient_id", ["", " ", "7,8", "abc"])
async def test_records_tools_refuse_a_patient_id_that_is_not_an_integer(auth, fake_client, patient_id):
    with pytest.raises(ValueError):
        await get_patient_records(patient_id=patient_id, resource_type="Condition", base_url="http://jhe")
    with pytest.raises(ValueError):
        await summarize_patient_records(patient_id=patient_id, base_url="http://jhe")
    fake_client.fhir_get.assert_not_awaited()
