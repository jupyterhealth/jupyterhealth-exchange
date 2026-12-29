import pytest
from django.contrib.auth.hashers import make_password
from django.core.management.base import CommandError
from oauth2_provider.models import get_application_model

from core.management.commands.seed import Command
from core.services.mcp_oauth_client import CLIENT_NAME, Variable

Application = get_application_model()


@pytest.fixture
def environment(monkeypatch):
    monkeypatch.setenv(Variable.CLIENT_ID, "broker-client-id")
    monkeypatch.setenv(Variable.CLIENT_SECRET, "broker-secret")
    monkeypatch.setenv(Variable.REDIRECT_URI, "https://example.test/oauth/callback")
    return monkeypatch


@pytest.mark.django_db
def test_seeds_broker_app_with_skip_authorization_when_env_set(environment):
    Command().seed_mcp_broker_application()

    app = Application.objects.get(name=CLIENT_NAME)
    assert app.client_id == "broker-client-id"
    assert app.client_type == "confidential"
    assert app.authorization_grant_type == "authorization-code"
    assert app.skip_authorization is True
    assert app.redirect_uris == "https://example.test/oauth/callback"


@pytest.mark.django_db
@pytest.mark.parametrize("variable", list(Variable))
def test_skips_broker_app_when_a_variable_is_missing(environment, variable):
    environment.delenv(variable)
    command = Command()

    command.seed_mcp_broker_application()

    assert command._skip_reason == f"{variable} not set"
    assert not Application.objects.filter(name=CLIENT_NAME).exists()


@pytest.mark.django_db
def test_fails_on_a_secret_that_reads_as_a_hash(environment):
    environment.setenv(Variable.CLIENT_SECRET, make_password("broker-secret"))

    with pytest.raises(CommandError, match=Variable.CLIENT_SECRET):
        Command().seed_mcp_broker_application()

    assert not Application.objects.filter(name=CLIENT_NAME).exists()
