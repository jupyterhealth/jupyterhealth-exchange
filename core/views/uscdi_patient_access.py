"""USCDI Patient Access: a patient-facing client that pulls the patient's records from their
hospital's patient portal server-side and delivers them to the storage backends the deployment
has turned on (JHE's own FHIR store, an S3 bucket, or both), through the pull engine
(``patient_access``). The views here are the web half of a pull (the engine's phases 1-3: open,
pick, authorize); the fetch and delivery run in a worker (phases 4-5).

Routes of this module:

    GET  /clients/uscdi-patient-access/?code=...   connect: the page (the shell redeems the link)
    POST /api/v1/uscdi-patient-access/launch       launch: the connect step -> {authorizeUrl}, and
                                                   this browser's callback cookie
    GET  /clients/uscdi-patient-access/callback    callback: the EHR's return; the job is created
                                                   and started
    GET  /api/v1/uscdi-patient-access/brands?q=    brands: the hospital picker's search
    GET  /api/v1/uscdi-patient-access/jobs         jobs: the patient's own pulls (hub, manage)
    GET  /api/v1/uscdi-patient-access/jobs/<id>    job: one pull (status, done)
    POST /api/v1/uscdi-patient-access/sign-out     sign_out: revokes the patient's token

The flow, in order. "shared" marks JHE routes every patient client uses, unchanged by this one;
the right-hand column is what the view calls in the engine (`patient_access.core.flow`) or what
happens beyond JHE.

    browser (shell + client-uscdi-patient-access.js)   JHE view            engine / EHR / worker
    ------------------------------------------------------------------------------------------
     1 GET  page?code=<invitation>                     connect             renders the shell
     2 POST api/v1/invitation/<token>                  shared              -> a grant
     3 POST /o/token/ (PKCE)                           shared (DOT)        -> bearer token, kept in
                                                                           sessionStorage; every
                                                                           call below sends it
     4 GET  users/profile, patients/<id>/consents,     shared              hub; the consent step
            fhir_sources                                                   POSTs/PATCHes consents
     5 GET  brands?q=                                  brands              the picker; then the
                                                                           checklist, unless the
                                                                           vendor's own screen asks
     6 POST launch {location_id, data_source_id,       launch              start_upstream_auth:
            scopes}                                                        discovery, PKCE, the
                                                                           attempt stored. Answers
                                                                           {authorizeUrl}; sets the
                                                                           callback cookie
     7 location.assign(authorizeUrl)                                       EHR: the patient signs in
                                                                           and grants
     8 EHR redirects: GET callback?state&code          callback            begin_callback (consume
       (the cookie rides along)                                            the attempt); the cookie
                                                                           check; _pull_setup (the
                                                                           data source, consent and
                                                                           backends, read again);
                                                                           exchange_code (the EHR's
                                                                           token endpoint);
                                                                           _finish: FhirSource,
                                                                           patient identifier,
                                                                           create_job -> dispatched
                                                                           to a thread; 302 to
                                                                           page?route=status&job=
     9 GET  jobs/<id>, polled by the status screen     job                 meanwhile the worker runs
                                                                           pipeline.run_job: fetch
                                                                           every granted type (and
                                                                           the documents, if a
                                                                           backend keeps them) into
                                                                           the working directory,
                                                                           then each backend. The
                                                                           cron sweep (every minute,
                                                                           patient_access_run_jobs)
                                                                           picks up anything a
                                                                           thread dropped
    10 done, manage: GET jobs?source=<data source>     jobs                the receipt; every pull
                                                                           of the patient's
    11 POST sign-out                                   sign_out            refresh token revoked
                                                                           (and the access token);
                                                                           the tab forgets it

Authentication is as for every other JHE client: a bearer token from the invitation, on every
API route here. Every API route also requires that JHE issued the token to this client's own
OAuth application (`IssuedToThisClient`): another app holding the patient's JHE token can neither
start a pull nor read one. The callback is the one route a token cannot reach, because it is the
EHR redirecting the browser. So the launch sets a cookie of its own in the browser that launched:
one per attempt, named from the state, a random value whose SHA-256 the attempt keeps, sent
only to the callback's path (`CallbackCookie`). The callback acts only for a browser that
presents it, so an authorization code delivered to another browser is never exchanged, and the
attempt is consumed before the check, so a lured callback spends the attacker's attempt. The
callback never reads `request.user`: the patient is the attempt's.

The callback spends the EHR's code last. What may have changed since the launch (the data source,
the patient's consent, the storage backends, the vendor's registration) is read again first
(`_pull_setup`), and a pull that could not be created or delivered is refused there, with nothing
asked of the hospital's token endpoint and no token held. Every response of this module, the
page's included, is `Cache-Control: no-store` (`never_cache`).

Errors reach the page as `?route=error&reason=<code>` from a closed set (`Reason`), never as
text; the client words each one. A refused launch answers `{"reason": <code>}` with 400, or 403
(not a patient, or a token issued to another client), 503 (the pull is off, or no storage backend can take a pull) or 500 (a fault in
JHE).
Nothing here touches the EHR Patient Portal client; the picker and checklist are copies.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import get_script_prefix, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from oauth2_provider.models import (
    AbstractApplication,
    get_access_token_model,
    get_application_model,
    get_refresh_token_model,
)
from pydantic import BaseModel, ConfigDict, ValidationError
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from core.models import ClientDataSource, DataSource, EhrBrandLocation, EhrVendor, Patient, PatientAccessJob
from core.patient_access import directory
from core.patient_access.consent import consenting_study_ids
from core.patient_access.services import IdentifierConflict, attach_patient_identifier, pull_participant
from core.patient_access.settings import backends_for_new_pull
from core.patient_access.stores import OrmJobStore
from core.patient_access.wiring import Module, NotConfigured, get_module
from core.services.ehr_locations import search_locations
from core.services.fhir_source import register_fhir_source
from core.services.jhe_settings import get_setting
from core.views.patient_facing import patient_facing_config
from patient_access.core.flow import (
    FlowError,
    FlowErrorKind,
    begin_callback,
    create_job,
    exchange_code,
    start_upstream_auth,
)
from patient_access.core.log import log_failure
from patient_access.core.models import (
    AuthAttempt,
    Delivery,
    DeliveryStatus,
    Job,
    JobStatus,
    OutcomeStatus,
    TokenResponse,
)
from patient_access.core.smart import ATTEMPT_TTL
from patient_access.core.source_settings import SourceSettings
from patient_access.core.vocab import BackendName, FailureKind, TypeChoice

logger = logging.getLogger(__name__)

CLIENT_NAME = "USCDI Patient Access"
CLIENT_KEY = "uscdi-patient-access"
ERROR_ROUTE = "error"
CALLBACK_COOKIE_PREFIX = "pa_callback_"
# A minute past the attempt's own life, so a live attempt never meets an expired cookie: a slow
# sign-in is reported as expired (attempt_invalid), not as another browser.
CALLBACK_COOKIE_SECONDS = int(ATTEMPT_TTL.total_seconds()) + 60


class Reason(StrEnum):
    """Why a launch or a callback stopped: all the page is told. The client words each one, so
    nothing from the EHR, and no organization's name, reaches the URL."""

    # The engine's FlowErrorKind, one for one.
    UNKNOWN_SELECTION = "unknown_selection"
    NOT_CONFIGURED = "not_configured"
    SIGN_IN_UNAVAILABLE = "sign_in_unavailable"
    ATTEMPT_INVALID = "attempt_invalid"
    DECLINED = "declined"
    NO_CODE = "no_code"
    SERVICE_FAULT = "service_fault"  # a fault in JHE itself, not the hospital
    # JHE's own.
    NOT_AVAILABLE = "not_available"  # the pull is off in this deployment
    # No storage backend is on, or S3 is on and its settings cannot be read: an operator fixes it.
    NO_BACKEND = "no_backend"
    WRONG_CLIENT = "wrong_client"  # the token was issued to another client, not this one
    NOT_A_PATIENT = "not_a_patient"  # the token's user has no patient record
    INVALID_REQUEST = "invalid_request"  # the launch's body did not parse
    # The data source is not this client's, or was removed between the launch and the callback.
    SOURCE_UNAVAILABLE = "source_unavailable"
    CONSENT_REQUIRED = "consent_required"  # launch: the patient has not consented to share it
    NO_TYPES = "no_types"  # nothing ticked on the checklist
    BROWSER_MISMATCH = "browser_mismatch"  # the callback reached a browser without the attempt's cookie
    CONSENT_WITHDRAWN = "consent_withdrawn"  # callback: consent withdrawn since the launch
    IDENTIFIER_CONFLICT = "identifier_conflict"  # the EHR patient is another JHE patient's


