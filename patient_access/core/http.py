"""One requests.Session factory for every outbound call: retries with backoff and Retry-After.

A server's Retry-After is honoured up to `MAX_RETRY_AFTER`. A longer demand (a throttling site
asking for an hour) is not waited out, since the worker would hold its lease and the token would
run out while it slept: the request fails with `RetryAfterTooLong`, a `RequestException`, so the
caller records that one row as failed and moves on.
"""

from __future__ import annotations

from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from patient_access import __version__

USER_AGENT = f"patient-access/{__version__}"
MAX_RETRY_AFTER = 600.0  # seconds; generous: a slow EHR is waited for, not given up on


class RetryAfterTooLong(requests.RequestException):
    """The server asked us to wait longer than we will."""


class CappedRetry(Retry):
    """urllib3's Retry, refusing a Retry-After longer than MAX_RETRY_AFTER instead of sleeping."""

    def sleep_for_retry(self, response: Any = None) -> bool:
        wait = self.get_retry_after(response) if response is not None else None
        if wait is not None and wait > MAX_RETRY_AFTER:
            raise RetryAfterTooLong(f"the server asked to retry after {wait:.0f} s")
        return bool(super().sleep_for_retry(response))


BACKOFF = 5.0  # seconds before the first retry, doubling each time
BACKOFF_MAX = 300.0  # the longest wait between two retries
RETRY_STATUSES = (429, 500, 502, 503, 504)


def backoff_wait(retry: int) -> float:
    """The wait before retry number `retry` (0-based): BACKOFF doubling, at most BACKOFF_MAX."""
    return float(min(BACKOFF * 2**retry, BACKOFF_MAX))


def session(
    max_retries: int = 3,
    backoff: float = BACKOFF,
    read_retries: int | None = None,
    status_retries: int | None = None,
) -> requests.Session:
    """`read_retries` caps retries after a read timeout, `status_retries` after a 429 or 5xx (None:
    up to `max_retries`). Waits grow from `backoff` to BACKOFF_MAX: an overloaded EHR gateway
    (Oracle Health's sandbox answers 504 under load) gets minutes to recover rather than seconds."""
    s = requests.Session()
    retry = CappedRetry(
        total=max_retries,
        read=read_retries,
        status=status_retries,
        backoff_factor=backoff,
        backoff_max=BACKOFF_MAX,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset({"GET"}),  # never replay a token POST: codes are single use
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers["User-Agent"] = USER_AGENT
    return s
