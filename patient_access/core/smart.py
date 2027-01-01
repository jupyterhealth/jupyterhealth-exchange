"""Phase 3: the SMART App Launch standalone flow, server side.

Discovery and PKCE are adapted from jupyterhealth/jupyter-smart-on-fhir auth.py (BSD-3). The
server holds state, verifier and tokens; the browser only ever sees the authorize redirect.

Client authentication: the registration lists methods in preference order; the launch takes the
first the deployment's Keyring can satisfy and records it on the attempt; the token exchange, and
every later refresh or revocation of the token it returns, authenticates the same way. Discovery
is a check, not the decider: a method the server does not list is logged and tried anyway.
"""

from __future__ import annotations

import base64
import hashlib
import math
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from pydantic import SecretStr

from .credentials import AuthMethod, AuthMethodName, CredentialError, Keyring
from .log import log
from .models import AuthAttempt, RenewedToken, Source, TokenResponse, Value
from .source_settings import ClientRegistration

ATTEMPT_TTL = timedelta(minutes=10)
ASSERTION_TTL_SECONDS = 300  # SMART: a client assertion's exp is at most 5 minutes out
DISCOVERY_TTL_SECONDS = 24 * 3600
DEFAULT_TIMEOUT = 300.0  # 10x for slow EHRs; temporary, until timeouts are set per vendor
NOT_SET_UP = "This service is not set up to connect to this organization yet."


class SmartError(Exception):
    """Phase 3 failed. The message is safe to show the patient; `status` is the HTTP status the
    server answered, when it answered, and `cause` names what went wrong for the log (an
    exception's type, "http", "unreadable"), never the server's words."""

    def __init__(self, message: str, *, cause: str, status: int | None = None) -> None:
        super().__init__(message)
        self.cause = cause
        self.status = status

    @property
    def detail(self) -> str:
        """For the log: `HTTP 503`, or the cause."""
        return f"HTTP {self.status}" if self.status is not None else self.cause


class SmartConfiguration(Value):
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    code_challenge_methods: frozenset[str] = frozenset()
    auth_methods: frozenset[str] = frozenset()
    signing_algs: frozenset[str] = frozenset()
    revocation_endpoint: str | None = None

    @property
    def pkce_s256(self) -> bool:
        return "S256" in self.code_challenge_methods

    @classmethod
    def parse(cls, iss: str, raw: object, allow_http: bool = False) -> SmartConfiguration:
        """The discovery document, as parsed from whatever the server sent. The authorization
        server may be on another host than the FHIR server (SMART allows it), so the endpoints
        are trusted as published; but the patient is sent to the authorize endpoint, so it must
        be an absolute https URL (http only when JHE allows it, i.e. in development). Raises
        ValueError for a document that is not an object or has no usable endpoints."""
        if not isinstance(raw, dict):
            raise ValueError("the discovery document is not an object")

        def strings(key: str) -> frozenset[str]:
            v = raw.get(key)
            return frozenset(x for x in v if isinstance(x, str)) if isinstance(v, list) else frozenset()

        for key in ("authorization_endpoint", "token_endpoint"):
            url = raw.get(key)
            parts = urlsplit(url) if isinstance(url, str) else None
            schemes = ("https", "http") if allow_http else ("https",)
            if parts is None or parts.scheme not in schemes or not parts.netloc:
                raise ValueError(f"{key} is not an absolute {' or '.join(schemes)} URL")
        return cls(
            issuer=iss,
            authorization_endpoint=str(raw["authorization_endpoint"]),
            token_endpoint=str(raw["token_endpoint"]),
            code_challenge_methods=strings("code_challenge_methods_supported"),
            auth_methods=strings("token_endpoint_auth_methods_supported"),
            signing_algs=strings("token_endpoint_auth_signing_alg_values_supported"),
            revocation_endpoint=_https_or_none(raw.get("revocation_endpoint"), allow_http),
        )


