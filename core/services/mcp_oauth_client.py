"""The MCP server's OAuth client at JHE, created or brought up to date from the environment.

The MCP server signs in to JHE as a confidential client using the authorization code grant. Its
credentials belong to the deployment, which gives them to JHE as ``MCP_OAUTH_CLIENT_ID``,
``MCP_OAUTH_CLIENT_SECRET`` and ``MCP_OAUTH_REDIRECT_URI``, and to the MCP server as
``JHE_CLIENT_ID`` and ``JHE_CLIENT_SECRET``. ``manage.py sync_mcp_oauth_client`` and ``seed`` both
apply them with ``sync``.

The client is the one application named ``JHE MCP Server``. Every run sets the fields that come
from the deployment (client id, secret and redirect URIs) and the three that make the client what
the MCP server needs (confidential, authorization code, secret hashed). Everything else is set only
when the client is created, so an administrator's later change to it, such as turning the consent
screen back on, survives a rerun.

A new client must pass the model's validation in full. An update fails only on the fields the run
sets: a field an administrator owns, such as ``allowed_origins``, can be invalid without stopping a
secret rotation. The exception is an HS256 algorithm, which cannot work with a hashed secret, so an
update refuses it.

django-oauth-toolkit hashes the secret when the application is saved, so a stored secret cannot be
read back. It is current only when it is a hash that ``check_password`` accepts, as the token
endpoint would; a secret stored unhashed is never current, so the run hashes it. A new secret is
saved as plain text so that the same save hashes it.

Nothing here writes a secret into a message, a log line or an exception.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from django.contrib.auth.hashers import check_password, identify_hasher
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from oauth2_provider.models import AbstractApplication, get_application_model
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator
from pydantic import ValidationError as PydanticValidationError

CLIENT_NAME = "JHE MCP Server"


class Variable(StrEnum):
    """The environment variables the client is made from."""

    CLIENT_ID = "MCP_OAUTH_CLIENT_ID"
    CLIENT_SECRET = "MCP_OAUTH_CLIENT_SECRET"
    REDIRECT_URI = "MCP_OAUTH_REDIRECT_URI"


class Outcome(StrEnum):
    """What a sync did to the client."""

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


class ClientError(Exception):
    """The environment asks for a client that cannot be made. The message names variables and
    applications, never a secret."""


def _is_hash(value: str) -> bool:
    """Whether ``value`` reads as a hash of one of the installed password hashers.

    This is the test django-oauth-toolkit applies before it hashes a secret on save: a value that
    passes is taken to be hashed already and stored as it is.
    """
    try:
        identify_hasher(value)
    except ValueError:
        return False
    return True


class ClientConfig(BaseModel):
    """The client the deployment asks for. The secret is plain text; saving the application hashes it."""

    # Validation errors would otherwise repeat their input, which here includes the secret.
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    client_id: str
    client_secret: SecretStr
    redirect_uris: str

    @field_validator("client_secret")
    @classmethod
    def _plain_text(cls, secret: SecretStr) -> SecretStr:
        # django-oauth-toolkit would store a hash-shaped value as if already hashed, and the MCP
        # server could then never sign in with it.
        if _is_hash(secret.get_secret_value()):
            raise ValueError("the secret reads as a password hash")
        return secret


class Missing(BaseModel):
    """The variables that are unset or empty."""

    model_config = ConfigDict(frozen=True)

    variables: tuple[Variable, ...]

    def __str__(self) -> str:
        return f"{', '.join(self.variables)} not set"


def config_from_environ(environ: Mapping[str, str]) -> ClientConfig | Missing:
    """The client ``environ`` asks for, or the variables it lacks. An empty value counts as missing.

    Raises ``ClientError`` when ``MCP_OAUTH_CLIENT_SECRET`` holds a password hash instead of a secret.
    """
    values = {variable: environ.get(variable, "") for variable in Variable}
    missing = tuple(variable for variable, value in values.items() if not value)
    if missing:
        return Missing(variables=missing)
    try:
        return ClientConfig(
            client_id=values[Variable.CLIENT_ID],
            client_secret=SecretStr(values[Variable.CLIENT_SECRET]),
            redirect_uris=values[Variable.REDIRECT_URI],
        )
    except PydanticValidationError:
        raise ClientError(
            f"{Variable.CLIENT_SECRET} holds a password hash, such as the one Django admin shows for a "
            "saved client. Set it to the secret itself, the value the MCP server sends as JHE_CLIENT_SECRET."
        ) from None


class _Managed(BaseModel):
    """The fields every sync sets, named as the application model names them."""

    model_config = ConfigDict(frozen=True)

    client_id: str
    redirect_uris: str
    client_type: str = AbstractApplication.CLIENT_CONFIDENTIAL
    authorization_grant_type: str = AbstractApplication.GRANT_AUTHORIZATION_CODE
    hash_client_secret: bool = True


def _secret_is_current(secret: str, stored: str) -> bool:
    """Whether ``stored`` is a hash of ``secret``. A secret stored unhashed, which a raw write such as
    ``QuerySet.update`` can leave, is not current even if it matches, so the run replaces it with a hash."""
    return _is_hash(stored) and bool(check_password(secret, stored))


_MANAGED_FIELDS = frozenset(_Managed.model_fields)


def _describe(messages: Mapping[str, list[str]]) -> str:
    return "; ".join(f"{field}: {' '.join(field_messages)}" for field, field_messages in messages.items())


def _validate_and_save(application: AbstractApplication, *, fields: frozenset[str] | None = None) -> None:
    """Save after the model's own validation, the checks Django admin applies to the same row.

    ``fields`` limits the failures that count to those on the fields named; ``None`` counts them all.
    The validation still runs on the whole row, so django-oauth-toolkit stays the one source of what
    a valid redirect URI is. A failure on a field outside ``fields`` is left for whoever owns that
    field, and the save goes ahead.

    The secret is left out: it is still plain text here, and its 255-character limit applies to the
    hash the save stores, not to the secret the MCP server sends.
    """
    try:
        application.full_clean(exclude=["client_secret"])
    except DjangoValidationError as error:
        failures = {
            field: messages for field, messages in error.message_dict.items() if fields is None or field in fields
        }
        if failures:
            # `from None`: a validation error's params carry field values, so keep it out of the traceback.
            raise ClientError(f"{CLIENT_NAME} is not valid: {_describe(failures)}") from None
    application.save()


def sync(config: ClientConfig) -> Outcome:
    """Create the client, or bring it in line with ``config``.

    Raises ``ClientError``, having changed nothing, when more than one application is named
    ``JHE MCP Server``, when another application already has the client id, when a new client would
    not be a valid application, when an update leaves a field this sets invalid, or when an update
    finds the algorithm set to HS256.
    """
    Application = get_application_model()
    managed = _Managed(client_id=config.client_id, redirect_uris=config.redirect_uris)
    secret = config.client_secret.get_secret_value()

    with transaction.atomic():
        named = list(Application.objects.select_for_update().filter(name=CLIENT_NAME))
        if len(named) > 1:
            raise ClientError(
                f"{len(named)} applications are named {CLIENT_NAME!r}. Keep one, delete or rename the "
                "others in Django admin, and run this again."
            )
        current = named[0] if named else None

        holders = Application.objects.filter(client_id=config.client_id)
        if current is not None:
            holders = holders.exclude(pk=current.pk)
        holder = holders.first()
        if holder is not None:
            raise ClientError(
                f"The client id in {Variable.CLIENT_ID} belongs to another application, "
                f"{holder.name!r} (id {holder.pk})."
            )

        if current is None:
            _validate_and_save(
                Application(
                    name=CLIENT_NAME,
                    client_secret=secret,
                    skip_authorization=True,
                    algorithm=AbstractApplication.RS256_ALGORITHM,
                    user=None,
                    **managed.model_dump(),
                )
            )
            return Outcome.CREATED

        stale = {field: value for field, value in managed.model_dump().items() if getattr(current, field) != value}
        secret_is_current = _secret_is_current(secret, current.client_secret)
        if not stale and secret_is_current:
            return Outcome.UNCHANGED

        if current.algorithm == AbstractApplication.HS256_ALGORITHM:
            # HS256 signs ID tokens with the secret itself, so it needs the secret stored unhashed,
            # and this client's secret is always hashed. The algorithm is the administrator's.
            raise ClientError(
                f"{CLIENT_NAME} has its algorithm set to HS256, which needs the client secret stored "
                "unhashed, and this client's secret is always hashed. Set its algorithm to RS256 in "
                "Django admin and run this again."
            )
        for field, value in stale.items():
            setattr(current, field, value)
        if not secret_is_current:
            current.client_secret = secret
        _validate_and_save(current, fields=_MANAGED_FIELDS)
        return Outcome.UPDATED
