import re
from pathlib import Path

import pytest
from jhe_mcp.omh_registry import (
    all_schema_ids,
    all_short_names,
    candidate_codes,
    known_data_types,
    load_schema,
    lookup_code,
    schema_ids_for,
    short_name,
)
from omh_shim import SCHEMA_IDS

# JHE's seed command, relative to this test: tests/unit -> tests -> mcp_server
# -> <repo root>. Present in any monorepo checkout (incl. CI, which checks out
# the full repo); absent only if the package is copied out standalone.
_SEED_PY = Path(__file__).resolve().parents[3] / "core" / "management" / "commands" / "seed.py"


def _jhe_seeded_short_names() -> set[str]:
    """Derive JHE's authoritative supported schema codes straight from seed.py.

    Parses the ``seed_codeable_concepts`` block of JHE's seed command rather than
    hardcoding the set, so when JHE adds a CodeableConcept the new code is picked
    up automatically and the coverage assertion fails until omh-shim vendors a
    schema for it. A hardcoded list could not detect that drift (it would pass
    while silently missing the new code).

    Matches both ``omh:`` and ``ieee:`` namespaced codes (JHE seeds at least one
    ``ieee:`` body schema, e.g. ``ieee:sleep-stage-summary:1.0``). Codes from
    other systems that are not omh-shim-served schema bodies — notably the FHIR
    ``QuestionnaireResponse`` concept — have no ``<ns>:<name>:<ver>`` shape and
    are intentionally excluded; omh-shim is not expected to serve them.
    """
    if not _SEED_PY.exists():
        pytest.skip(f"seed.py not found at {_SEED_PY} (drift check needs the monorepo checkout)")
    text = _SEED_PY.read_text()
    match = re.search(r"def seed_codeable_concepts\b.*?(?=\n    def |\Z)", text, re.DOTALL)
    block = match.group(0) if match else ""
    codes = re.findall(r"(?:omh|ieee):[a-z0-9-]+:[0-9.]+", block)
    if not codes:
        pytest.fail("Parsed no OMH/IEEE codes from seed_codeable_concepts; the parser is likely stale")
    return {short_name(c) for c in codes}


def test_all_schema_ids_from_shim():
    ids = all_schema_ids()
    assert "omh:heart-rate:2.0" in ids
    assert "omh:blood-pressure:4.0" in ids
    assert "omh:blood-glucose:4.0" in ids
    assert len(ids) >= 10


def test_covers_jhe_seeded_codes():
    """omh-shim must serve every OMH/IEEE code JHE seeds (guards version drift)."""
    seeded = _jhe_seeded_short_names()
    missing = seeded - set(all_short_names())
    assert not missing, f"omh-shim is missing JHE-seeded code(s): {sorted(missing)}"


def test_short_name_extraction():
    assert short_name("omh:heart-rate:2.0") == "heart-rate"
    assert short_name("omh:blood-pressure:4.0") == "blood-pressure"
    assert short_name("ieee:sleep-stage-summary:1.0") == "sleep-stage-summary"
    assert short_name("ieee:total-sleep-time:1.0") == "total-sleep-time"


def test_lookup_code_known():
    code = lookup_code("heart-rate")
    assert code == f"https://w3id.org/openmhealth|{SCHEMA_IDS['heart_rate']}"


def test_lookup_code_ieee_uses_ieee_system():
    """IEEE-namespaced codes resolve under the IEEE 1752 system, not the OMH one."""
    code = lookup_code("sleep-stage-summary")
    assert code == "https://w3id.org/ieee1752|ieee:sleep-stage-summary:1.0"


def test_lookup_code_unknown():
    assert lookup_code("nonexistent") is None


@pytest.mark.parametrize(
    ("name", "ieee_id", "omh_id"),
    [
        ("sleep-episode", "ieee:sleep-episode:1.0", "omh:sleep-episode:1.1"),
        ("physical-activity", "ieee:physical-activity:1.0", "omh:physical-activity:1.2"),
    ],
)
def test_ambiguous_short_name_is_ieee_first_and_never_comma_joined(name, ieee_id, omh_id):
    """A short name served by both IEEE and OMH lists both candidates IEEE-first; lookup_code picks one."""
    assert schema_ids_for(name) == [ieee_id, omh_id]
    assert candidate_codes(name) == [
        f"https://w3id.org/ieee1752|{ieee_id}",
        f"https://w3id.org/openmhealth|{omh_id}",
    ]
    assert lookup_code(name) == f"https://w3id.org/ieee1752|{ieee_id}"  # the probe picks one system, not both


def test_full_schema_id_resolves_to_exactly_that_code():
    assert schema_ids_for("omh:sleep-episode:1.1") == ["omh:sleep-episode:1.1"]
    assert candidate_codes("omh:sleep-episode:1.1") == ["https://w3id.org/openmhealth|omh:sleep-episode:1.1"]
    assert lookup_code("omh:sleep-episode:1.1") == "https://w3id.org/openmhealth|omh:sleep-episode:1.1"
    assert lookup_code("ieee:sleep-episode:1.0") == "https://w3id.org/ieee1752|ieee:sleep-episode:1.0"


def test_unknown_full_schema_id():
    assert schema_ids_for("omh:sleep-episode:9.9") == []
    assert candidate_codes("omh:sleep-episode:9.9") == []
    assert lookup_code("omh:sleep-episode:9.9") is None


def test_known_data_types_lists_full_ids_of_ambiguous_names():
    known = known_data_types()
    assert known[: len(all_short_names())] == all_short_names()
    assert "ieee:sleep-episode:1.0" in known and "omh:sleep-episode:1.1" in known
    assert "omh:heart-rate:2.0" not in known  # unambiguous names are listed by short name only


def test_schema_ids_for_unknown():
    assert schema_ids_for("nonexistent") == []


def test_all_short_names():
    names = all_short_names()
    assert "heart-rate" in names
    assert "blood-pressure" in names
    assert "blood-glucose" in names
    assert sorted(names) == names
    assert len(names) == len(set(names))  # ambiguous names listed once


def test_load_schema_wearable():
    schema = load_schema("omh:heart-rate:2.0")
    assert schema["type"] == "object"
    assert "heart_rate" in schema.get("properties", {})


def test_load_schema_clinical():
    schema = load_schema("omh:blood-pressure:4.0")
    assert schema["type"] == "object"
    assert "systolic_blood_pressure" in schema.get("properties", {})


def test_load_schema_unknown():
    with pytest.raises(KeyError):
        load_schema("omh:nonexistent:1.0")


def test_versions_of_one_measure_are_a_single_candidate(monkeypatch):
    """JHE returns every version for a search on one, so two versions must not trigger the count probe."""
    from jhe_mcp import omh_registry

    monkeypatch.setattr(
        omh_registry,
        "all_schema_ids",
        lambda: frozenset({"omh:heart-rate:2.0", "omh:heart-rate:3.0", "ieee:heart-rate:1.0"}),
    )
    assert omh_registry.candidate_codes("heart-rate") == [
        "https://w3id.org/ieee1752|ieee:heart-rate:1.0",
        "https://w3id.org/openmhealth|omh:heart-rate:3.0",
    ]
    assert omh_registry.candidate_codes("omh:heart-rate:2.0") == ["https://w3id.org/openmhealth|omh:heart-rate:2.0"]