def _https_or_none(url: object, allow_http: bool) -> str | None:
    """An optional endpoint: kept when it is an absolute https URL (http in development), else
    left out rather than failing discovery."""
    parts = urlsplit(url) if isinstance(url, str) else None
    schemes = ("https", "http") if allow_http else ("https",)
    return str(url) if parts is not None and parts.scheme in schemes and parts.netloc else None


_cache: dict[str, tuple[float, SmartConfiguration]] = {}
_cache_lock = threading.Lock()


def discover(
    iss: str, http: requests.Session, timeout: float = DEFAULT_TIMEOUT, allow_http: bool = False
) -> SmartConfiguration:
    """`.well-known/smart-configuration`, cached per base URL for a day."""
    key = iss.rstrip("/")
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < DISCOVERY_TTL_SECONDS:
        return hit[1]
    # Without the trailing slash: some servers send iss with one and refuse the double slash.
    unreachable = "Could not reach this organization's sign-in service"
    try:
        r = http.get(f"{key}/.well-known/smart-configuration", headers={"Accept": "application/json"}, timeout=timeout)
    except requests.RequestException as e:
        raise SmartError(f"{unreachable} ({type(e).__name__}).", cause=type(e).__name__) from e
    if r.status_code != 200:
        raise SmartError(f"{unreachable} ({r.status_code}).", cause="http", status=r.status_code)
    try:
        config = SmartConfiguration.parse(iss, r.json(), allow_http)
    except (ValueError, KeyError, TypeError) as e:
        raise SmartError(f"{unreachable} ({type(e).__name__}).", cause="unreadable") from e
    with _cache_lock:
        _cache[key] = (now, config)
    return config


def clear_discovery_cache() -> None:
    with _cache_lock:
        _cache.clear()


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def choose_method(registration: ClientRegistration, keyring: Keyring, config: SmartConfiguration) -> AuthMethod:
    """The first method the deployment can satisfy, checked against what the server lists."""
    try:
        method = keyring.choose(registration.methods)
    except CredentialError as e:
        log.error("vendor %s: %s", registration.vendor, e)
        raise SmartError(NOT_SET_UP, cause="credentials") from e
    if config.auth_methods and method.method is not AuthMethodName.PUBLIC and method.method not in config.auth_methods:
        log.warning("%s does not list %s; trying it anyway", config.issuer, method.method)
    if (
        method.method is AuthMethodName.PRIVATE_KEY_JWT
        and config.signing_algs
        and method.alg not in config.signing_algs
    ):
        log.error("%s accepts %s for client assertions, not %s", config.issuer, sorted(config.signing_algs), method.alg)
        raise SmartError("This organization does not accept this service's sign-in key.", cause="signing_alg")
    return method


