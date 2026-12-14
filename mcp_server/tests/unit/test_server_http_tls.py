"""HTTPS for the HTTP server: main() passes MCP_SSL_CERTFILE and MCP_SSL_KEYFILE to uvicorn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import uvicorn
from jhe_mcp import server_http
from jhe_mcp.server_http import SSL_CERTFILE_VAR, SSL_KEYFILE_VAR, tls_files_from_env

CERTFILE = "/run/secrets/mcp/tls.crt"
KEYFILE = "/run/secrets/mcp/tls.key"


@pytest.fixture
def uvicorn_runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of each uvicorn.run() call main() makes; no server starts."""
    monkeypatch.setenv("JHE_BASE_URL", "http://localhost:8400")
    monkeypatch.setenv("JHE_CLIENT_ID", "test-client")
    monkeypatch.setenv("MCP_BROKER_KEY", "k" * 32)
    for name in (SSL_CERTFILE_VAR, SSL_KEYFILE_VAR, "MCP_HTTP_PORT"):
        monkeypatch.delenv(name, raising=False)
    runs: list[dict[str, Any]] = []

    def record(app: object, **kwargs: Any) -> None:
        runs.append(kwargs)

    monkeypatch.setattr(uvicorn, "run", record)
    return runs


def test_main_passes_both_files_to_uvicorn(monkeypatch: pytest.MonkeyPatch, uvicorn_runs: list[dict[str, Any]]):
    monkeypatch.setenv(SSL_CERTFILE_VAR, CERTFILE)
    monkeypatch.setenv(SSL_KEYFILE_VAR, KEYFILE)

    server_http.main()

    assert uvicorn_runs == [
        {
            "host": "0.0.0.0",
            "port": 8401,
            "access_log": False,
            "ssl_certfile": Path(CERTFILE),
            "ssl_keyfile": Path(KEYFILE),
        }
    ]


def test_main_serves_plain_http_when_neither_is_set(uvicorn_runs: list[dict[str, Any]]):
    server_http.main()

    assert uvicorn_runs == [
        {"host": "0.0.0.0", "port": 8401, "access_log": False, "ssl_certfile": None, "ssl_keyfile": None}
    ]


@pytest.mark.parametrize(
    ("set_name", "set_value", "missing"),
    [(SSL_CERTFILE_VAR, CERTFILE, SSL_KEYFILE_VAR), (SSL_KEYFILE_VAR, KEYFILE, SSL_CERTFILE_VAR)],
)
def test_main_refuses_to_start_with_only_one_file(
    monkeypatch: pytest.MonkeyPatch, uvicorn_runs: list[dict[str, Any]], set_name: str, set_value: str, missing: str
):
    monkeypatch.setenv(set_name, set_value)

    with pytest.raises(RuntimeError, match=f"^{missing} is not set"):
        server_http.main()

    assert uvicorn_runs == []


def test_empty_values_count_as_unset():
    assert tls_files_from_env({SSL_CERTFILE_VAR: "", SSL_KEYFILE_VAR: ""}) is None
    with pytest.raises(RuntimeError, match=f"^{SSL_KEYFILE_VAR} is not set"):
        tls_files_from_env({SSL_CERTFILE_VAR: CERTFILE, SSL_KEYFILE_VAR: ""})