assert {k.value for k in FlowErrorKind} <= {r.value for r in Reason}


def _client() -> AbstractApplication | None:
    """This client's OAuth application row (the invitation names it), or None."""
    return get_application_model().objects.filter(name=CLIENT_NAME).first()


class IssuedToThisClient(BasePermission):
    """Passes only a bearer token that JHE issued to this client's OAuth application. The
    invitation is issued for that application, so the page's own token always is; a token another
    client holds for the same patient is refused with 403 `wrong_client`, before anything else
    is looked at."""

    message = {"reason": Reason.WRONG_CLIENT.value}

    def has_permission(self, request: Request, view: object) -> bool:
        app, token = _client(), request.auth
        return app is not None and isinstance(token, get_access_token_model()) and token.application_id == app.id


# Every API route of this module: a signed-in user, with a token of this client's.
API_PERMISSIONS = [IsAuthenticated, IssuedToThisClient]


def _page() -> str:
    return reverse("uscdi-patient-access-connect")


def _redirect_uri() -> str:
    """The callback's URL as each EHR vendor has it registered: the site's URL by JHE's one rule
    (the `site.url` setting, else SITE_URL, as the invitation's own redirect URI is built) and the
    route's path below it. Never the request's Host header: behind a proxy, or reached by another
    name, that is not the registered URL, and the hospital refuses the sign-in.

    The site's URL already ends with any path JHE is mounted under: every URL JHE builds from it
    appends a path from the application's root (`OAUTH2_CALLBACK_PATH`, the invitation links,
    this client's migration). So the script prefix `reverse` puts on the route is taken off, or
    a JHE mounted at /jhe/ would send /jhe/jhe/...."""
    path = reverse("uscdi-patient-access-callback").removeprefix(get_script_prefix())
    return f"{get_setting('site.url', settings.SITE_URL)}/{path}"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _patient(request: Request) -> Patient | None:
    """The token's user's patient record, or None for a user without one."""
    return request.user.get_patient()


