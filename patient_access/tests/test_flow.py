"""Phase 3: the launch and the three-step callback, against a fake authorization server."""

import logging
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import responses

from patient_access.core.flow import (
    FlowError,
    FlowErrorKind,
    begin_callback,
    create_job,
    exchange_code,
    start_upstream_auth,
)
from patient_access.core.interfaces import state_sha256
from patient_access.core.models import DeliveryStatus, OutcomeStatus
from patient_access.core.smart import clear_discovery_cache
from patient_access.core.source_settings import ScopeVersion
from patient_access.core.vocab import AuthMethodName, BackendName
from patient_access.dispatch.inline import InlineDispatcher
from patient_access.testing.memory import MemoryAttemptStore, MemoryJobStore

from .helpers import COOKIE_SHA256, ISS, SELECTION, Clock, participant, source_settings

AUTHORIZE = "https://ehr.example.org/authorize"
TOKEN = "https://ehr.example.org/token"


@pytest.fixture(autouse=True)
def discovery():
    clear_discovery_cache()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(
            responses.GET,
            f"{ISS}/.well-known/smart-configuration",
            json={
                "authorization_endpoint": AUTHORIZE,
                "token_endpoint": TOKEN,
                "code_challenge_methods_supported": ["S256"],
            },
        )
        yield rsps
    clear_discovery_cache()


def launch(attempts, clock, settings=None):
    return start_upstream_auth(
        patient_id=40001,
        data_source_id=3,
        callback_cookie_sha256=COOKIE_SHA256,
        selection=SELECTION,
        settings=settings or source_settings(),
        scopes=("patient/Observation.read",),
        scopes_declined=("patient/Condition.read",),
        redirect_uri="https://jhe.example.org/callback",
        attempts=attempts,
        http=requests.Session(),
        clock=clock,
    )


def state_of(url):
    """The state the launch put in the authorize URL: the only place it exists outside the browser."""
    return parse_qs(urlparse(url).query)["state"][0]


def test_launch_returns_an_authorize_url_and_records_the_attempt():
    clock, attempts = Clock(), MemoryAttemptStore(Clock())
    url = launch(attempts, clock)
    q = parse_qs(urlparse(url).query)
    assert url.startswith(AUTHORIZE)
    assert q["client_id"] == ["client-1"] and q["aud"] == [ISS] and q["code_challenge_method"] == ["S256"]
    assert q["scope"][0].split() == ["openid", "fhirUser", "launch/patient", "patient/Observation.read"]
    (attempt,) = attempts.attempts.values()
    # The store holds the state's SHA-256 as its key and the attempt without the state.
    assert list(attempts.attempts) == [state_sha256(q["state"][0])] and attempt.state == ""
    assert attempt.scopes_declined == ("patient/Condition.read",)
    assert attempt.expires_at == clock() + timedelta(minutes=10)
    assert (attempt.patient_id, attempt.data_source_id, attempt.callback_cookie_sha256) == (40001, 3, COOKIE_SHA256)


def test_a_v2_registration_spells_requested_and_declined_scopes_alike():
    """Epic, 2026-11-05: `requested` came out as `.rs` and `declined` as `.read` because only the
    requested list went through the registration's spelling."""
    base = source_settings()
    v2 = base.model_copy(
        update={"registration": base.registration.model_copy(update={"scope_version": ScopeVersion.V2})}
    )
    clock, attempts = Clock(), MemoryAttemptStore(Clock())
    url = launch(attempts, clock, settings=v2)
    assert parse_qs(urlparse(url).query)["scope"][0].split()[-1] == "patient/Observation.rs"
    (attempt,) = attempts.attempts.values()
    assert attempt.scopes_declined == ("patient/Condition.rs",)


def test_a_refused_discovery_is_a_sign_in_failure_logged_with_the_endpoint_and_status(discovery, caplog):
    """An operator can tell a hospital that is down from one whose base URL is wrong: the log
    names the directory's endpoint id and what it answered, never the URL's query or the body."""
    discovery.replace(
        responses.GET, f"{ISS}/.well-known/smart-configuration", status=503, body="MRN 12345 service down"
    )
    with caplog.at_level(logging.WARNING, logger="patient_access"), pytest.raises(FlowError) as e:
        launch(MemoryAttemptStore(), Clock())
    assert e.value.kind is FlowErrorKind.SIGN_IN_UNAVAILABLE and "503" in str(e.value)
    assert "endpoint b1 (Example Vendor) discovery failed, HTTP 503" in caplog.text
    assert "12345" not in caplog.text


def test_begin_callback_is_single_use_and_expires():
    clock = Clock()
    attempts = MemoryAttemptStore(clock)
    state = state_of(launch(attempts, clock))
    assert begin_callback(state, attempts).state == state
    with pytest.raises(FlowError) as e:
        begin_callback(state, attempts)  # replayed
    assert e.value.kind is FlowErrorKind.ATTEMPT_INVALID

    fresh = state_of(launch(attempts, clock))
    clock.advance(minutes=11)
    with pytest.raises(FlowError):
        begin_callback(fresh, attempts)
    with pytest.raises(FlowError):
        begin_callback("unknown", attempts)


