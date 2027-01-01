"""Connections: the refresh token kept at the callback, renewal within a pull, a repeat pull after
a failed one (and only then), and the end of a connection (refused, withdrawn, replaced)."""

import dataclasses
import json
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
import requests
import responses
from pydantic import SecretStr

from patient_access.core import smart
from patient_access.core.client import FhirClient, Unauthorized, UrlPolicy
from patient_access.core.connections import MAX_RETRIES, Connections
from patient_access.core.credentials import AuthMethod, AuthMethodName, Keyring, NoSecrets
from patient_access.core.flow import create_job
from patient_access.core.interfaces import ConsentWithdrawn
from patient_access.core.models import ConnectionStatus, JobStatus, Source
from patient_access.core.pipeline import Deps, run_job
from patient_access.core.vocab import BackendName
from patient_access.dispatch.inline import InlineDispatcher
from patient_access.testing.memory import MemoryBackend, MemoryConnectionStore, MemoryJobStore, MemorySpool

from .helpers import ISS, Clock, attempt, job, participant, settings, source_settings, token

TOKEN = "https://ehr.example.org/token"
REVOKE = "https://ehr.example.org/revoke"
JWT = AuthMethod(method=AuthMethodName.PRIVATE_KEY_JWT, kid="k1", alg="RS384")


class Keys:
    def kids(self):
        return frozenset({"k1"})

    def public_jwks(self):
        return {"keys": []}

    def sign(self, kid, claims, alg):
        return f"signed:{kid}:{alg}:{claims['aud']}"


KEYRING = Keyring(Keys(), NoSecrets())