class CallbackCookie(BaseModel):
    """The cookie that binds an attempt's callback to the browser that launched it. Named per
    attempt (from its state), so a second launch before the first callback leaves the first's in
    place. Its path is the redirect URI's, so it is sent to the callback and nowhere else, and it
    is set on the response alone: no global cookie setting changes."""

    model_config = ConfigDict(frozen=True)

    name: str
    path: str
    secure: bool

    @classmethod
    def for_attempt(cls, request: HttpRequest, state: str) -> CallbackCookie:
        return cls(
            name=f"{CALLBACK_COOKIE_PREFIX}{_sha256(state)[:16]}",
            path=reverse("uscdi-patient-access-callback"),
            # A cookie only an https page may send, unless this is development over plain http.
            secure=request.is_secure() or not settings.DEBUG,
        )

    def set(self, response: HttpResponse, value: str) -> None:
        response.set_cookie(
            self.name,
            value,
            max_age=CALLBACK_COOKIE_SECONDS,
            path=self.path,
            secure=self.secure,
            httponly=True,
            samesite="Lax",  # sent on the EHR's top-level redirect back; Strict would drop it
        )

    def clear(self, response: HttpResponse) -> None:
        response.set_cookie(self.name, "", max_age=0, path=self.path, secure=self.secure, httponly=True, samesite="Lax")


def _module() -> Module | None:
    try:
        return get_module()
    except NotConfigured:
        return None


