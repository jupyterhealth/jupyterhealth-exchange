from collections.abc import Callable
from typing import Final

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.http.response import HttpResponseBase

# Matched exactly, so "/health/", "/healthz" and "/health/x" go through the chain like any
# other path.
HEALTH_PATH: Final = "/health"
HEALTH_METHODS: Final = frozenset({"GET", "HEAD"})


class HealthCheckMiddleware:
    """``GET /health`` and ``HEAD /health``: the liveness probe, answered before the chain runs.

    An AWS Application Load Balancer probes each target with the target's private IP address
    as the Host header, and has no setting to send another. ``CommonMiddleware`` turns that
    into a 400 under ``ALLOWED_HOSTS`` before any view runs, so every container would read as
    unhealthy. First in ``MIDDLEWARE``, this answers the probe whatever its Host, with no
    database access. Nothing after it runs, so the response carries none of the security
    middleware's headers. Any other path, and any other method on this one, goes through the
    chain as before.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        # path_info is what URL routing matches, so the probe stays where the route was.
        if request.path_info == HEALTH_PATH and request.method in HEALTH_METHODS:
            response = JsonResponse({"status": "ok", "version": settings.JHE_VERSION})
            # CommonMiddleware sets this for every other response; it does not run here.
            response.headers["Content-Length"] = str(len(response.content))
            return response
        return self.get_response(request)


class OAuthCorsMiddleware:
    """Permissive CORS for the OAuth endpoints under /o/.

    Browser-based OAuth clients (SPA / PKCE) served from a different origin need
    to read the JSON token response from a cross-origin fetch, which the browser
    blocks unless the server sends CORS headers. This adds `Access-Control-*`
    headers (allowing any origin) and answers preflight OPTIONS requests, scoped
    to /o/ so the rest of the app is unaffected.

    Intended for demo/local clients (e.g. the tests/patient-access-client
    harness). Allowing any
    origin is acceptable here because the OAuth flow itself is still gated by
    registered redirect_uris and PKCE; tighten the allowed origin if this is ever
    used beyond local testing.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # The FHIR discovery documents (capabilities + SMART configuration) are
        # public, credential-free, read-only, and consumed cross-origin by
        # browser-based SMART apps — same reasoning as the /o/ endpoints.
        is_discovery = request.path.startswith("/FHIR/") and (
            request.path.endswith("/metadata") or request.path.endswith("/.well-known/smart-configuration")
        )
        is_oauth = request.path.startswith(settings.OAUTH_MOUNT_PATH) or is_discovery
        if is_oauth and request.method == "OPTIONS":
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)
        if is_oauth:
            response["Access-Control-Allow-Origin"] = "*"
            response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            response["Access-Control-Max-Age"] = "86400"
        return response
