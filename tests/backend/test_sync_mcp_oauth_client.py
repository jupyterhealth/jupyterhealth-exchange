"""`manage.py sync_mcp_oauth_client`: the MCP server's OAuth client, from the environment.

Rotation is proved where it matters, at the token endpoint: after a rerun with a new secret the
old one is refused and the new one is accepted.

A failing test must not print a secret. pytest shows the arguments of a call made inside a failing
assertion, so a call that takes a secret runs before its assertion, which sees only the result.
"""

import base64
import hashlib
import io
import secrets
from dataclasses import dataclass
from datetime import timedelta

import pytest
from django.contrib.auth.hashers import identify_hasher, make_password
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from oauth2_provider.models import AccessToken, get_application_model, get_grant_model
from oauth2_provider.settings import oauth2_settings
from rest_framework.test import APIClient

from core.services.mcp_oauth_client import CLIENT_NAME, Variable

Application = get_application_model()
Grant = get_grant_model()

CLIENT_ID = "mcp-test-client"
FIRST_SECRET = "first-test-secret-0123456789"
SECOND_SECRET = "second-test-secret-9876543210"
REDIRECT_URI = "https://mcp.example.test/oauth/callback"
LONG_SECRET = "long-test-secret-" + "0123456789" * 30
ALL_SECRETS = (FIRST_SECRET, SECOND_SECRET, LONG_SECRET)


@pytest.fixture
def environment(monkeypatch):
    monkeypatch.setenv(Variable.CLIENT_ID, CLIENT_ID)
    monkeypatch.setenv(Variable.CLIENT_SECRET, FIRST_SECRET)
    monkeypatch.setenv(Variable.REDIRECT_URI, REDIRECT_URI)
    return monkeypatch


def _leaks_a_secret(text: str) -> bool:
    return any(secret in text for secret in ALL_SECRETS)


def _sync() -> str:
    """Run the command; return what it printed. Fails, without echoing it, if it printed a secret."""
    stdout, stderr = io.StringIO(), io.StringIO()
    call_command("sync_mcp_oauth_client", stdout=stdout, stderr=stderr)
    leaked = _leaks_a_secret(stdout.getvalue() + stderr.getvalue())
    assert not leaked, "the command printed a secret"
    return stdout.getvalue()


def _sync_fails() -> str:
    """Run the command expecting it to fail; return its error message."""
    with pytest.raises(CommandError) as raised:
        _sync()
    message = str(raised.value)
    leaked = _leaks_a_secret(message)
    assert not leaked, "the error message carries a secret"
    return message


def _client():
    return Application.objects.get(name=CLIENT_NAME)


def _stored_hashed() -> bool:
    """Whether the client's stored secret is a hash. Returns False rather than raising, because
    ``identify_hasher``'s error quotes the value it was given."""
    try:
        identify_hasher(_client().client_secret)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class TokenResponse:
    status: int
    error: str | None


def _exchange_code(client_id: str, secret: str, user) -> TokenResponse:
    """Exchange a fresh authorization code at /o/token/, authenticating as ``client_id``.

    A wrong secret is refused before the code is looked at (401, ``invalid_client``); the right
    one gets a token (200).
    """
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    code = secrets.token_urlsafe(24)
    Grant.objects.create(
        user=user,
        application=_client(),
        code=code,
        expires=timezone.now() + timedelta(minutes=5),
        redirect_uri=REDIRECT_URI,
        scope="email",
        code_challenge=challenge,
        code_challenge_method="S256",
    )
    credentials = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    response = APIClient().post(
        "/o/token/",
        {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI, "code_verifier": verifier},
        HTTP_AUTHORIZATION=f"Basic {credentials}",
    )
    return TokenResponse(status=response.status_code, error=response.json().get("error"))


ACCEPTED = TokenResponse(status=200, error=None)
REFUSED = TokenResponse(status=401, error="invalid_client")


@pytest.mark.django_db
def test_creates_the_client(environment, user):
    assert _sync() == f"{CLIENT_NAME}: created\n"

    client = _client()
    assert client.client_id == CLIENT_ID
    assert client.client_type == Application.CLIENT_CONFIDENTIAL
    assert client.authorization_grant_type == Application.GRANT_AUTHORIZATION_CODE
    assert client.redirect_uris == REDIRECT_URI
    assert client.skip_authorization is True
    assert client.algorithm == Application.RS256_ALGORITHM
    assert client.user is None
    assert client.hash_client_secret is True
    assert _stored_hashed(), "the stored secret is not a hash"
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_rerun_with_no_change_leaves_the_row_alone(environment):
    _sync()
    before = _client()

    assert _sync() == f"{CLIENT_NAME}: unchanged\n"

    after = _client()
    same_hash = after.client_secret == before.client_secret
    assert same_hash, "the stored secret was rewritten"
    assert after.updated == before.updated