def confidential_settings(source=None):
    s = source_settings()
    return s.model_copy(update={"registration": s.registration.model_copy(update={"methods": (JWT,)})})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Retries really sleep; the tests do not wait for them."""
    from patient_access.core import client as client_module

    monkeypatch.setattr(client_module.time, "sleep", lambda s: None)


@pytest.fixture
def ehr():
    smart.clear_discovery_cache()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.add(
            responses.GET,
            f"{ISS}/.well-known/smart-configuration",
            json={
                "authorization_endpoint": "https://ehr.example.org/authorize",
                "token_endpoint": TOKEN,
                "revocation_endpoint": REVOKE,
            },
        )
        rsps.add(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
        rsps.add(
            responses.GET,
            f"{ISS}/Observation",
            json={"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Observation", "id": "o1"}}]},
        )
        yield rsps
    smart.clear_discovery_cache()


def refreshed(rsps, refresh_token=None, status=200, body=None):
    payload = body or {"access_token": "renewed", "token_type": "Bearer", "expires_in": 570}
    if refresh_token:
        payload = payload | {"refresh_token": refresh_token}
    rsps.add(responses.POST, TOKEN, status=status, json=payload)


def posts(rsps, url):
    return [parse_qs(c.request.body) for c in rsps.calls if c.request.method == "POST" and c.request.url == url]


def backends():
    return (BackendName.S3,)


class World:
    def __init__(self, consent=None, **job_overrides):
        self.clock = Clock()
        self.jobs = MemoryJobStore(self.clock)
        self.store = MemoryConnectionStore(self.clock)
        self.spool = MemorySpool()
        self.s3 = MemoryBackend(BackendName.S3, clock=self.clock)
        self.connections = Connections(
            store=self.store,
            source_settings=confidential_settings,
            keyring=KEYRING,
            http=requests.Session(),
            clock=self.clock,
        )
        self.deps = Deps(
            jobs=self.jobs,
            spool=self.spool,
            settings_provider=settings,
            source_settings=confidential_settings,
            backends=lambda name, s: self.s3,
            consent=consent or (lambda j: j.participant),
            url_policy=UrlPolicy(),
            clock=self.clock,
            connections=self.connections,
        )
        a = attempt(auth_method=AuthMethodName.PRIVATE_KEY_JWT, key_id="k1")
        conn_id = self.connections.open(a, token(refresh_token=SecretStr("rt-1")), participant())
        self.conn_id = conn_id
        self.job = self.jobs.create(job(source=Source.of(a, token()), connection_id=conn_id, **job_overrides))
        self.dispatched = []

    def run(self, job_id=None):
        return run_job(self.jobs.lease_for(job_id or self.job.id), self.deps).job

    def connection(self):
        return self.store.get(self.conn_id)

    def start_due(self):
        return self.connections.start_due(self.jobs, InlineDispatcher(self.dispatched.append), backends)


# --- the token endpoint ----------------------------------------------------------------------


def test_the_callback_keeps_the_refresh_token_the_ehr_issued(ehr):
    ehr.add(
        responses.POST,
        TOKEN,
        json={"access_token": "t", "token_type": "Bearer", "patient": "p1", "refresh_token": "rt", "id_token": "x"},
    )
    a = attempt(token_endpoint=TOKEN)
    got = smart.exchange(a, "code", source_settings().registration, KEYRING, requests.Session(), Clock())
    assert got.refresh_token.get_secret_value() == "rt" and "rt" not in repr(got)


def test_a_refresh_authenticates_as_the_launch_did_and_reads_a_rotated_token(ehr):
    refreshed(ehr, refresh_token="rt-2")
    source = Source.of(attempt(auth_method=AuthMethodName.PRIVATE_KEY_JWT, key_id="k1"), token())
    clock = Clock()
    got = smart.refresh(
        source, SecretStr("rt-1"), confidential_settings().registration, KEYRING, requests.Session(), clock
    )
    body = posts(ehr, TOKEN)[0]
    assert body["grant_type"] == ["refresh_token"] and body["refresh_token"] == ["rt-1"]
    assert body["client_assertion"] == [f"signed:k1:RS384:{TOKEN}"]
    assert got.access_token.get_secret_value() == "renewed" and got.refresh_token.get_secret_value() == "rt-2"
    assert got.expires_at == clock() + timedelta(seconds=570)


@pytest.mark.parametrize(
    ("status", "error", "refused"), [(400, "invalid_grant", True), (400, "invalid_client", False), (503, None, False)]
)
def test_only_invalid_grant_means_the_refresh_token_is_finished(ehr, status, error, refused):
    refreshed(ehr, status=status, body={"error": error} if error else {"oops": 1})
    source = Source.of(attempt(auth_method=AuthMethodName.PRIVATE_KEY_JWT, key_id="k1"), token())
    with pytest.raises(smart.SmartError) as e:
        smart.refresh(
            source, SecretStr("rt"), confidential_settings().registration, KEYRING, requests.Session(), Clock()
        )
    assert isinstance(e.value, smart.RefreshRefused) is refused


# --- renewal within a pull -------------------------------------------------------------------


def test_a_token_that_expires_mid_pull_is_renewed_and_the_pull_completes(ehr):
    w = World()

    def patient_then_expire(request):
        w.clock.advance(hours=2)
        return 200, {}, json.dumps({"resourceType": "Patient", "id": "p1"})

    ehr.remove(responses.GET, f"{ISS}/Patient/p1")
    ehr.add_callback(responses.GET, f"{ISS}/Patient/p1", callback=patient_then_expire)
    refreshed(ehr, refresh_token="rt-2")
    final = w.run()
    assert final.status is JobStatus.DONE
    observation = next(c for c in ehr.calls if "/Observation" in c.request.url)
    assert observation.request.headers["Authorization"] == "Bearer renewed"
    conn = w.connection()
    assert conn.refresh_token.get_secret_value() == "rt-2"  # rotated
    assert conn.status is ConnectionStatus.ACTIVE and conn.retries == 0  # kept after success


def test_a_token_expired_before_the_fetch_is_renewed_not_failed(ehr):
    w = World()
    w.clock.advance(hours=2)
    refreshed(ehr)  # not rotated: the old refresh token stays
    assert w.run().status is JobStatus.DONE
    assert w.connection().refresh_token.get_secret_value() == "rt-1"


def test_a_refused_refresh_ends_the_connection_and_asks_the_patient_to_connect_again(ehr):
    w = World()
    w.clock.advance(hours=2)
    refreshed(ehr, status=400, body={"error": "invalid_grant"})
    final = w.run()
    assert final.status is JobStatus.FAILED and final.failure_kind.value == "reconnect"
    conn = w.connection()
    assert conn.status is ConnectionStatus.ENDED and conn.refresh_token is None and conn.next_retry_at is None


# --- a repeat pull after a failed one --------------------------------------------------------


def test_a_failed_pull_is_repeated_by_the_sweep_once_due(ehr):
    w = World()
    ehr.replace(responses.GET, f"{ISS}/Patient/p1", status=401)
    failed = w.run()
    assert failed.status is JobStatus.FAILED and failed.failure_kind.value == "retry_later"
    assert w.connection().retries == 1 and w.connection().next_retry_at == w.clock() + timedelta(minutes=5)

    assert w.start_due() == 0  # not yet
    w.clock.advance(minutes=5)
    ehr.replace(responses.GET, f"{ISS}/Patient/p1", json={"resourceType": "Patient", "id": "p1"})
    refreshed(ehr)
    assert w.start_due() == 1 and w.start_due() == 0  # taken once
    repeat = w.jobs.get(w.dispatched[0])
    assert repeat.retry_of == failed.id and repeat.connection_id == w.conn_id
    assert repeat.credentials.ehr_access_token is None
    assert [o.status for o in repeat.outcomes] == [o.status for o in w.job.outcomes]
    done = w.run(repeat.id)
    assert done.status is JobStatus.DONE
    assert w.connection().retries == 0 and w.connection().last_job_id == done.id


def test_repeat_pulls_stop_after_the_last_one_and_the_patient_is_asked_to_reconnect(ehr):
    w = World()
    ehr.replace(responses.GET, f"{ISS}/Patient/p1", status=401)
    refreshed(ehr)
    kinds = [w.run().failure_kind.value]
    for _ in range(MAX_RETRIES):
        w.clock.advance(hours=3)
        w.start_due()
        kinds.append(w.run(w.dispatched[-1]).failure_kind.value)
    assert kinds == ["retry_later"] * MAX_RETRIES + ["reconnect"]
    w.clock.advance(hours=3)
    assert w.start_due() == 0
    assert w.connection().status is ConnectionStatus.ACTIVE  # kept until the EHR refuses it


def test_a_failure_a_repeat_cannot_fix_is_not_repeated(ehr):
    def gone(source):
        raise KeyError(source.vendor)

    w = World()
    w.deps = dataclasses.replace(w.deps, source_settings=gone)
    final = w.run()
    assert final.failure_kind.value == "contact_study" and w.connection().next_retry_at is None


def test_a_repeat_pull_checks_consent_before_touching_the_ehr(ehr):
    refusals = []

    def consent(j):
        if j.retry_of:
            refusals.append(j.id)
            raise ConsentWithdrawn("You are no longer sharing your records with this study.")
        return j.participant

    w = World(consent=consent)
    ehr.replace(responses.GET, f"{ISS}/Patient/p1", status=401)
    w.run()
    w.clock.advance(minutes=5)
    w.start_due()
    calls = len(ehr.calls)
    final = w.run(w.dispatched[0])
    assert final.failure_kind.value == "consent_withdrawn" and refusals == [final.id]
    assert len(ehr.calls) == calls  # no refresh, no fetch
    assert w.connection().status is ConnectionStatus.ENDING  # the sweep revokes it


# --- ending ----------------------------------------------------------------------------------


def test_an_ended_connection_is_revoked_at_the_ehr_by_the_sweep(ehr):
    w = World()
    w.connections.end(w.conn_id, "consent withdrawn")
    assert w.connections.renew(w.conn_id) is None  # unusable at once
    ehr.add(responses.POST, REVOKE, status=200)
    assert w.connections.revoke_ended() == 1
    body = posts(ehr, REVOKE)[0]
    assert body["token"] == ["rt-1"] and body["token_type_hint"] == ["refresh_token"]
    assert body["client_assertion"] == [f"signed:k1:RS384:{TOKEN}"]
    conn = w.connection()
    assert conn.status is ConnectionStatus.ENDED and conn.refresh_token is None


def test_a_revocation_the_ehr_cannot_take_now_is_tried_again(ehr):
    w = World()
    (conn,) = w.connections.active_for(w.job.participant.patient_id)
    w.connections.end(conn.id, "patient deleted")
    ehr.add(responses.POST, REVOKE, status=503)
    assert w.connections.revoke_ended() == 0 and w.connection().status is ConnectionStatus.ENDING
    w.clock.advance(days=2)
    assert w.connections.revoke_ended() == 1 and w.connection().refresh_token is None  # given up on


def test_create_job_keeps_a_connection_and_a_new_sign_in_replaces_the_old_one(ehr):
    clock = Clock()
    store = MemoryConnectionStore(clock)
    connections = Connections(
        store=store, source_settings=confidential_settings, keyring=KEYRING, http=requests.Session(), clock=clock
    )
    jobs = MemoryJobStore(clock)

    def make(refresh):
        return create_job(
            attempt(),
            token(refresh_token=SecretStr(refresh) if refresh else None),
            participant(),
            settings=confidential_settings(),
            backends=backends(),
            jobs=jobs,
            dispatcher=InlineDispatcher(lambda _: None),
            clock=clock,
            connections=connections,
        )

    first, second, without = make("rt-1"), make("rt-2"), make(None)
    assert first.connection_id and second.connection_id and without.connection_id is None
    old = store.get(first.connection_id)
    assert old.status is ConnectionStatus.ENDED and old.refresh_token is None and not old.revoke
    assert store.get(second.connection_id).usable


# --- a token that runs out during a slow request ------------------------------------------------


def test_a_401_from_a_token_that_ran_out_mid_request_is_renewed_and_asked_again(ehr):
    w = World()
    ehr.remove(responses.GET, f"{ISS}/Observation")
    ehr.add(responses.GET, f"{ISS}/Observation", status=401)
    ehr.add(
        responses.GET,
        f"{ISS}/Observation",
        json={"resourceType": "Bundle", "entry": [{"resource": {"resourceType": "Observation", "id": "o1"}}]},
    )
    refreshed(ehr)
    final = w.run()
    assert final.status is JobStatus.DONE
    observations = [c for c in ehr.calls if "/Observation" in c.request.url]
    assert observations[-1].request.headers["Authorization"] == "Bearer renewed"


def test_a_token_the_ehr_keeps_refusing_ends_the_pull_after_the_retries(ehr):
    w = World()
    ehr.remove(responses.GET, f"{ISS}/Patient/p1")
    ehr.add(responses.GET, f"{ISS}/Patient/p1", status=401)
    refreshed(ehr)
    final = w.run()
    retries = confidential_settings().fetch.max_retries
    assert final.status is JobStatus.FAILED and len(posts(ehr, TOKEN)) == 1 + retries


def test_the_token_is_renewed_a_requests_length_before_it_expires():
    clock = Clock()
    renewals = []

    def renew():
        renewals.append(clock())
        return SecretStr("new"), clock() + timedelta(seconds=570)

    profile = confidential_settings().fetch  # 300-second requests
    client = FhirClient(
        ISS, SecretStr("t"), profile, clock() + timedelta(seconds=570), clock, policy=UrlPolicy(), renew=renew
    )
    clock.advance(seconds=200)
    client.ensure_valid()
    assert renewals == []  # 370 s left: more than half the token's life is not spent waiting
    clock.advance(seconds=90)
    client.ensure_valid()
    assert renewals == [clock()]  # 280 s left, under half of 570: renewed


# --- retries inside the client, the token renewed between tries -------------------------------


def renewing_client(clock, lifetime=570):
    issued = []

    def renew():
        issued.append(f"t{len(issued) + 1}")
        return SecretStr(issued[-1]), clock() + timedelta(seconds=lifetime)

    client = FhirClient(
        ISS,
        SecretStr("t0"),
        confidential_settings().fetch,
        clock() + timedelta(seconds=lifetime),
        clock,
        policy=UrlPolicy(),
        renew=renew,
    )
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock.advance(seconds=seconds)

    client.sleep = sleep
    return client, issued, waits


def test_a_retry_loop_longer_than_the_token_renews_it_between_tries():
    clock = Clock()
    client, issued, waits = renewing_client(clock)
    seen = []

    def slow_gateway(request):
        seen.append(request.headers["Authorization"])
        clock.advance(seconds=240)  # Oracle's gateway gives up after about 4 minutes
        if len(seen) < 4:
            return 504, {}, "{}"
        return 200, {}, json.dumps({"resourceType": "Bundle"})

    with responses.RequestsMock() as rsps:
        rsps.add_callback(responses.GET, f"{ISS}/Immunization", callback=slow_gateway)
        r = client.get("Immunization", {"patient": "p1"})
    assert r.status_code == 200 and waits == [5.0, 10.0, 20.0]
    assert len(set(seen)) > 1 and issued  # later tries carried a renewed token


def test_401s_renew_and_retry_until_the_retries_run_out():
    clock = Clock()
    client, issued, waits = renewing_client(clock)
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, f"{ISS}/Condition", status=401)
        rsps.add(responses.GET, f"{ISS}/Condition", status=401)
        rsps.add(responses.GET, f"{ISS}/Condition", json={"resourceType": "Bundle"})
        assert client.get("Condition").status_code == 200 and issued == ["t1", "t2"] and waits == [5.0]
        rsps.add(responses.GET, f"{ISS}/Procedure", status=401)
        with pytest.raises(Unauthorized):
            client.get("Procedure")
    assert len(waits) == 1 + client.profile.max_retries


def test_without_renewal_the_session_keeps_its_own_retries():
    client = FhirClient(ISS, SecretStr("t"), source_settings().fetch, None, Clock(), policy=UrlPolicy())
    retry = client.http.get_adapter(ISS).max_retries
    assert retry.status is None and retry.read is None
    renewing, _, _ = renewing_client(Clock())
    assert renewing.http.get_adapter(ISS).max_retries.status == 0