def authorize_url(
    config: SmartConfiguration, registration: ClientRegistration, attempt: AuthAttempt, challenge: str
) -> str:
    params = {
        "response_type": "code",
        "client_id": registration.client_id,
        "redirect_uri": attempt.redirect_uri,
        "scope": " ".join(attempt.scopes),
        "state": attempt.state,
        "aud": attempt.selection.endpoint.iss,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    # Merged into any query the endpoint already has (a tenant parameter, say), ours winning.
    parts = urlsplit(config.authorization_endpoint)
    query = dict(parse_qsl(parts.query, keep_blank_values=True)) | params
    return urlunsplit(parts._replace(query=urlencode(query)))


def assertion_claims(client_id: str, token_endpoint: str, now: int) -> dict[str, str | int]:
    """private_key_jwt per SMART: iss = sub = client id, aud = token endpoint, unique jti."""
    return {
        "iss": client_id,
        "sub": client_id,
        "aud": token_endpoint,
        "jti": secrets.token_urlsafe(24),
        "iat": now,
        "exp": now + ASSERTION_TTL_SECONDS,
    }


def _recorded_method(
    method: AuthMethodName, key_id: str | None, registration: ClientRegistration, keyring: Keyring
) -> AuthMethod:
    """The method chosen at launch, as the registration now describes it."""
    for m in registration.methods:
        if m.method == method and m.kid == key_id:
            return m
    log.warning("vendor %s: launch method no longer configured; choosing again", registration.vendor)
    return keyring.choose(registration.methods)


def client_auth(
    method_name: AuthMethodName,
    key_id: str | None,
    token_endpoint: str,
    registration: ClientRegistration,
    keyring: Keyring,
) -> tuple[dict[str, str], tuple[str, str] | None]:
    """The form fields and basic-auth pair that authenticate this client. Raises CredentialError
    when the deployment lacks the material."""
    method = _recorded_method(method_name, key_id, registration, keyring)
    match method.method:
        case AuthMethodName.PUBLIC:
            return {"client_id": registration.client_id}, None
        case AuthMethodName.CLIENT_SECRET_BASIC:
            return {}, (registration.client_id, keyring.secrets.get(method.secret or ""))
        case AuthMethodName.CLIENT_SECRET_POST:
            return {
                "client_id": registration.client_id,
                "client_secret": keyring.secrets.get(method.secret or ""),
            }, None
        case AuthMethodName.PRIVATE_KEY_JWT:
            claims = assertion_claims(registration.client_id, token_endpoint, int(time.time()))
            return {
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": keyring.keys.sign(method.kid or "", claims, method.alg),
            }, None


def _token_request(
    url: str, data: dict[str, str], auth: tuple[str, str] | None, http: requests.Session, timeout: float
) -> requests.Response:
    try:
        return http.post(url, data=data, auth=auth, headers={"Accept": "application/json"}, timeout=timeout)
    except requests.RequestException as e:
        raise SmartError(
            f"The organization's sign-in service did not respond ({type(e).__name__}).", cause=type(e).__name__
        ) from e


def _json_object(r: requests.Response) -> dict[str, object]:
    unreadable = "The organization's sign-in service sent an unreadable answer."
    try:
        body = r.json()
    except ValueError:
        raise SmartError(unreadable, cause="unreadable") from None
    if not isinstance(body, dict):
        raise SmartError(unreadable, cause="unreadable")
    return body


def _bearer(body: dict[str, object]) -> str:
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise SmartError("The organization did not return patient access.", cause="no_patient_access")
    token_type = body.get("token_type")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise SmartError("The organization returned a kind of access this service cannot use.", cause="token_type")
    return access_token


def _refresh_token(body: dict[str, object]) -> SecretStr | None:
    value = body.get("refresh_token")
    return SecretStr(value) if isinstance(value, str) and value else None


def exchange(
    attempt: AuthAttempt,
    code: str,
    registration: ClientRegistration,
    keyring: Keyring,
    http: requests.Session,
    clock: Callable[[], datetime],
    timeout: float = DEFAULT_TIMEOUT,
) -> TokenResponse:
    """POST the code with the PKCE verifier, authenticated the way the launch chose."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": attempt.redirect_uri,
        "code_verifier": attempt.code_verifier.get_secret_value(),
    }
    try:
        fields, auth = client_auth(attempt.auth_method, attempt.key_id, attempt.token_endpoint, registration, keyring)
    except CredentialError as e:
        log.error("vendor %s: %s", registration.vendor, e)
        raise SmartError(NOT_SET_UP, cause="credentials") from e
    r = _token_request(attempt.token_endpoint, {**data, **fields}, auth, http, timeout)
    if r.status_code != 200:
        raise SmartError(f"The organization refused the sign-in ({r.status_code}).", cause="http", status=r.status_code)
    body = _json_object(r)
    access_token = _bearer(body)
    patient = body.get("patient")
    if not isinstance(patient, str) or not patient:
        raise SmartError("The organization did not return patient access.", cause="no_patient_access")
    scope = body.get("scope")
    granted = tuple((scope if isinstance(scope, str) else " ".join(attempt.scopes)).split())
    # The id token is dropped here: a token we do not use must not be stored or logged. The
    # refresh token, when the EHR issued one, is kept (encrypted) by the connection store.
    return TokenResponse(
        access_token=SecretStr(access_token),
        expires_at=clock() + timedelta(seconds=_expires_in(body.get("expires_in"))),
        scopes_granted=granted,
        patient=patient,
        refresh_token=_refresh_token(body),
    )


class RefreshRefused(SmartError):
    """The EHR refused the refresh token for good (`invalid_grant`): expired, revoked, or the
    patient ended the app's access. Only a new sign-in helps."""


def refresh(
    source: Source,
    refresh_token: SecretStr,
    registration: ClientRegistration,
    keyring: Keyring,
    http: requests.Session,
    clock: Callable[[], datetime],
    *,
    allow_http: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> RenewedToken:
    """A new access token from the refresh token, authenticated the way the launch was. Raises
    RefreshRefused when the EHR refuses the token itself, SmartError for anything that may pass
    (the network, the EHR down, our own credentials)."""
    config = discover(source.iss, http, timeout, allow_http)
    try:
        fields, auth = client_auth(source.auth_method, source.key_id, config.token_endpoint, registration, keyring)
    except CredentialError as e:
        log.error("vendor %s: %s", registration.vendor, e)
        raise SmartError(
            "This service is not set up to connect to this organization any more.", cause="credentials"
        ) from e
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token.get_secret_value()}
    r = _token_request(config.token_endpoint, {**data, **fields}, auth, http, timeout)
    if r.status_code in (400, 401):
        try:
            error = r.json().get("error")
        except (ValueError, AttributeError):
            error = None
        if error == "invalid_grant":
            raise RefreshRefused(
                "The organization ended this service's access.", cause="invalid_grant", status=r.status_code
            )
    if r.status_code != 200:
        raise SmartError(
            f"The organization refused to renew access ({r.status_code}).", cause="http", status=r.status_code
        )
    body = _json_object(r)
    return RenewedToken(
        access_token=SecretStr(_bearer(body)),
        expires_at=clock() + timedelta(seconds=_expires_in(body.get("expires_in"))),
        refresh_token=_refresh_token(body),
    )


def revoke(
    source: Source,
    refresh_token: SecretStr,
    registration: ClientRegistration,
    keyring: Keyring,
    http: requests.Session,
    *,
    allow_http: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> bool:
    """RFC 7009 revocation of the refresh token, when discovery lists a `revocation_endpoint`.
    True when the EHR accepted it or has no endpoint (nothing more can be done); False when it
    should be tried again. The assertion's audience is the token endpoint, as SMART specifies it
    for client authentication."""
    config = discover(source.iss, http, timeout, allow_http)
    if not config.revocation_endpoint:
        return True
    try:
        fields, auth = client_auth(source.auth_method, source.key_id, config.token_endpoint, registration, keyring)
    except CredentialError as e:
        log.error("vendor %s: cannot revoke: %s", registration.vendor, e)
        return True  # the material is gone; retrying will not bring it back
    data = {"token": refresh_token.get_secret_value(), "token_type_hint": "refresh_token"}
    try:
        r = _token_request(config.revocation_endpoint, {**data, **fields}, auth, http, timeout)
    except SmartError:
        return False
    # RFC 7009: 200 for success and for a token that is already invalid; 503 asks for a retry.
    if r.status_code == 200:
        return True
    log.warning("vendor %s: revocation answered %d", registration.vendor, r.status_code)
    return r.status_code not in (429, 500, 502, 503, 504)


DEFAULT_EXPIRES_IN = 3600  # seconds, when the server does not say (RFC 6749 makes it optional)


def _expires_in(value: object) -> float:
    """`expires_in` as a number of seconds: an int, a float, or either as a string. A missing or
    unreadable value is the default; a non-positive one is taken as expired at once."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return DEFAULT_EXPIRES_IN
    try:
        seconds = float(value)
    except ValueError:
        return DEFAULT_EXPIRES_IN
    return max(seconds, 0.0) if math.isfinite(seconds) else DEFAULT_EXPIRES_IN