def _config() -> dict[str, Any]:
    config = patient_facing_config(CLIENT_NAME, CLIENT_KEY, _page())
    config["expectedResourceTypes"] = sorted(
        {s.removeprefix("patient/").removesuffix(".read") for s in EhrVendor.SUPPORTED_SCOPES}
    )
    module = _module()
    config["available"] = module is not None
    # The client follows an authorize URL only over https, or http where JHE allows it (development).
    config["allowHttpSignIn"] = module is not None and module.allow_http
    return config


@never_cache
def connect(request: HttpRequest) -> HttpResponse:
    """The page. The shell redeems the invitation link's ?code= itself, at JHE's invitation
    endpoint, as for the EHR Patient Portal."""
    return render(request, "clients/uscdi-patient-access/connect.html", {"config": _config()})


def _refused(reason: Reason, status: int) -> Response:
    return Response({"reason": reason.value}, status=status)


class LaunchRequest(BaseModel):
    """The connect step's choice: the facility picked, the study connection, and the ticked
    record types (absent for a vendor whose own screen asks per type)."""

    model_config = ConfigDict(frozen=True, extra="ignore", coerce_numbers_to_str=True)

    location_id: str
    data_source_id: int
    scopes: tuple[str, ...] = ()


class BrandRow(BaseModel):
    """One facility in the picker: what the page shows and sends back, and nothing else. The
    vendor's client id, its FHIR base URL and its extra scopes stay on the server, which is the
    side that talks to the hospital."""

    model_config = ConfigDict(frozen=True)

    id: int  # sent back on launch as `location_id`
    facility_name: str
    address_text: str
    brand_name: str
    supported_scopes: str  # the types the checklist offers
    skip_type_checklist: bool  # the vendor's own screen asks per type

    @classmethod
    def of(cls, location: EhrBrandLocation) -> BrandRow:
        vendor = location.brand.vendor
        return cls(
            id=location.id,
            facility_name=location.name,
            address_text=location.address_text,
            brand_name=location.brand.name,
            supported_scopes=vendor.supported_scopes or "",  # null on a vendor row not set up yet
            skip_type_checklist=vendor.skip_type_checklist,
        )


@never_cache
@api_view(["GET"])
@permission_classes(API_PERMISSIONS)
def brands(request: Request) -> Response:
    """The hospital picker's search, by the free text `q`. The same search as the EHR Patient
    Portal's (`search_locations`), with only the fields this page uses. Empty while the pull is
    off: there is nothing to pick a hospital for."""
    if _module() is None:
        return Response({"results": []})
    found = search_locations(q=request.query_params.get("q") or "")
    return Response({"results": [BrandRow.of(location).model_dump(mode="json") for location in found]})


@never_cache
@api_view(["POST"])
@permission_classes(API_PERMISSIONS)
def launch(request: Request) -> Response:
    """The connect step's submit. Discovery and PKCE run here and the attempt is recorded; the
    answer is the EHR's authorize URL, and this browser's callback cookie is set on it."""
    patient = _patient(request)
    if patient is None:
        return _refused(Reason.NOT_A_PATIENT, 403)
    module = _module()
    if module is None:
        return _refused(Reason.NOT_AVAILABLE, 503)
    try:
        choice = LaunchRequest.model_validate(request.data)
    except ValidationError:
        return _refused(Reason.INVALID_REQUEST, 400)
    try:
        return _launch(request, module, patient, choice)
    except FlowError as e:
        logger.warning("uscdi-patient-access launch refused: %s", e.kind.value)
        return _refused(Reason(e.kind.value), 400)
    except Exception as e:  # noqa: BLE001 - JHE's own fault, said so, never worded as the hospital's
        log_failure(logger, "uscdi-patient-access launch failed", e)
        return _refused(Reason.SERVICE_FAULT, 500)


