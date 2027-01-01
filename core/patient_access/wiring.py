"""The pull as one object, built once per process by `CoreConfig.ready`.

Construction touches no database (the stores query lazily), builds no S3 client (credentials
are runtime settings) and starts no thread, so it is safe at import time for every management
command. Off unless `PATIENT_ACCESS_ENABLED` is true: `get_module` then raises `NotConfigured`,
and every entry point (the views, the sweep, the check) says so and does nothing. On without
`PATIENT_ACCESS_ENCRYPTION_KEYS`, or with a working directory cleanup must never be pointed at,
is a startup error, never a server that runs with the pull silently off.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction

from patient_access.core.client import UrlPolicy, resolve_host
from patient_access.core.connections import Connections
from patient_access.core.credentials import Keyring, NoSecrets
from patient_access.core.http import session as http_session
from patient_access.core.interfaces import JobDispatcher, StorageBackend
from patient_access.core.models import JobId, Source
from patient_access.core.pipeline import Deps, run_job, utcnow
from patient_access.core.runner import JobRunner, SpoolCleaner
from patient_access.core.settings import PatientAccessSettings
from patient_access.core.source_settings import SourceSettings
from patient_access.core.vocab import BackendName
from patient_access.destinations.s3 import S3Backend
from patient_access.dispatch.thread import ThreadDispatcher
from patient_access.spool.local_disk import LocalDiskSpool

from . import directory
from .backends.jhe import JheBackend
from .consent import require_consent
from .crypto import ConfigError, Crypto
from .settings import read_patient_access_settings, read_s3_settings
from .signing_keys import EhrClientSigningKeys
from .stores import OrmAuthAttemptStore, OrmConnectionStore, OrmJobStore

# The HTTP libraries log what they send at DEBUG. urllib3: each request line, query string
# included, and a search URL carries the hospital's patient id. The AWS SDK (botocore, boto3 and
# its transfer manager): each request's parameters, headers and body, which for an upload is a
# part of the bundle. All pinned to WARNING whenever the pull is on.
HTTP_LIBRARY_LOGGERS = (
    "urllib3",
    "urllib3.connectionpool",
    "urllib3.util.retry",
    "botocore",
    "boto3",
    "s3transfer",
)


class NotConfigured(Exception):
    """The pull is off in this deployment (PATIENT_ACCESS_ENABLED is not true)."""


def enabled() -> bool:
    return bool(settings.PATIENT_ACCESS_ENABLED)


def close_db_connection() -> None:
    """Django opens one connection per thread; a thread the pull started closes its own."""
    connection.close()


def quiet_http_library() -> None:
    for name in HTTP_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class OnCommitDispatcher:
    """Dispatch once the surrounding transaction commits: a thread started earlier would look for
    a job row it cannot see yet. Outside a transaction it dispatches at once."""

    def __init__(self, inner: JobDispatcher) -> None:
        self.inner = inner

    def dispatch(self, job_id: JobId) -> None:
        transaction.on_commit(lambda: self.inner.dispatch(job_id))


def backend_for(
    name: BackendName, pull_settings: PatientAccessSettings, clock: Callable[[], datetime]
) -> StorageBackend:
    """A backend built for one attempt of one delivery. The S3 rows are read here, now, and
    only for a pull that delivers to S3: whatever the switch says today, this pull recorded S3
    when it started. Rows that cannot be used raise, which fails this attempt of this delivery
    (cause `configuration`) and touches no other pull."""
    if name is BackendName.JHE:
        return JheBackend(clock)
    return S3Backend(read_s3_settings(), pull_settings.bundle, clock)


def source_settings(source: Source) -> SourceSettings:
    return directory.source_settings(source.vendor, source.endpoint_id)


@dataclass(frozen=True)
class Module:
    """Everything the views, the commands and the admin need. A frozen dataclass, not a pydantic
    model: it holds stores, Protocol implementations and callables, nothing to validate."""

    crypto: Crypto
    attempts: OrmAuthAttemptStore
    jobs: OrmJobStore
    # How JHE authenticates at a token endpoint: the EhrClientKey rows (read on every use), no
    # client secrets. And the refresh tokens a confidential client's sign-in returns.
    keyring: Keyring
    connections: Connections
    spool: LocalDiskSpool
    deps: Deps
    runner: JobRunner
    cleaner: SpoolCleaner
    dispatcher: JobDispatcher
    # A new session for each sign-in, never one for the process: a session keeps the cookies a
    # server sets, and one patient's sign-in must not send what another's received.
    new_http: Callable[[], requests.Session]
    clock: Callable[[], datetime]
    allow_http: bool


def working_dir_problem(path: str) -> str | None:
    """Why the pull cannot use this working directory, or None. Cleanup deletes folders under
    it, so it has to be a directory of the pull's own: never one named relative to wherever the
    process happens to run, and never the application's directory or one above it (`/` is)."""
    if not Path(path).is_absolute():
        return "must be an absolute path"
    chosen, app = Path(path).resolve(), Path(settings.BASE_DIR).resolve()
    if chosen == app or chosen in app.parents:
        return f"must not be the application's directory ({app}) or one above it"
    return None