def consumed_attempt(clock):
    attempts = MemoryAttemptStore(clock)
    return begin_callback(state_of(launch(attempts, clock)), attempts)


def exchange(attempt, clock, **kwargs):
    values = {"code": "code-1", "error": None, "settings": source_settings(), "http": requests.Session()} | kwargs
    return exchange_code(attempt, clock=clock, **values)


def test_exchange_posts_the_code_with_the_verifier_as_a_public_client(discovery):
    discovery.add(
        responses.POST,
        TOKEN,
        json={
            "access_token": "ehr-token",
            "token_type": "Bearer",
            "patient": "p1",
            "scope": "openid patient/Observation.read",
            "expires_in": 600,
        },
    )
    clock = Clock()
    attempt = consumed_attempt(clock)
    token = exchange(attempt, clock)
    body = parse_qs(discovery.calls[-1].request.body)
    assert body["client_id"] == ["client-1"] and body["code"] == ["code-1"]
    assert body["code_verifier"] == [attempt.code_verifier.get_secret_value()]
    assert "client_secret" not in body and "client_assertion" not in body
    assert "Authorization" not in discovery.calls[-1].request.headers
    assert token.patient == "p1" and token.access_token.get_secret_value() == "ehr-token"
    assert token.expires_at == clock() + timedelta(seconds=600)
    assert "ehr-token" not in repr(token)


@pytest.mark.parametrize(
    ("code", "error", "kind"),
    [(None, "access_denied", FlowErrorKind.DECLINED), (None, None, FlowErrorKind.NO_CODE)],
)
def test_a_declined_or_codeless_callback_never_reaches_the_ehr(discovery, code, error, kind):
    with pytest.raises(FlowError) as e:
        exchange(consumed_attempt(Clock()), Clock(), code=code, error=error)
    assert e.value.kind is kind
    assert not any(c.request.method == "POST" for c in discovery.calls)


def test_a_refused_exchange_is_a_flow_error_without_the_ehrs_text(discovery, caplog):
    discovery.add(responses.POST, TOKEN, status=400, json={"error": "invalid_grant", "error_description": "for MRN 1"})
    with caplog.at_level(logging.WARNING, logger="patient_access"), pytest.raises(FlowError) as e:
        exchange(consumed_attempt(Clock()), Clock())
    assert e.value.kind is FlowErrorKind.SIGN_IN_UNAVAILABLE and "MRN" not in str(e.value)
    assert "token exchange failed: endpoint b1 (Example Vendor), HTTP 400" in caplog.text
    assert "MRN" not in caplog.text


def test_create_job_plans_outcomes_and_dispatches(discovery):
    discovery.add(
        responses.POST,
        TOKEN,
        json={"access_token": "t", "token_type": "bearer", "patient": "p1", "scope": "openid patient/Observation.read"},
    )
    clock = Clock()
    attempt = consumed_attempt(clock)
    token = exchange(attempt, clock)
    jobs, dispatched = MemoryJobStore(clock), []
    job = create_job(
        attempt,
        token,
        participant(),
        settings=source_settings(),
        backends=(BackendName.JHE, BackendName.S3),
        jobs=jobs,
        dispatcher=InlineDispatcher(dispatched.append),
        clock=clock,
    )
    assert dispatched == [job.id]
    stored = jobs.get(job.id)
    assert stored.credentials.ehr_access_token.get_secret_value() == "t"
    assert stored.source.ehr_patient_id == "p1" and stored.source.facility_name == "Example Clinic"
    assert stored.source.auth_method is AuthMethodName.PUBLIC
    assert stored.participant == participant()
    assert stored.backends == (BackendName.JHE, BackendName.S3)
    assert all(d.status is DeliveryStatus.PENDING and d.attempts == 0 for d in stored.deliveries)
    statuses = {o.label: o.status for o in stored.outcomes}
    assert statuses["Labs"] is OutcomeStatus.PENDING and statuses["Conditions"] is OutcomeStatus.NOT_REQUESTED


# --- the token response, strictly ------------------------------------------------------------


def exchanged(discovery, **body):
    discovery.add(responses.POST, TOKEN, json={"access_token": "t", "token_type": "Bearer", "patient": "p1"} | body)
    clock = Clock()
    return exchange(consumed_attempt(clock), clock), clock


@pytest.mark.parametrize(
    ("expires_in", "seconds"),
    [(600, 600), (299.5, 299.5), ("3600.0", 3600), ("600", 600), (None, 3600), ("soon", 3600), ("nan", 3600), (-5, 0)],
)
def test_expires_in_is_read_as_a_number(discovery, expires_in, seconds):
    token, clock = exchanged(discovery, expires_in=expires_in)
    assert token.expires_at == clock() + timedelta(seconds=seconds)