def _launch(request: Request, module: Module, patient: Patient, choice: LaunchRequest) -> Response:
    data_source = DataSource.objects.filter(id=choice.data_source_id).first()
    if data_source is None or not ClientDataSource.objects.filter(client=_client(), data_source=data_source).exists():
        return _refused(Reason.SOURCE_UNAVAILABLE, 400)
    if not consenting_study_ids(patient, data_source):
        return _refused(Reason.CONSENT_REQUIRED, 400)
    try:
        backends_for_new_pull()  # before anyone is sent to a hospital for a pull that cannot be delivered
    except ValueError as e:  # names the setting and the rule, never a value
        logger.warning("uscdi-patient-access launch refused: %s", e)
        return _refused(Reason.NO_BACKEND, 503)
    try:
        selection = directory.selection(choice.location_id)
    except KeyError:
        return _refused(Reason.UNKNOWN_SELECTION, 400)
    vendor_name = selection.endpoint.vendor
    try:
        source_settings = directory.source_settings(vendor_name, selection.brand.id)
    except KeyError:
        return _refused(Reason.NOT_CONFIGURED, 400)
    offered = directory.offered_scopes(vendor_name)
    if not offered:  # a vendor row with no supported scopes: a sign-in would pull no record type
        return _refused(Reason.NOT_CONFIGURED, 400)
    if source_settings.type_choice is TypeChoice.EHR:
        chosen = offered  # the vendor's screen asks; our checklist was skipped
    else:
        chosen = tuple(s for s in offered if s in choice.scopes)
        if not chosen:
            return _refused(Reason.NO_TYPES, 400)
    cookie_value = secrets.token_urlsafe(32)
    with module.new_http() as http:  # this sign-in's own session: no cookie of another's
        auth = start_upstream_auth(
            patient_id=patient.id,
            data_source_id=data_source.id,
            callback_cookie_sha256=_sha256(cookie_value),
            selection=selection,
            settings=source_settings,
            scopes=chosen,
            scopes_declined=tuple(s for s in offered if s not in chosen),
            redirect_uri=_redirect_uri(),
            attempts=module.attempts,
            http=http,
            clock=module.clock,
            allow_http=module.allow_http,
            keyring=module.keyring,
        )
    response = Response({"authorize_url": auth.authorize_url})
    CallbackCookie.for_attempt(request, auth.state).set(response, cookie_value)
    return response


class PullSetup(BaseModel):
    """JHE's side of a pull, as the callback found it before it spent the EHR's code: who the
    pull is for, the studies that consent to it, where it will be delivered, and the vendor's
    registration."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    patient: Patient
    data_source: DataSource
    study_ids: tuple[int, ...]
    backends: tuple[BackendName, ...]
    location: EhrBrandLocation | None  # None: the facility row was removed since the launch
    source_settings: SourceSettings


def _pull_setup(attempt: AuthAttempt) -> PullSetup | Reason:
    """Reads what a pull needs from JHE, or says why there can be none. All of it may have changed
    since the launch, and it is read before the code is exchanged: a pull that cannot be created
    or delivered asks nothing of the hospital and leaves JHE holding no token."""
    patient = Patient.objects.filter(id=attempt.patient_id).first()
    if patient is None:
        return Reason.ATTEMPT_INVALID
    data_source = DataSource.objects.filter(id=attempt.data_source_id).first()
    if data_source is None:
        return Reason.SOURCE_UNAVAILABLE
    study_ids = consenting_study_ids(patient, data_source)
    if not study_ids:
        return Reason.CONSENT_WITHDRAWN
    try:
        backends = backends_for_new_pull()
    except ValueError as e:  # names the setting and the rule, never a value
        logger.warning("uscdi-patient-access callback: no pull created: %s", e)
        return Reason.NO_BACKEND
    try:
        source_settings = directory.source_settings(attempt.selection.endpoint.vendor, attempt.selection.brand.id)
    except KeyError:
        return Reason.NOT_CONFIGURED
    return PullSetup(
        patient=patient,
        data_source=data_source,
        study_ids=study_ids,
        backends=backends,
        location=directory.location(attempt.selection.id),
        source_settings=source_settings,
    )


def _finish(module: Module, attempt: AuthAttempt, token: TokenResponse, setup: PullSetup) -> Job:
    """JHE's records for the pull and the job, in one transaction; the thread starts on commit."""
    selection = attempt.selection
    with transaction.atomic():
        # With the facility row gone since the launch, the brand is found by the hospital's FHIR
        # address instead, and a source created for it is labelled as one made from the row would be.
        fhir_source = register_fhir_source(
            patient=setup.patient,
            data_source=setup.data_source,
            location=setup.location,
            base_url=selection.endpoint.iss,
            label="" if setup.location else " - ".join(filter(None, [selection.endpoint.vendor, selection.brand.name])),
        ).source
        attach_patient_identifier(setup.patient, attempt.selection.endpoint.iss, token.patient)
        return create_job(
            attempt,
            token,
            pull_participant(setup.patient, setup.data_source, fhir_source, setup.study_ids),
            settings=setup.source_settings,
            backends=setup.backends,
            jobs=module.jobs,
            dispatcher=module.dispatcher,
            clock=module.clock,
            connections=module.connections,
        )


