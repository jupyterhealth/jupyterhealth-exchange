"""Phase 3 as plain functions over values; JHE's views are thin adapters.

The launch is one step, answering an `UpstreamAuth`: the authorize URL and the attempt's state.
The callback is three, which the view composes with its own checks in between:

    attempt = begin_callback(state, attempts)            consumes the attempt (single use)
        view: this browser launched the attempt (a cookie set at launch), and a pull can still
        be created and delivered, else stop (the code is unspent)
    token = exchange_code(attempt, code=..., ...)        the only call to the EHR
        view, in one transaction with the next step: its own records for the pull (the
        FhirSource), and the job's participant
    job = create_job(attempt, token, participant, ...)   the job row; dispatched after commit

`begin_callback` must commit on its own, before the view's check: in a transaction with the
later steps, any later failure would roll the consume back and make the attempt usable again.
Only the view's records and `create_job` share a transaction.

The selection and the vendor's settings arrive as values: the view resolves them from JHE's
tables (`core.patient_access.directory`) and raises `FlowError(UNKNOWN_SELECTION)` or
`FlowError(NOT_CONFIGURED)` itself when it cannot. Every failure here raises `FlowError`, whose
message is safe to show the patient and whose `kind` says what happened.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import requests
from pydantic import SecretStr

from .credentials import PUBLIC_ONLY, Keyring
from .interfaces import AuthAttemptStore, JobDispatcher, JobStore
from .log import log
from .models import AuthAttempt, Credentials, Delivery, Job, Participant, Selection, Source, TokenResponse, Value
from .puller import plan_outcomes
from .smart import ATTEMPT_TTL, SmartError, authorize_url, choose_method, discover, exchange, pkce_pair
from .source_settings import SourceSettings
from .vocab import BackendName

if TYPE_CHECKING:
    from .connections import Connections


class FlowErrorKind(StrEnum):
    UNKNOWN_SELECTION = "unknown_selection"  # raised by the view: the picker id names nothing
    NOT_CONFIGURED = "not_configured"  # raised by the view: the vendor row has no client id
    SIGN_IN_UNAVAILABLE = "sign_in_unavailable"  # discovery or the token endpoint failed
    ATTEMPT_INVALID = "attempt_invalid"  # unknown, expired or used state
    DECLINED = "declined"  # the EHR returned an error, e.g. access_denied
    NO_CODE = "no_code"
    SERVICE_FAULT = "service_fault"  # raised by the view: a fault in JHE itself, not the hospital


class FlowError(Exception):
    def __init__(self, kind: FlowErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class UpstreamAuth(Value):
    """A launch's answer: where to send the browser, and the state of the attempt just recorded.
    The state is in the URL too; it is given here so that a caller keying something of its own
    on the attempt (a cookie, say) does not parse it back out."""

    authorize_url: str
    state: str


def start_upstream_auth(
    *,
    patient_id: int,
    data_source_id: int,
    callback_cookie_sha256: str,
    selection: Selection,
    settings: SourceSettings,
    scopes: tuple[str, ...],
    scopes_declined: tuple[str, ...],
    redirect_uri: str,
    attempts: AuthAttemptStore,
    http: requests.Session,
    clock: Callable[[], datetime],
    allow_http: bool = False,
    keyring: Keyring = PUBLIC_ONLY,
) -> UpstreamAuth:
    """Discover, choose how this client authenticates, record the attempt, return the authorize
    URL to send the browser to and the attempt's state. `allow_http`: accept an http authorize
    endpoint (development only)."""
    endpoint = selection.endpoint
    try:
        config = discover(endpoint.iss, http, settings.fetch.timeout_seconds, allow_http)
    except SmartError as e:
        # The directory's id for the endpoint and what it answered, so an operator can tell a
        # hospital that is down from one whose base URL is wrong. Never the URL's query or body.
        log.warning("launch refused: endpoint %s (%s) discovery failed, %s", endpoint.id, endpoint.vendor, e.detail)
        raise FlowError(FlowErrorKind.SIGN_IN_UNAVAILABLE, str(e)) from e
    try:
        method = choose_method(settings.registration, keyring, config)
    except SmartError as e:
        log.warning("launch refused: endpoint %s (%s), %s", endpoint.id, endpoint.vendor, e.detail)
        kind = FlowErrorKind.NOT_CONFIGURED if e.cause == "credentials" else FlowErrorKind.SIGN_IN_UNAVAILABLE
        raise FlowError(kind, str(e)) from e
    verifier, challenge = pkce_pair()
    now = clock()
    attempt = AuthAttempt(
        state=secrets.token_urlsafe(32),
        code_verifier=SecretStr(verifier),
        patient_id=patient_id,
        data_source_id=data_source_id,
        callback_cookie_sha256=callback_cookie_sha256,
        selection=selection,
        scopes=settings.scopes(scopes),
        scopes_declined=tuple(map(settings.registration.spelled, scopes_declined)),
        redirect_uri=redirect_uri,
        token_endpoint=config.token_endpoint,
        created_at=now,
        expires_at=now + ATTEMPT_TTL,
        scope_version=settings.registration.scope_version,
        pkce_advertised=config.pkce_s256,
        type_choice=settings.type_choice,
        auth_method=method.method,
        key_id=method.kid,
    )
    attempts.create(attempt)
    # The URL itself is never logged (its query carries the state and the PKCE challenge); what
    # it asks for is: the endpoint and the exact scope string sent.
    log.info(
        "launch %s via %s (scopes %s, %s): scope=%r declined=%r",
        endpoint.vendor,
        config.authorization_endpoint,
        settings.registration.scope_version,
        method.method,
        " ".join(attempt.scopes),
        " ".join(attempt.scopes_declined),
    )
    return UpstreamAuth(
        authorize_url=authorize_url(config, settings.registration, attempt, challenge), state=attempt.state
    )


def begin_callback(state: str, attempts: AuthAttemptStore) -> AuthAttempt:
    try:
        return attempts.consume(state)
    except KeyError:
        raise FlowError(
            FlowErrorKind.ATTEMPT_INVALID,
            "This sign-in has expired or was already used. Please start again from your invitation link.",
        ) from None


def exchange_code(
    attempt: AuthAttempt,
    *,
    code: str | None,
    error: str | None,
    settings: SourceSettings,
    http: requests.Session,
    clock: Callable[[], datetime],
    keyring: Keyring = PUBLIC_ONLY,
) -> TokenResponse:
    """The EHR's answer turned into a token, authenticated the way the launch chose. `error` is
    the callback's `error` parameter; its description is not shown, since the EHR wrote it."""
    if error:
        raise FlowError(
            FlowErrorKind.DECLINED,
            "Sign-in at your healthcare organization did not complete, so nothing was shared.",
        )
    if not code:
        raise FlowError(FlowErrorKind.NO_CODE, "Your healthcare organization did not complete the sign-in.")
    try:
        return exchange(attempt, code, settings.registration, keyring, http, clock, settings.fetch.timeout_seconds)
    except SmartError as e:
        endpoint = attempt.selection.endpoint
        log.warning("token exchange failed: endpoint %s (%s), %s", endpoint.id, endpoint.vendor, e.detail)
        raise FlowError(FlowErrorKind.SIGN_IN_UNAVAILABLE, str(e)) from e


def create_job(
    attempt: AuthAttempt,
    token: TokenResponse,
    participant: Participant,
    *,
    settings: SourceSettings,
    backends: tuple[BackendName, ...],
    jobs: JobStore,
    dispatcher: JobDispatcher,
    clock: Callable[[], datetime],
    connections: Connections | None = None,
) -> Job:
    """The job row, with the EHR token encrypted at rest by the store, and its dispatch.
    `backends`: the storage backends enabled now, in delivery order; the job records them, so a
    switch flipped while it runs does not change what this pull delivers to. With `connections`,
    a refresh token the EHR issued is kept as the job's connection."""
    if not backends:
        raise ValueError("a job needs at least one storage backend")
    connection_id = connections.open(attempt, token, participant) if connections is not None else None
    job = jobs.create(
        Job(
            id="",
            participant=participant,
            source=Source.of(attempt, token),
            credentials=Credentials(ehr_access_token=token.access_token),
            token_expires_at=token.expires_at,
            outcomes=plan_outcomes(settings, attempt.scopes, token.scopes_granted),
            deliveries=[Delivery(backend=b) for b in backends],
            connection_id=connection_id,
            created_at=clock(),
        )
    )
    dispatcher.dispatch(job.id)
    return job