@pytest.mark.parametrize(
    "body",
    [
        {"token_type": "mac"},  # not a bearer token
        {"token_type": None},  # missing: RFC 6749 requires it
        {"patient": 12345},  # not a string id
        {"patient": ""},
    ],
)
def test_a_token_response_we_cannot_use_is_a_sign_in_failure(discovery, body):
    with pytest.raises(FlowError) as e:
        exchanged(discovery, **body)
    assert e.value.kind is FlowErrorKind.SIGN_IN_UNAVAILABLE


def test_the_bearer_token_type_is_matched_case_insensitively(discovery):
    token, _ = exchanged(discovery, token_type="bearer")
    assert token.patient == "p1"


# --- the authorize URL and discovery ---------------------------------------------------------


def test_the_pkce_challenge_is_s256_of_the_stored_verifier():
    import base64
    import hashlib

    clock, attempts = Clock(), MemoryAttemptStore(Clock())
    q = parse_qs(urlparse(launch(attempts, clock)).query)
    (attempt,) = attempts.attempts.values()
    digest = hashlib.sha256(attempt.code_verifier.get_secret_value().encode()).digest()
    assert q["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]


def test_an_authorize_endpoint_with_its_own_query_keeps_it(discovery):
    discovery.replace(
        responses.GET,
        f"{ISS}/.well-known/smart-configuration",
        json={"authorization_endpoint": f"{AUTHORIZE}?tenant=t1", "token_endpoint": TOKEN},
    )
    url = launch(MemoryAttemptStore(Clock()), Clock())
    q = parse_qs(urlparse(url).query)
    assert url.count("?") == 1 and q["tenant"] == ["t1"] and q["client_id"] == ["client-1"]


@pytest.mark.parametrize(
    "endpoint", ["http://ehr.example.org/authorize", "//evil.example/authorize", "javascript:alert(1)", "/authorize"]
)
def test_the_authorize_endpoint_must_be_absolute_https(discovery, endpoint):
    discovery.replace(
        responses.GET,
        f"{ISS}/.well-known/smart-configuration",
        json={"authorization_endpoint": endpoint, "token_endpoint": TOKEN},
    )
    with pytest.raises(FlowError) as e:
        launch(MemoryAttemptStore(Clock()), Clock())
    assert e.value.kind is FlowErrorKind.SIGN_IN_UNAVAILABLE


@pytest.mark.parametrize("body", [[], "text", 7, None], ids=["array", "string", "number", "null"])
def test_a_discovery_document_that_is_not_an_object_is_sign_in_unavailable(discovery, body):
    # A 200 with JSON of another shape is the server's fault, not ours: "sign-in unavailable",
    # logged as unreadable, never a JHE fault.
    discovery.replace(responses.GET, f"{ISS}/.well-known/smart-configuration", json=body)
    with pytest.raises(FlowError) as e:
        launch(MemoryAttemptStore(Clock()), Clock())
    assert e.value.kind is FlowErrorKind.SIGN_IN_UNAVAILABLE


def test_an_authorization_server_on_another_host_is_trusted():
    """SMART allows the authorization server on a different host from the FHIR server."""
    from patient_access.core.smart import SmartConfiguration

    config = SmartConfiguration.parse(
        ISS, {"authorization_endpoint": "https://login.example.com/oauth2/authorize", "token_endpoint": TOKEN}
    )
    assert config.authorization_endpoint.startswith("https://login.example.com/")


def test_http_endpoints_are_allowed_only_when_the_host_says_so():
    from patient_access.core.smart import SmartConfiguration

    raw = {"authorization_endpoint": "http://localhost:9000/authorize", "token_endpoint": "http://localhost:9000/token"}
    with pytest.raises(ValueError):
        SmartConfiguration.parse(ISS, raw)
    assert SmartConfiguration.parse(ISS, raw, allow_http=True).authorization_endpoint.startswith("http://")


def test_discovery_is_cached_per_server_for_a_day(monkeypatch):
    from patient_access.core import smart

    now = [1000.0]
    monkeypatch.setattr(smart.time, "monotonic", lambda: now[0])
    clear_discovery_cache()
    config = {"authorization_endpoint": AUTHORIZE, "token_endpoint": TOKEN}
    other = "https://other.example.org/fhir"
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, f"{ISS}/.well-known/smart-configuration", json=config)
        rsps.add(responses.GET, f"{other}/.well-known/smart-configuration", json=config)
        session = requests.Session()
        smart.discover(ISS, session)
        smart.discover(ISS, session)  # a hit
        smart.discover(other, session)  # keyed per server
        assert len(rsps.calls) == 2
        now[0] += smart.DISCOVERY_TTL_SECONDS + 1
        smart.discover(ISS, session)  # expired: fetched again
        assert len(rsps.calls) == 3
    clear_discovery_cache()
