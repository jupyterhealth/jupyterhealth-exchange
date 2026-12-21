"""
Unit tests for ``GET /health``, answered by ``core.middleware.HealthCheckMiddleware`` — run
locally with the Django test client (no ``--smoke-url`` required).  Live-deployment smoke
coverage lives in ``tests/smoke/test_smoke.py``.
"""

import pytest
from django.test import Client
from pytest_django import DjangoDbBlocker, Settings

SITE_HOST = "jhe.example.org"
# What an AWS Application Load Balancer sends as the Host header: the target's private IP.
PROBE_HOST = "10.0.1.23:8000"
OTHER_METHODS = ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


class TestHealthProbe:
    """``/health`` answers ``GET`` and ``HEAD`` whatever the Host header. Everything else still
    goes through the Host check."""

    @pytest.fixture(autouse=True)
    def only_the_site_host_is_allowed(self, settings: Settings) -> None:
        settings.ALLOWED_HOSTS = [SITE_HOST]

    @pytest.mark.parametrize("host", [SITE_HOST, PROBE_HOST])
    def test_get_answers_with_the_version(self, client: Client, settings: Settings, host: str) -> None:
        resp = client.get("/health", HTTP_HOST=host)
        assert resp.status_code == 200
        assert resp["Content-Type"] == "application/json"
        assert resp["Content-Length"] == str(len(resp.content))
        assert resp.json() == {"status": "ok", "version": settings.JHE_VERSION}

    @pytest.mark.parametrize("host", [SITE_HOST, PROBE_HOST])
    def test_head_is_answered_too(self, client: Client, host: str) -> None:
        resp = client.head("/health", HTTP_HOST=host)
        assert resp.status_code == 200
        assert resp["Content-Type"] == "application/json"

    def test_answers_without_the_database(self, client: Client, django_db_blocker: DjangoDbBlocker) -> None:
        with django_db_blocker.block():
            assert client.get("/health", HTTP_HOST=PROBE_HOST).status_code == 200

    @pytest.mark.parametrize("path", ["/", "/health/", "/health/status", "/healthz"])
    def test_other_paths_keep_the_host_check(self, client: Client, path: str) -> None:
        assert client.get(path, HTTP_HOST=PROBE_HOST).status_code == 400

    @pytest.mark.parametrize("method", OTHER_METHODS)
    def test_other_methods_keep_the_host_check(self, client: Client, method: str) -> None:
        assert client.generic(method, "/health", HTTP_HOST=PROBE_HOST).status_code == 400

    @pytest.mark.parametrize("method", OTHER_METHODS)
    def test_other_methods_find_no_route(self, client: Client, method: str) -> None:
        assert client.generic(method, "/health", HTTP_HOST=SITE_HOST).status_code == 404


class TestStrictTransportSecurity:
    """``SECURE_HSTS_SECONDS`` is a deployment setting, off by default. Probed on a public,
    database-free path."""

    PATH = "/.well-known/assetlinks.json"

    def test_off_by_default(self, client, settings):
        assert settings.SECURE_HSTS_SECONDS == 0
        assert "Strict-Transport-Security" not in client.get(self.PATH, secure=True)

    def test_sent_on_https_when_set(self, client, settings):
        settings.SECURE_HSTS_SECONDS = 31536000
        settings.SECURE_HSTS_INCLUDE_SUBDOMAINS = False
        assert client.get(self.PATH, secure=True)["Strict-Transport-Security"] == "max-age=31536000"
        assert "Strict-Transport-Security" not in client.get(self.PATH, secure=False)

    def test_behind_the_load_balancer_the_forwarded_proto_counts(self, client, settings):
        settings.SECURE_HSTS_SECONDS = 3600
        resp = client.get(self.PATH, HTTP_X_FORWARDED_PROTO="https")
        assert resp["Strict-Transport-Security"] == "max-age=3600"