def build_module(clock: Callable[[], datetime] = utcnow) -> Module:
    crypto = Crypto(settings.PATIENT_ACCESS_ENCRYPTION_KEYS)
    jobs = OrmJobStore(crypto)
    spool = LocalDiskSpool(settings.PATIENT_ACCESS_WORKING_DIR)
    allow_http = bool(settings.PATIENT_ACCESS_ALLOW_HTTP)
    keyring = Keyring(EhrClientSigningKeys(), NoSecrets())
    connections = Connections(
        store=OrmConnectionStore(crypto),
        source_settings=source_settings,
        keyring=keyring,
        # Renewals and revocations are this process's own requests to the token endpoint, not a
        # patient's sign-in: one session, with the engine's retries, is shared.
        http=http_session(),
        clock=clock,
        allow_http=allow_http,
    )
    deps = Deps(
        jobs=jobs,
        spool=spool,
        settings_provider=read_patient_access_settings,
        source_settings=source_settings,
        backends=lambda name, pull_settings: backend_for(name, pull_settings, clock),
        consent=require_consent,
        clock=clock,
        url_policy=UrlPolicy(allow_http=allow_http, resolver=resolve_host),
        connections=connections,
    )
    runner = JobRunner(jobs, spool, lambda lease: run_job(lease, deps), on_thread_exit=close_db_connection, clock=clock)
    cleaner = SpoolCleaner(jobs, spool, on_thread_exit=close_db_connection)

    def run_in_web(job_id: JobId) -> bool:
        """A pull in a thread of the web process. This process's disk is its own to clean: after
        each pull, and on a timer that the first pull starts (nothing runs before then)."""
        cleaner.start()
        try:
            return runner.run(job_id)
        finally:
            cleaner.clean()

    return Module(
        crypto=crypto,
        attempts=OrmAuthAttemptStore(crypto),
        jobs=jobs,
        keyring=keyring,
        connections=connections,
        spool=spool,
        deps=deps,
        runner=runner,
        cleaner=cleaner,
        dispatcher=OnCommitDispatcher(ThreadDispatcher(run_in_web, on_thread_exit=close_db_connection)),
        new_http=http_session,
        clock=clock,
        allow_http=allow_http,
    )


_lock = threading.Lock()
_module: Module | None = None


def install(module: Module | None) -> None:
    """Set (or clear) the process's module. Called by `configure` and by tests."""
    global _module
    with _lock:
        previous, _module = _module, module
    if previous is not None:
        previous.cleaner.stop()


def configure() -> None:
    """Build the module from the deploy-time settings, or leave it off when PATIENT_ACCESS_ENABLED
    is not true. On with no keys, with a key that is not a Fernet key, or with a working directory
    the pull must not use, fails startup: better than a server that answers "not available",
    finds out at the first pull, or deletes folders that are not the pull's."""
    if not enabled():
        install(None)
        return
    if not settings.PATIENT_ACCESS_ENCRYPTION_KEYS:
        raise ImproperlyConfigured("PATIENT_ACCESS_ENABLED is true but PATIENT_ACCESS_ENCRYPTION_KEYS is empty")
    working_dir = str(settings.PATIENT_ACCESS_WORKING_DIR)
    if problem := working_dir_problem(working_dir):
        raise ImproperlyConfigured(f"PATIENT_ACCESS_WORKING_DIR ({working_dir!r}) {problem}")
    try:
        install(build_module())
    except ConfigError as e:
        raise ImproperlyConfigured(str(e)) from None
    quiet_http_library()


def get_module() -> Module:
    """The module `configure` built. Raises NotConfigured when the pull is off."""
    with _lock:
        module = _module
    if module is None:
        raise NotConfigured("USCDI Patient Access is off in this deployment (PATIENT_ACCESS_ENABLED is not set).")
    return module


def release_all() -> None:
    """For atexit: end every wait for a delivery retry and give back every lease this process
    holds, so the sweep resumes at once."""
    with _lock:
        module = _module
    if module is not None:
        module.cleaner.stop()
        module.runner.release_all()
