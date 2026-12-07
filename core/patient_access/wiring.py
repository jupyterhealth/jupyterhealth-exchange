"""The pull as one object, built once per process by `CoreConfig.ready`.

Construction touches no database (the stores query lazily) and builds no S3 client (credentials
are runtime settings), so it is safe at import time for every management command. Off unless
`PATIENT_ACCESS_ENABLED` is true: `get_module` then raises `NotConfigured`, and every entry point
(the views, the sweep, the check) says so and does nothing. On without
`PATIENT_ACCESS_ENCRYPTION_KEYS` is a startup error, never a server that runs with the pull
silently off.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import requests
from django.conf import settings
from django.db import connection, transaction

from patient_access.core.client import UrlPolicy, resolve_host
from patient_access.core.http import session as http_session
from patient_access.core.interfaces import JobDispatcher, StorageBackend
from patient_access.core.models import JobId, Source
from patient_access.core.pipeline import Deps, run_job, utcnow
from patient_access.core.runner import JobRunner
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
from .settings import read_patient_access_settings
from .stores import OrmAuthAttemptStore, OrmJobStore

# The HTTP library logs each request line, query string included, at DEBUG; a search URL carries
# the hospital's patient id. Pinned to WARNING whenever the pull is on.
HTTP_LIBRARY_LOGGERS = ("urllib3", "urllib3.connectionpool", "urllib3.util.retry")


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
    """A backend built for one attempt from that attempt's settings."""
    if name is BackendName.JHE:
        return JheBackend(clock)
    if pull_settings.s3 is None:
        raise ValueError("the S3 backend is enabled but has no settings")
    return S3Backend(pull_settings.s3, pull_settings.bundle, clock)


def source_settings(source: Source) -> SourceSettings:
    return directory.source_settings(source.vendor)


@dataclass(frozen=True)
class Module:
    """Everything the views, the commands and the admin need. A frozen dataclass, not a pydantic
    model: it holds stores, Protocol implementations and callables, nothing to validate."""

    crypto: Crypto
    attempts: OrmAuthAttemptStore
    jobs: OrmJobStore
    spool: LocalDiskSpool
    deps: Deps
    runner: JobRunner
    dispatcher: JobDispatcher
    http: requests.Session
    clock: Callable[[], datetime]
    allow_http: bool


def build_module(clock: Callable[[], datetime] = utcnow) -> Module:
    crypto = Crypto(settings.PATIENT_ACCESS_ENCRYPTION_KEYS)
    jobs = OrmJobStore(crypto)
    spool = LocalDiskSpool(settings.PATIENT_ACCESS_WORKING_DIR)
    allow_http = bool(settings.PATIENT_ACCESS_ALLOW_HTTP)
    deps = Deps(
        jobs=jobs,
        spool=spool,
        settings_provider=read_patient_access_settings,
        source_settings=source_settings,
        backends=lambda name, pull_settings: backend_for(name, pull_settings, clock),
        consent=require_consent,
        clock=clock,
        url_policy=UrlPolicy(allow_http=allow_http, resolver=resolve_host),
    )
    runner = JobRunner(jobs, lambda lease: run_job(lease, deps), on_thread_exit=close_db_connection)
    return Module(
        crypto=crypto,
        attempts=OrmAuthAttemptStore(crypto),
        jobs=jobs,
        spool=spool,
        deps=deps,
        runner=runner,
        dispatcher=OnCommitDispatcher(ThreadDispatcher(runner.run, on_thread_exit=close_db_connection)),
        http=http_session(),
        clock=clock,
        allow_http=allow_http,
    )


_lock = threading.Lock()
_module: Module | None = None


def install(module: Module | None) -> None:
    """Set (or clear) the process's module. Called by `configure` and by tests."""
    global _module
    with _lock:
        _module = module


def configure() -> None:
    """Build the module from the deploy-time settings, or leave it off when PATIENT_ACCESS_ENABLED
    is not true. On with no keys, or with a key that is not a Fernet key, fails startup: better
    than a server that answers "not available" or finds out at the first pull."""
    if not enabled():
        install(None)
        return
    from django.core.exceptions import ImproperlyConfigured

    if not settings.PATIENT_ACCESS_ENCRYPTION_KEYS:
        raise ImproperlyConfigured("PATIENT_ACCESS_ENABLED is true but PATIENT_ACCESS_ENCRYPTION_KEYS is empty")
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
    """For atexit: give back every lease this process holds, so the sweep resumes at once."""
    with _lock:
        module = _module
    if module is not None:
        module.runner.release_all()
