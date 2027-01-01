"""Shared values for the engine's tests: a selection, an attempt, a token, a job, vendor settings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import SecretStr

from patient_access.core.models import (
    AuthAttempt,
    Brand,
    Credentials,
    Delivery,
    Endpoint,
    Facility,
    Job,
    Participant,
    Selection,
    Source,
    TokenResponse,
)
from patient_access.core.puller import plan_outcomes
from patient_access.core.settings import PatientAccessSettings, S3Settings
from patient_access.core.source_settings import SourceSettings
from patient_access.core.vendors import vendor_settings
from patient_access.core.vocab import BackendName, ScopeVersion

ISS = "https://ehr.example.org/fhir/r4"
NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
COOKIE_SHA256 = "0" * 64


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


ENDPOINT = Endpoint(id="b1", iss=ISS, vendor="Example Vendor")
SELECTION = Selection(
    id="loc1",
    brand=Brand(id="b1", name="Example Health", endpoint=ENDPOINT, npi="1234567890"),
    facility=Facility(id="loc1", name="Example Clinic", address="1 Main St", city="Boston", state="MA"),
)


def source_settings(client_id: str = "client-1", page_size: int | None = None) -> SourceSettings:
    # The SMART sandbox's settings: its DocumentReferences carry no category. Unpaged unless a test
    # asks, so the fake servers match the queries as the rows write them.
    s = vendor_settings(
        vendor_name="Example Vendor", client_id=client_id, query_overrides={"documents": "DocumentReference"}
    )
    return s.model_copy(update={"fetch": s.fetch.model_copy(update={"page_size": page_size})})


def participant(**fields: object) -> Participant:
    values: dict[str, object] = {
        "patient_id": 40001,
        "data_source_id": 3,
        "fhir_source_id": 7,
        "fhir_source_uri": "https://jhe.example.org/fhir-source/7",
    } | fields
    return Participant.model_validate(values)


def attempt(**overrides: object) -> AuthAttempt:
    values: dict[str, object] = {
        "state": "state-1",
        "code_verifier": SecretStr("verifier"),
        "patient_id": 40001,
        "data_source_id": 3,
        "callback_cookie_sha256": COOKIE_SHA256,
        "selection": SELECTION,
        "scopes": ("openid", "launch/patient", "patient/Observation.read", "patient/Patient.read"),
        "scopes_declined": ("patient/Condition.read",),
        "redirect_uri": "https://jhe.example.org/callback",
        "token_endpoint": "https://ehr.example.org/token",
        "created_at": NOW,
        "expires_at": NOW + timedelta(minutes=10),
        "scope_version": ScopeVersion.V1,
    } | overrides
    return AuthAttempt.model_validate(values)


def token(**overrides: object) -> TokenResponse:
    values: dict[str, object] = {
        "access_token": SecretStr("ehr-token"),
        "expires_at": NOW + timedelta(hours=1),
        "scopes_granted": ("openid", "launch/patient", "patient/Observation.read", "patient/Patient.read"),
        "patient": "p1",
    } | overrides
    return TokenResponse.model_validate(values)


def job(job_id: str = "job-1", **overrides: object) -> Job:
    a, t = attempt(), token()
    values: dict[str, object] = {
        "id": job_id,
        "participant": participant(),
        "source": Source.of(a, t),
        "credentials": Credentials(ehr_access_token=t.access_token),
        "token_expires_at": t.expires_at,
        "outcomes": plan_outcomes(source_settings(), a.scopes, t.scopes_granted),
        "deliveries": [Delivery(backend=BackendName.S3)],
        "created_at": NOW,
    } | overrides
    return Job.model_validate(values)


def s3_settings(**s3: object) -> S3Settings:
    return S3Settings.model_validate({"bucket": "pulls"} | s3)


def settings() -> PatientAccessSettings:
    return PatientAccessSettings()


def bundle_of(**resource: object) -> dict[str, object]:
    return {"resourceType": "Bundle", "type": "searchset", "entry": [{"resource": resource}]}