@pytest.mark.django_db
def test_new_secret_rotates_it(environment, user):
    _sync()
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _stored_hashed(), "the stored secret is not a hash"
    old = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    new = _exchange_code(CLIENT_ID, SECOND_SECRET, user)
    assert old == REFUSED
    assert new == ACCEPTED
    assert Application.objects.filter(name=CLIENT_NAME).count() == 1


@pytest.mark.django_db
def test_rotation_leaves_issued_tokens_valid(environment, user):
    _sync()
    token = AccessToken.objects.create(
        user=user, application=_client(), token="issued-before-rotation", expires=timezone.now() + timedelta(hours=1)
    )
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    _sync()

    token.refresh_from_db()
    assert token.is_valid()


@pytest.mark.django_db
def test_new_redirect_address_updates_it_and_keeps_the_secret(environment, user):
    _sync()
    before = _client()
    environment.setenv(Variable.REDIRECT_URI, "https://other-mcp.example.test/oauth/callback")

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    after = _client()
    assert after.redirect_uris == "https://other-mcp.example.test/oauth/callback"
    same_hash = after.client_secret == before.client_secret
    assert same_hash, "the stored secret was rewritten"


@pytest.mark.django_db
def test_new_client_id_updates_the_same_row(environment, user):
    _sync()
    pk = _client().pk
    environment.setenv(Variable.CLIENT_ID, "mcp-test-client-renamed")

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().pk == pk
    assert Application.objects.filter(name=CLIENT_NAME).count() == 1
    assert _stored_hashed(), "the stored secret is not a hash"
    old_id = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    new_id = _exchange_code("mcp-test-client-renamed", FIRST_SECRET, user)
    assert old_id == REFUSED
    assert new_id == ACCEPTED


@pytest.mark.django_db
def test_rerun_keeps_what_an_administrator_changed(environment):
    _sync()
    Application.objects.filter(name=CLIENT_NAME).update(
        skip_authorization=False, post_logout_redirect_uris="https://mcp.example.test/"
    )

    assert _sync() == f"{CLIENT_NAME}: unchanged\n"

    client = _client()
    assert client.skip_authorization is False
    assert client.post_logout_redirect_uris == "https://mcp.example.test/"


@pytest.mark.django_db
def test_rerun_restores_what_the_command_owns(environment):
    _sync()
    Application.objects.filter(name=CLIENT_NAME).update(client_type=Application.CLIENT_PUBLIC)

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().client_type == Application.CLIENT_CONFIDENTIAL


@pytest.mark.django_db
@pytest.mark.parametrize("variable", list(Variable))
@pytest.mark.parametrize("unset", ["absent", "empty"])
def test_missing_variable_fails_and_writes_nothing(environment, variable, unset):
    if unset == "absent":
        environment.delenv(variable)
    else:
        environment.setenv(variable, "")

    message = _sync_fails()

    assert message == f"{variable} not set"
    assert not Application.objects.filter(name=CLIENT_NAME).exists()


@pytest.mark.django_db
def test_every_missing_variable_is_named(environment):
    environment.delenv(Variable.CLIENT_ID)
    environment.delenv(Variable.REDIRECT_URI)

    assert _sync_fails() == f"{Variable.CLIENT_ID}, {Variable.REDIRECT_URI} not set"


@pytest.mark.django_db
def test_refuses_a_secret_that_reads_as_a_hash(environment):
    hashed = make_password(FIRST_SECRET)
    environment.setenv(Variable.CLIENT_SECRET, hashed)

    message = _sync_fails()

    assert Variable.CLIENT_SECRET in message
    leaked = hashed in message
    assert not leaked, "the error message carries the value"
    assert not Application.objects.filter(name=CLIENT_NAME).exists()


@pytest.mark.django_db
def test_refuses_a_hash_on_a_rerun_and_keeps_the_client(environment, user):
    _sync()
    environment.setenv(Variable.CLIENT_SECRET, make_password(SECOND_SECRET))

    _sync_fails()

    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_invalid_redirect_address_fails_and_writes_nothing(environment):
    environment.setenv(Variable.REDIRECT_URI, "ftp://mcp.example.test/oauth/callback")

    message = _sync_fails()

    assert "redirect_uris" in message
    assert not Application.objects.filter(name=CLIENT_NAME).exists()


