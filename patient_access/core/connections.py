"""Connections: what a refresh token buys a pull.

When the EHR issues a refresh token at the callback (confidential clients asking for
`offline_access`), it is kept as a `Connection`. It is used for two things only:

- **Renewal within a pull.** A large pull outlives its access token (Oracle Health issues them
  for 570 seconds). The fetch renews the token instead of failing the pull.
- **A repeat pull after a failed one.** A pull that failed in a way a new attempt can fix (the
  EHR's authorization ended, the download failed, delivery ran out of attempts) is run again by
  the cron sweep, a limited number of times with back-off, without the patient. Nothing else
  starts a pull: a successful one schedules nothing.

The connection lasts until the EHR refuses the token, the participant withdraws (the host ends
it, and the sweep revokes the token at the EHR when discovery lists a revocation endpoint), or a
newer sign-in to the same endpoint replaces it. A pull without a connection behaves as before.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

from .credentials import Keyring
from .interfaces import ConnectionStore, JobDispatcher, JobStore
from .log import log
from .models import (
    AuthAttempt,
    Connection,
    Credentials,
    Delivery,
    Job,
    Participant,
    RenewedToken,
    Source,
    TokenResponse,
)
from .puller import plan_outcomes
from .smart import RefreshRefused, SmartError, refresh, revoke
from .source_settings import SourceSettings
from .vocab import BackendName, FailureKind

MAX_RETRIES = 10  # completing the pull comes first; each repeat is a full new pull
RETRY_BACKOFF = (timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=30), timedelta(hours=1))
RETRYABLE: frozenset[FailureKind] = frozenset({FailureKind.RECONNECT, FailureKind.CONTACT_STUDY})
"""Failures a repeat pull may fix. Not CONSENT_WITHDRAWN (the connection ends), and not a
failure the caller marks as not retryable (the endpoint is no longer set up)."""
REVOKE_GIVE_UP = timedelta(days=1)  # an ended connection's token is dropped unrevoked after this

SourceSettingsProvider = Callable[[Source], SourceSettings]
"""As the pipeline's: a source's registration and query table, or KeyError when its vendor is no
longer set up."""
BackendsProvider = Callable[[], tuple[BackendName, ...]]
"""The storage backends a new pull gets now, in delivery order. Raises ValueError when none can
be used; repeat pulls then wait for a later sweep."""


def backoff(retry: int) -> timedelta:
    """The wait before repeat pull number `retry` (1-based)."""
    return RETRY_BACKOFF[min(retry, len(RETRY_BACKOFF)) - 1]


@dataclass(frozen=True)
class Connections:
    """The connection store with what renewing and revoking need. A frozen dataclass, not a
    pydantic model: it holds Protocol implementations and callables (like `Deps`)."""

    store: ConnectionStore
    source_settings: SourceSettingsProvider
    keyring: Keyring
    http: requests.Session
    clock: Callable[[], datetime]
    allow_http: bool = False
    max_retries: int = MAX_RETRIES

    def open(self, attempt: AuthAttempt, token: TokenResponse, participant: Participant) -> str | None:
        """Keep the refresh token the callback received, if any. Returns the connection id."""
        if token.refresh_token is None:
            return None
        conn = self.store.create(
            Connection(
                id="",
                participant=participant,
                source=Source.of(attempt, token),
                refresh_token=token.refresh_token,
                created_at=self.clock(),
            )
        )
        return conn.id

    def _get(self, connection_id: str) -> Connection | None:
        try:
            return self.store.get(connection_id)
        except KeyError:
            return None

    def renew(self, connection_id: str) -> RenewedToken | None:
        """A new access token, or None when the connection cannot give one (ended, refused, or
        the EHR unreachable for now). A refused token ends the connection."""
        conn = self._get(connection_id)
        if conn is None or not conn.usable or conn.refresh_token is None:
            return None
        try:
            registration = self.source_settings(conn.source).registration
        except KeyError:
            return None
        try:
            renewed = refresh(
                conn.source,
                conn.refresh_token,
                registration,
                self.keyring,
                self.http,
                self.clock,
                allow_http=self.allow_http,
            )
        except RefreshRefused:
            log.info("connection %s: the EHR refused the refresh token; ended", connection_id)
            self.store.end(connection_id, "the EHR refused the refresh token", revoke=False, now=self.clock())
            return None
        except SmartError as e:
            log.warning("connection %s: refresh failed: %s", connection_id, e.detail)
            return None
        self.store.renewed(connection_id, renewed.refresh_token, self.clock())
        return renewed

    def after_failure(self, job: Job, kind: FailureKind, retry: bool) -> bool:
        """A pull on the connection failed for good. Ends the connection when the participant
        withdrew; otherwise schedules a repeat pull when one may help. True when one was
        scheduled (the job then tells the patient it will be tried again)."""
        if job.connection_id is None:
            return False
        now = self.clock()
        if kind is FailureKind.CONSENT_WITHDRAWN:
            self.store.end(job.connection_id, "consent withdrawn", revoke=True, now=now)
            return False
        if not retry or kind not in RETRYABLE:
            return False
        conn = self._get(job.connection_id)
        if conn is None or not conn.usable:
            return False
        number = self.store.schedule_retry(job.connection_id, job.id, now + backoff(conn.retries + 1), self.max_retries)
        if number is not None:
            log.info("connection %s: repeat pull %d scheduled after job %s", job.connection_id, number, job.id)
        return number is not None

    def after_success(self, job: Job) -> None:
        if job.connection_id is not None:
            self.store.succeeded(job.connection_id, job.id)

    def active_for(self, patient_id: int) -> list[Connection]:
        return self.store.active_for(patient_id)

    def end(self, connection_id: str, reason: str) -> None:
        """The host's call when what a connection is for has gone (consent withdrawn, the patient
        deleted): nothing more is pulled on it, and the sweep revokes its token."""
        self.store.end(connection_id, reason, revoke=True, now=self.clock())

    def start_due(self, jobs: JobStore, dispatcher: JobDispatcher, backends: BackendsProvider) -> int:
        """The sweep's part: a new job for every connection whose repeat pull is due. The job
        carries no access token; the worker renews one, and checks consent before fetching. It
        delivers to the backends a new pull gets now; while none can be used, no repeat pull
        starts and the due ones wait for a later sweep."""
        try:
            delivery_order = backends()
        except ValueError as e:  # names the setting and the rule, never a value
            log.warning("repeat pulls wait: no storage backend can be used (%s)", e)
            return 0
        started = 0
        while (conn := self.store.claim_due(self.clock())) is not None:
            try:
                settings = self.source_settings(conn.source)
            except KeyError:
                self.store.end(conn.id, "the endpoint is no longer set up", revoke=True, now=self.clock())
                continue
            job = jobs.create(
                Job(
                    id="",
                    participant=conn.participant,
                    source=conn.source,
                    credentials=Credentials(),
                    connection_id=conn.id,
                    retry_of=conn.last_job_id,
                    outcomes=plan_outcomes(settings, conn.source.scopes_requested, conn.source.scopes_granted),
                    deliveries=[Delivery(backend=b) for b in delivery_order],
                    created_at=self.clock(),
                )
            )
            log.info("connection %s: repeat pull started as job %s", conn.id, job.id)
            dispatcher.dispatch(job.id)
            started += 1
        return started

    def revoke_ended(self) -> int:
        """The sweep's part: revoke the tokens of ended connections at the EHR. One the EHR
        could not take now is tried at the next sweep, for a day."""
        done = 0
        for conn in self.store.ending():
            if conn.refresh_token is None:
                self.store.revoked(conn.id, self.clock())
                continue
            try:
                registration = self.source_settings(conn.source).registration
                ok = revoke(
                    conn.source,
                    conn.refresh_token,
                    registration,
                    self.keyring,
                    self.http,
                    allow_http=self.allow_http,
                )
            except KeyError:
                ok = True  # the endpoint is gone: nothing to authenticate with, nothing to revoke at
            except SmartError as e:
                log.warning("connection %s: revocation failed: %s", conn.id, e.detail)
                ok = False
            if not ok and conn.ended_at is not None and self.clock() - conn.ended_at > REVOKE_GIVE_UP:
                log.warning("connection %s: revocation still failing after %s; token dropped", conn.id, REVOKE_GIVE_UP)
                ok = True
            if ok:
                self.store.revoked(conn.id, self.clock())
                done += 1
        return done
