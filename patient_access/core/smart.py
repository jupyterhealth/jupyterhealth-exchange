"""Phase 3: the SMART App Launch standalone flow, server side, as a public client.

Discovery and PKCE are adapted from jupyterhealth/jupyter-smart-on-fhir auth.py (BSD-3). The
server holds state, verifier and tokens; the browser only ever sees the authorize redirect. The
token request carries the client id and the PKCE verifier and nothing else: there is no client
secret or signing key in this build.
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

from .models import AuthAttempt, TokenResponse, Value
from .source_settings import ClientRegistration

ATTEMPT_TTL = timedelta(minutes=10)
DISCOVERY_TTL_SECONDS = 24 * 3600
DEFAULT_TIMEOUT = 30.0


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
        )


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


def exchange(
    attempt: AuthAttempt,
    code: str,
    registration: ClientRegistration,
    http: requests.Session,
    clock: Callable[[], datetime],
    timeout: float = DEFAULT_TIMEOUT,
) -> TokenResponse:
    """POST the code with the PKCE verifier, as a public client."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": attempt.redirect_uri,
        "code_verifier": attempt.code_verifier.get_secret_value(),
        "client_id": registration.client_id,
    }
    try:
        r = http.post(attempt.token_endpoint, data=data, headers={"Accept": "application/json"}, timeout=timeout)
    except requests.RequestException as e:
        raise SmartError(
            f"The organization's sign-in service did not respond ({type(e).__name__}).", cause=type(e).__name__
        ) from e
    if r.status_code != 200:
        raise SmartError(f"The organization refused the sign-in ({r.status_code}).", cause="http", status=r.status_code)
    unreadable = "The organization's sign-in service sent an unreadable answer."
    try:
        body = r.json()
    except ValueError:
        raise SmartError(unreadable, cause="unreadable") from None
    if not isinstance(body, dict):
        raise SmartError(unreadable, cause="unreadable")
    access_token, patient = body.get("access_token"), body.get("patient")
    if not isinstance(access_token, str) or not access_token or not isinstance(patient, str) or not patient:
        raise SmartError("The organization did not return patient access.", cause="no_patient_access")
    token_type = body.get("token_type")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise SmartError("The organization returned a kind of access this service cannot use.", cause="token_type")
    scope = body.get("scope")
    granted = tuple((scope if isinstance(scope, str) else " ".join(attempt.scopes)).split())
    # Refresh and id tokens are dropped here: offline access is not requested, and a token we do
    # not use must not be stored or logged.
    return TokenResponse(
        access_token=SecretStr(access_token),
        expires_at=clock() + timedelta(seconds=_expires_in(body.get("expires_in"))),
        scopes_granted=granted,
        patient=patient,
    )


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