def _fail(reason: Reason) -> HttpResponse:
    return redirect(f"{_page()}?{urlencode({'route': ERROR_ROUTE, 'reason': reason.value})}")


def _callback(request: HttpRequest, state: str, cookie: CallbackCookie) -> HttpResponse:
    module = _module()
    if module is None:
        return _fail(Reason.NOT_AVAILABLE)
    try:
        attempt = begin_callback(state, module.attempts)
    except FlowError as e:
        logger.warning("uscdi-patient-access callback refused: %s", e.kind.value)
        return _fail(Reason(e.kind.value))
    presented = request.COOKIES.get(cookie.name)
    if presented is None:
        logger.warning("uscdi-patient-access callback refused: this browser has no callback cookie for the attempt")
        return _fail(Reason.BROWSER_MISMATCH)
    if not hmac.compare_digest(_sha256(presented), attempt.callback_cookie_sha256):
        logger.warning("uscdi-patient-access callback refused: the callback cookie is not the attempt's")
        return _fail(Reason.BROWSER_MISMATCH)
    try:
        setup = _pull_setup(attempt)
        if isinstance(setup, Reason):
            logger.warning("uscdi-patient-access callback refused before the code was exchanged: %s", setup.value)
            return _fail(setup)
        with module.new_http() as http:  # this sign-in's own session: no cookie of another's
            token = exchange_code(
                attempt,
                code=request.GET.get("code"),
                error=request.GET.get("error"),
                settings=setup.source_settings,
                http=http,
                clock=module.clock,
                keyring=module.keyring,
            )
        job = _finish(module, attempt, token, setup)
    except FlowError as e:
        logger.warning("uscdi-patient-access callback failed: %s", e.kind.value)
        return _fail(Reason(e.kind.value))
    except IdentifierConflict:
        logger.warning("uscdi-patient-access callback failed: identifier conflict")
        return _fail(Reason.IDENTIFIER_CONFLICT)
    except Exception as e:  # noqa: BLE001 - JHE's own fault, said so, never worded as the hospital's
        log_failure(logger, "uscdi-patient-access callback failed", e)
        return _fail(Reason.SERVICE_FAULT)
    query = {"route": "status", "job": job.id, "source": str(job.participant.data_source_id)}
    return redirect(f"{_page()}?{urlencode(query)}")


@never_cache
@require_GET
def callback(request: HttpRequest) -> HttpResponse:
    """The EHR's return. In order: consume the attempt (single use, committed at once); check this
    browser holds the attempt's callback cookie (else stop, the code unspent); read what the pull
    needs from JHE (`_pull_setup`: else stop, the code unspent); exchange the code; record the
    pull and create the job. The cookie is cleared whatever the outcome. The patient is
    the attempt's: `request.user` is never read, so a practitioner's login in the same browser
    plays no part."""
    state = request.GET.get("state", "")
    cookie = CallbackCookie.for_attempt(request, state)
    response = _callback(request, state, cookie)
    cookie.clear(response)
    return response


class TypeView(BaseModel):
    label: str
    resource_type: str
    status: OutcomeStatus
    count: int


class SourceView(BaseModel):
    brand: str
    location: str | None


class DocumentsView(BaseModel):
    status: OutcomeStatus
    stored: int
    skipped: int


class DeliveryView(BaseModel):
    backend: BackendName
    status: DeliveryStatus


