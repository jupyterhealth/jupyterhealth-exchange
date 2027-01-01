"""Building one vendor's settings from what the host's row says."""

import logging

import pytest

from patient_access.core.profiles import USCDI_PROFILE
from patient_access.core.source_settings import BASE_SCOPES
from patient_access.core.vendors import check_query_override, overridable_rows, vendor_settings
from patient_access.core.vocab import ScopeVersion, TypeChoice


def row(settings, row_id):
    return next(q for q in settings.fetch.queries if q.id == row_id)


def test_by_default_a_vendor_gets_the_uscdi_table_v1_scopes_the_base_scopes_and_our_checklist():
    settings = vendor_settings(vendor_name="Some EHR", client_id="c")
    assert settings.fetch == USCDI_PROFILE
    assert settings.registration.client_id == "c" and settings.registration.base_scopes == BASE_SCOPES
    assert settings.registration.scope_version is ScopeVersion.V1 and settings.type_choice is TypeChoice.HOST


def test_the_host_adds_scopes_to_the_base_set_and_sets_the_type_choice():
    settings = vendor_settings(
        vendor_name="Epic Sandbox", client_id="c", extra_scopes=("profile", "openid"), type_choice=TypeChoice.EHR
    )
    assert settings.registration.base_scopes == (*BASE_SCOPES, "profile")  # never fewer, never twice
    assert settings.type_choice is TypeChoice.EHR


def test_a_v2_vendor_requests_every_resource_scope_in_v2_including_the_hosts_extra_ones():
    settings = vendor_settings(
        vendor_name="v2 EHR", client_id="c", extra_scopes=("patient/Binary.read",), scope_version=ScopeVersion.V2
    )
    assert settings.registration.scopes(["patient/Observation.read"]) == (
        *BASE_SCOPES,
        "patient/Binary.rs",
        "patient/Observation.rs",
    )


def test_a_v1_vendor_requests_the_hosts_extra_scopes_as_written():
    settings = vendor_settings(vendor_name="v1 EHR", client_id="c", extra_scopes=("patient/Binary.read",))
    assert "patient/Binary.read" in settings.registration.scopes(["patient/Observation.read"])


def test_every_row_has_a_unique_stable_id():
    ids = [q.id for q in USCDI_PROFILE.queries]
    assert len(ids) == len(set(ids)) and "documents" in ids and "summary-documents" in ids


def test_an_override_replaces_only_its_row_and_keeps_its_other_fallbacks():
    settings = vendor_settings(
        vendor_name="Sandbox",
        client_id="c",
        query_overrides={"documents": "DocumentReference", "summary-documents": "DocumentReference/$docref"},
    )
    assert row(settings, "documents").query == "DocumentReference"
    summary = row(settings, "summary-documents")
    # The override was one of the row's fallbacks: it is not tried a second time.
    assert summary.routes == ("DocumentReference/$docref", "DocumentReference?type=http://loinc.org|34133-9")
    assert row(settings, "labs") == next(q for q in USCDI_PROFILE.queries if q.id == "labs")


def test_the_patient_instance_read_is_not_overridable():
    ids = {q.id for q in overridable_rows()}
    assert "demographics" not in ids and {"documents", "labs", "summary-documents"} <= ids


@pytest.mark.parametrize(
    ("row_id", "query"),
    [
        ("documents", "DocumentReference"),
        ("documents", "DocumentReference?category=clinical-note&_count=50"),
        ("documents", "DocumentReference/$docref"),
        ("summary-documents", "DocumentReference?type=http://loinc.org|34133-9"),  # a system in a token
        ("labs", "Observation?category=http://terminology.hl7.org/CodeSystem/observation-category|laboratory"),
    ],
)
def test_a_search_on_the_rows_own_resource_type_is_accepted(row_id, query):
    check_query_override(row_id, query)


@pytest.mark.parametrize(
    ("row_id", "query", "message"),
    [
        ("no-such-row", "DocumentReference", "Unknown query row"),
        ("Documents", "DocumentReference", "Unknown query row"),  # a label, not an id
        ("demographics", "Patient", "Unknown query row"),  # instance read
        ("documents", "", "non-empty"),
        ("documents", "DocumentReference ", "no spaces"),
        ("documents", "DocumentReference?category=a b", "no spaces"),
        ("documents", "DocumentReference#x", "no spaces or #"),
        ("documents", "Observation", "must be DocumentReference"),  # escapes the row's scope
        ("documents", "DocumentReferenceX", "must be DocumentReference"),
        ("documents", "https://evil.example/DocumentReference", "must be DocumentReference"),
        ("documents", "/DocumentReference", "must be DocumentReference"),
        ("documents", "DocumentReference/../Observation", "must be DocumentReference"),
        ("documents", "DocumentReference/%2e%2e/Observation?category=laboratory", "must be DocumentReference"),
        ("documents", "DocumentReference/123", "must be DocumentReference"),
        ("documents", "DocumentReference/$docref/x", "must be DocumentReference"),
        ("documents", "DocumentReference?date=ge2020-01-01&date=le2020-12-31", "more than once"),
    ],
)
def test_a_search_that_could_leave_its_row_or_be_sent_otherwise_is_refused(row_id, query, message):
    with pytest.raises(ValueError, match=message):
        check_query_override(row_id, query)


def test_the_builder_drops_an_override_it_refuses_and_pulls_the_rows_own_search(caplog):
    with caplog.at_level(logging.WARNING):
        settings = vendor_settings(
            vendor_name="x",
            client_id="c",
            query_overrides={"documents": "Observation", "retired-row": "Goal", "labs": "Observation"},
        )
    assert row(settings, "documents") == next(q for q in USCDI_PROFILE.queries if q.id == "documents")
    assert row(settings, "labs").query == "Observation"  # the good one still applies
    assert "'documents'" in caplog.text and "'retired-row'" in caplog.text and "Observation" not in caplog.text


def test_the_row_says_how_the_token_request_authenticates():
    from patient_access.core.credentials import AuthMethod, AuthMethodName

    signed = (AuthMethod(method=AuthMethodName.PRIVATE_KEY_JWT, kid="k1", alg="RS384"),)
    assert vendor_settings(vendor_name="x", client_id="c", methods=signed).registration.methods == signed
    assert vendor_settings(vendor_name="x", client_id="c").registration.methods[0].method is AuthMethodName.PUBLIC