@pytest.mark.django_db
def test_invalid_redirect_address_on_a_rerun_fails_and_keeps_the_client(environment, user):
    _sync()
    environment.setenv(Variable.REDIRECT_URI, "ftp://mcp.example.test/oauth/callback")
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    message = _sync_fails()

    assert "redirect_uris" in message
    assert _client().redirect_uris == REDIRECT_URI
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_an_invalid_field_the_command_does_not_set_leaves_a_rotation_alone(environment, user):
    _sync()
    # django-oauth-toolkit allows only https origins, so this row would fail Django admin's checks.
    Application.objects.filter(name=CLIENT_NAME).update(allowed_origins="http://localhost:3000")
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().allowed_origins == "http://localhost:3000"
    response = _exchange_code(CLIENT_ID, SECOND_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_rotation_works_without_the_oidc_signing_key(environment, monkeypatch):
    # A one-off ops container may start without OIDC_RSA_PRIVATE_KEY; the RS256 algorithm is the
    # administrator's to keep, not a reason to refuse a new secret.
    _sync()
    monkeypatch.setattr(oauth2_settings, "OIDC_RSA_PRIVATE_KEY", "")
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().algorithm == Application.RS256_ALGORITHM


@pytest.mark.django_db
def test_hs256_on_a_rerun_fails_and_names_the_algorithm(environment, user):
    _sync()
    Application.objects.filter(name=CLIENT_NAME).update(algorithm=Application.HS256_ALGORITHM)
    environment.setenv(Variable.CLIENT_SECRET, SECOND_SECRET)

    message = _sync_fails()

    assert "HS256" in message
    assert "RS256" in message
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_accepts_a_redirect_host_without_a_dot(environment):
    # The helm chart's seed job passes the MCP service's in-cluster name, e.g. http://jhe-mcp.
    environment.setenv(Variable.REDIRECT_URI, "http://jhe-mcp")

    assert _sync() == f"{CLIENT_NAME}: created\n"


@pytest.mark.django_db
def test_two_clients_with_the_name_fail_and_neither_changes(environment):
    for client_id in ("hand-made-1", "hand-made-2"):
        Application.objects.create(
            name=CLIENT_NAME,
            client_id=client_id,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=REDIRECT_URI,
        )

    message = _sync_fails()

    assert "2 applications" in message
    assert set(Application.objects.filter(name=CLIENT_NAME).values_list("client_id", flat=True)) == {
        "hand-made-1",
        "hand-made-2",
    }


@pytest.mark.django_db
def test_client_id_of_another_application_fails(environment):
    Application.objects.create(
        name="Some Other Client",
        client_id=CLIENT_ID,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=REDIRECT_URI,
    )

    message = _sync_fails()

    assert "'Some Other Client'" in message
    assert not Application.objects.filter(name=CLIENT_NAME).exists()
    assert Application.objects.get(client_id=CLIENT_ID).name == "Some Other Client"


@pytest.mark.django_db
def test_hashes_a_secret_kept_unhashed(environment, user):
    # Registered by hand with "hash client secret" unticked, and the same secret.
    Application.objects.create(
        name=CLIENT_NAME,
        client_id=CLIENT_ID,
        client_secret=FIRST_SECRET,
        hash_client_secret=False,
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=REDIRECT_URI,
        algorithm=Application.RS256_ALGORITHM,
    )

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().hash_client_secret is True
    assert _stored_hashed(), "the stored secret is not a hash"
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_hashes_a_secret_a_raw_write_left_unhashed(environment, user):
    # QuerySet.update skips the hashing django-oauth-toolkit does on save, as loaddata and raw SQL do.
    _sync()
    Application.objects.filter(name=CLIENT_NAME).update(client_secret=FIRST_SECRET)
    assert not _stored_hashed(), "the setup left the secret hashed"

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _stored_hashed(), "the stored secret is not a hash"
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_accepts_a_secret_longer_than_the_column(environment, user):
    # The column's 255-character limit applies to the hash stored, not to the secret.
    environment.setenv(Variable.CLIENT_SECRET, LONG_SECRET)

    assert _sync() == f"{CLIENT_NAME}: created\n"

    assert _stored_hashed(), "the stored secret is not a hash"
    response = _exchange_code(CLIENT_ID, LONG_SECRET, user)
    assert response == ACCEPTED


@pytest.mark.django_db
def test_takes_over_a_client_registered_by_hand(environment, user):
    # Registered in Django admin under the documented name, with a secret DOT generated.
    Application.objects.create(
        name=CLIENT_NAME,
        client_id="registered-by-hand",
        client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=REDIRECT_URI,
        algorithm=Application.RS256_ALGORITHM,
    )

    assert _sync() == f"{CLIENT_NAME}: updated\n"

    assert _client().client_id == CLIENT_ID
    assert _stored_hashed(), "the stored secret is not a hash"
    response = _exchange_code(CLIENT_ID, FIRST_SECRET, user)
    assert response == ACCEPTED