class DeliveryExtent(StrEnum):
    """How much of a pull its backends hold. A pull that ends failed may still have been
    delivered to one of two backends, and what was delivered stays there: the page words a
    failure by its kind and by this, so it never says nothing was sent when something was."""

    NONE = "none"
    SOME = "some"  # at least one backend holds the pull, and at least one does not
    ALL = "all"

    @classmethod
    def of(cls, deliveries: Sequence[Delivery]) -> DeliveryExtent:
        done = sum(d.status is DeliveryStatus.DONE for d in deliveries)
        if done == 0:
            return cls.NONE
        return cls.ALL if done == len(deliveries) else cls.SOME


class JobView(BaseModel):
    """What the client's screens show of a pull. `failure_kind` decides the patient's words (the
    client maps each kind to its copy); the operator's failure text and cause are not shown."""

    id: str
    status: JobStatus
    terminal: bool
    data_source_id: int
    fhir_source_id: int  # the hospital's record in JHE: the client groups a patient's pulls by it
    finished_at: datetime | None
    source: SourceView
    types: list[TypeView]
    documents: DocumentsView
    deliveries: list[DeliveryView]
    delivered: DeliveryExtent  # how many of the pull's backends hold it
    failure_kind: FailureKind | None

    @classmethod
    def of(cls, job: Job) -> JobView:
        docs = job.documents
        stored, skipped = (
            (docs.summary.stored, sum(docs.summary.skipped.values()))
            if docs.summary is not None
            else (len(docs.stored), sum(docs.skipped.values()))
        )
        return cls(
            id=job.id,
            status=job.status,
            terminal=job.status.terminal,
            data_source_id=job.participant.data_source_id,
            fhir_source_id=job.participant.fhir_source_id,
            finished_at=job.finished_at,
            source=SourceView(brand=job.source.brand_name, location=job.source.facility_name),
            types=[
                TypeView(label=o.label, resource_type=o.resource_type, status=o.status, count=o.count)
                for o in job.outcomes
            ],
            documents=DocumentsView(status=docs.status, stored=stored, skipped=skipped),
            deliveries=[DeliveryView(backend=d.backend, status=d.status) for d in job.deliveries],
            delivered=DeliveryExtent.of(job.deliveries),
            failure_kind=job.failure_kind if job.status in (JobStatus.RETRYING, JobStatus.FAILED) else None,
        )


@never_cache
@api_view(["GET"])
@permission_classes(API_PERMISSIONS)
def jobs(request: Request) -> Response:
    """The patient's own pulls, newest first; `?source=` narrows to one data source."""
    patient = _patient(request)
    source = request.query_params.get("source")
    try:
        data_source_id = int(source) if source else None
    except ValueError:
        return Response({"error": "source must be a number"}, status=400)
    module = _module()
    if module is None or patient is None:
        return Response({"results": []})
    found = module.jobs.for_patient(patient.id, data_source_id)
    return Response({"results": [JobView.of(j).model_dump(mode="json") for j in found]})


@never_cache
@api_view(["GET"])
@permission_classes(API_PERMISSIONS)
def job(request: Request, job_id: str) -> Response:
    """One of the patient's own pulls. Read as the list is, without its credentials: the status
    screen polls this, and it must not fail for a pull whose encryption key was removed."""
    patient = _patient(request)
    if _module() is None or patient is None:
        return Response({"error": "Not found"}, status=404)
    row = PatientAccessJob.objects.filter(id=job_id, patient=patient).first()
    try:
        found = OrmJobStore.view(row) if row is not None else None
    except ValidationError:  # a row the crash cap ended with nothing to read
        found = None
    if found is None:
        return Response({"error": "Not found"}, status=404)
    return Response(JobView.of(found).model_dump(mode="json"))


@never_cache
@api_view(["POST"])
@permission_classes(API_PERMISSIONS)
def sign_out(request: Request) -> Response:
    """Revokes the token the request carries and the refresh token issued with it. Revoking a
    refresh token revokes its access token too, while revoking only the access token would leave
    the refresh token, which never expires, alive. The shell never stores the refresh token, so it
    is found here from the access token. Works with the pull off too: a patient whose page was
    open when it was switched off can still revoke their token."""
    access = request.auth  # this client's access token: the permission passed
    refresh = get_refresh_token_model().objects.filter(access_token=access).first()
    (refresh if refresh is not None else access).revoke()
    return Response(status=204)
