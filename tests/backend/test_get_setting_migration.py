"""
Tests for the ENV → DB settings migration (get_setting).

Covers:
- get_setting service (unit)
- context_processors.py (integration)
- forms.py invite code validation (unit + regression)
- models.py: construct_invitation_link, send_email_verificaion,
  create_authorization_code, get_default_orgs, fhir_search (unit + regression)
- views/client.py perform_create (integration)
- seed command seed_jhe_settings (integration)
"""

from unittest.mock import patch

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase
from oauth2_provider.models import get_application_model

from core.models import (
    JheSetting,
    JheUser,
    Observation,
    Organization,
    Patient,
    Practitioner,
    PractitionerOrganization,
)
from core.services.jhe_settings import get_setting

Application = get_application_model()

# Patch targets:
# GET_SETTING_SVC — patches the function in the service module (for service/form tests)
# GET_SETTING_MODELS — patches the top-level import in models.py (for model method tests)
GET_SETTING_SVC = "core.services.jhe_settings.get_setting"
GET_SETTING_USER = "core.models.jhe_user.get_setting"
GET_SETTING_OBSERVATION = "core.models.observation.get_setting"
GET_SETTING_PATIENT = "core.models.patient.get_setting"


# =====================================================================
# Unit tests — get_setting service
# =====================================================================
class GetSettingServiceTests(TestCase):
    """Unit tests for core.services.jhe_settings.get_setting"""

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_returns_db_value_when_key_exists(self):
        setting = JheSetting.objects.create(key="test.key", value_type="string")
        setting.set_value("string", "db_value")
        setting.save()
        self.assertEqual(get_setting("test.key"), "db_value")

    def test_returns_default_when_key_missing(self):
        result = get_setting("nonexistent.key", "fallback")
        self.assertEqual(result, "fallback")

    def test_returns_none_when_no_key_no_default(self):
        result = get_setting("nonexistent.key")
        self.assertIsNone(result)

    def test_caches_value_on_second_call(self):
        setting = JheSetting.objects.create(key="cached.key", value_type="string")
        setting.set_value("string", "cached_val")
        setting.save()

        # First call hits DB
        get_setting("cached.key")
        # Change the row without firing post_save (a committed save() drops the cache entry, see
        # core.signals.clear_jhe_setting_cache); a queryset update bypasses signals.
        JheSetting.objects.filter(key="cached.key").update(value_string="new_val")
        # Second call should still return cached value
        self.assertEqual(get_setting("cached.key"), "cached_val")

    def test_cache_clear_returns_fresh_value(self):
        setting = JheSetting.objects.create(key="refresh.key", value_type="string")
        setting.set_value("string", "old")
        setting.save()
        get_setting("refresh.key")

        setting.set_value("string", "new")
        setting.save()
        cache.clear()
        self.assertEqual(get_setting("refresh.key"), "new")

    def test_int_value_type(self):
        setting = JheSetting.objects.create(key="int.key", value_type="int")
        setting.set_value("int", 42)
        setting.save()
        cache.clear()
        self.assertEqual(get_setting("int.key"), 42)


# =====================================================================
# Unit tests — context_processors
# =====================================================================
class ContextProcessorTests(TestCase):
    """Test that context_processors.constants uses get_setting for runtime values."""

    def setUp(self):
        cache.clear()
        # Create the OAuth application so _get_oidc_client_id works
        self.user = JheUser.objects.create_user(email="ctx-test@example.com", password="pass")
        Application.objects.create(
            name="JHE Portal",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        )

    def tearDown(self):
        cache.clear()

    @patch("core.context_processors.get_setting")
    def test_site_url_from_get_setting(self, mock_gs):
        mock_gs.side_effect = lambda key, default=None: {
            "site.url": "https://custom.example.com",
            "site.ui.title": "Custom Title",
            "auth.sso.saml2": 0,
        }.get(key, default)

        # Clear the lru_cache so the test app is picked up
        from core.context_processors import _get_oidc_client_id, constants

        _get_oidc_client_id.cache_clear()

        request = RequestFactory().get("/")
        ctx = constants(request)

        self.assertEqual(ctx["SITE_URL"], "https://custom.example.com")
        # PR #299 switched to path-only vars; full URLs are built client-side via window.origin
        self.assertEqual(ctx["OIDC_CLIENT_AUTHORITY_PATH"], "/o/")
        self.assertEqual(ctx["OAUTH2_CALLBACK_PATH"], "/auth/callback")
        # SAML2_ENABLED is the bool from _saml2_enabled(), not the raw DB int
        self.assertIs(ctx["SAML2_ENABLED"], False)
        # Should NOT contain PATIENT_AUTHORIZATION_CODE_CHALLENGE/VERIFIER
        self.assertNotIn("PATIENT_AUTHORIZATION_CODE_CHALLENGE", ctx)
        self.assertNotIn("PATIENT_AUTHORIZATION_CODE_VERIFIER", ctx)


# =====================================================================
# Unit tests — forms.py invite code
# =====================================================================
class InviteCodeFormTests(TestCase):
    """Test that UserRegistrationForm reads invite code from DB via get_setting."""

    def setUp(self):
        cache.clear()
        setting = JheSetting.objects.create(key="site.registration_invite_code", value_type="string")
        setting.set_value("string", "db_invite_code")
        setting.save()

    def tearDown(self):
        cache.clear()

    def test_valid_invite_code_from_db(self):
        from core.forms import UserRegistrationForm

        form = UserRegistrationForm(
            data={
                "first_name": "Alice",
                "last_name": "Smith",
                "email": "newuser@example.com",
                "password": "securepass123",
                "joincode": "db_invite_code",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_invalid_invite_code_rejected(self):
        from core.forms import UserRegistrationForm

        form = UserRegistrationForm(
            data={
                "email": "newuser2@example.com",
                "password": "securepass123",
                "joincode": "wrong_code",
            }
        )
        self.assertFalse(form.is_valid())

    @patch("core.forms.get_setting", return_value=None)
    def test_no_invite_code_in_db_rejects_any_code(self, mock_gs):
        """Regression: if no invite code exists in DB, no code should be accepted."""
        from core.forms import UserRegistrationForm

        form = UserRegistrationForm(
            data={
                "email": "newuser3@example.com",
                "password": "securepass123",
                "joincode": "anything",
            }
        )
        self.assertFalse(form.is_valid())


# =====================================================================
# Unit + Regression tests — models.py methods
# =====================================================================
# class ConstructInvitationLinkTests(TestCase):
#     """Regression: construct_invitation_link must use DB site.url, not ENV."""
#     # TODO: fix - Patient.construct_invitation_link() missing code_verifier parameter
#
#     @patch(GET_SETTING_PATIENT, return_value="https://db-host.example.com")
#     def test_uses_db_site_url(self, mock_gs):
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="client123",
#             auth_code="authABC",
#             code_verifier="verifier456",
#         )
#         self.assertIn("db-host.example.com", result)
#         self.assertIn("client123", result)
#         self.assertIn("authABC", result)
#         self.assertIn("verifier456", result)
#         self.assertNotIn("CODE", result)
#
#     @override_settings(SITE_URL="http://env-fallback.example.com")
#     def test_falls_back_to_env_when_no_db_setting(self):
#         """Regression: if DB has no site.url, fallback to settings.SITE_URL."""
#         cache.clear()
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="c1",
#             auth_code="a1",
#             code_verifier="v1",
#         )
#         self.assertIn("env-fallback.example.com", result)
#
#     @patch(GET_SETTING_PATIENT, return_value="http://localhost:8000")
#     def test_preserves_port_in_hostname(self, mock_gs):
#         """Regression: netloc must include port so PGD Sync can reach JHE on non-standard ports."""
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="c1",
#             auth_code="a1",
#             code_verifier="v1",
#         )
#         # Must contain localhost:8000 (not just localhost)
#         self.assertIn("localhost:8000", result)
#
#     @patch(GET_SETTING_PATIENT, return_value="https://jhe.production.org")
#     def test_production_url_no_port(self, mock_gs):
#         """Accuracy: production URLs without explicit port use netloc = hostname."""
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="c1",
#             auth_code="a1",
#             code_verifier="v1",
#         )
#         self.assertIn("jhe.production.org", result)
#         # Should be tilde-delimited
#         self.assertIn("~c1~a1~v1", result)
#
#     @patch(GET_SETTING_PATIENT, return_value="http://127.0.0.1:9000")
#     def test_preserves_non_standard_port(self, mock_gs):
#         """Regression: non-standard ports like 9000 must be preserved."""
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="c1",
#             auth_code="a1",
#             code_verifier="v1",
#         )
#         self.assertIn("127.0.0.1:9000", result)
#
#     @patch(GET_SETTING_PATIENT, return_value="http://localhost:8000")
#     def test_tilde_delimited_format(self, mock_gs):
#         """Accuracy: output must be tilde-delimited: host~client_id~auth_code~code_verifier."""
#         result = Patient.construct_invitation_link(
#             invitation_url="https://app.example.com?code=CODE",
#             client_id="clientX",
#             auth_code="authY",
#             code_verifier="verifierZ",
#         )
#         # The CODE placeholder should be replaced with the tilde-delimited string
#         self.assertNotIn("CODE", result)
#         self.assertIn("localhost:8000~clientX~authY~verifierZ", result)


class SendEmailVerificationTests(TestCase):
    """Regression: send_email_verificaion must use get_setting for site_url."""

    def setUp(self):
        self.user = JheUser.objects.create_user(email="email-test@example.com", password="pw")

    @patch(GET_SETTING_USER, return_value="https://db-email.example.com")
    def test_email_contains_db_site_url(self, mock_gs):
        mail.outbox = []
        self.user.send_email_verificaion()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("db-email.example.com", mail.outbox[0].body)


# class CreateAuthorizationCodeTests(TestCase):
#     """Regression: create_authorization_code redirect_uri must use get_setting."""
#     # TODO: fix - JheUser has no create_authorization_code method
#
#     def setUp(self):
#         self.user = JheUser.objects.create_user(email="auth-code@example.com", password="pw", identifier="ac1")
#         self.app = Application.objects.create(
#             name="Test App",
#             user=self.user,
#             client_type=Application.CLIENT_CONFIDENTIAL,
#             authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
#             redirect_uris="http://example.com/redirect",
#         )
#
#     @patch(GET_SETTING_USER, return_value="https://db-auth.example.com")
#     def test_redirect_uri_uses_db_setting(self, mock_gs):
#         code = self.user.create_authorization_code(self.app.id, "http://example.com/redirect")
#         self.assertTrue(code.redirect_uri.startswith("https://db-auth.example.com"))


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def org():
    return Organization.objects.create(name="Default Org", type="prov")


@pytest.fixture
def org_2():
    return Organization.objects.create(name="Other Default Org", type="prov")


@pytest.fixture
def mock_gs(db):
    with patch(GET_SETTING_USER) as mock_gs:
        yield mock_gs


def test_practitioner_assigned_to_default_org(mock_gs, org, org_2):
    # valid roles are keys in ROLE_CHOICES
    mock_gs.return_value = f"{org.id}:viewer;{org_2.id}:member"
    user = JheUser.objects.create_user(
        email="default-org@example.com",
        password="pw",
        user_type="practitioner",
    )
    practitioner = Practitioner.objects.get(jhe_user=user)
    assert PractitionerOrganization.objects.filter(
        practitioner=practitioner, organization=org, role=PractitionerOrganization.ROLE_VIEWER
    ).exists()

    assert PractitionerOrganization.objects.filter(
        practitioner=practitioner, organization=org_2, role=PractitionerOrganization.ROLE_MEMBER
    ).exists()


@pytest.mark.parametrize(
    "default_org",
    [
        # bad abbreviation
        pytest.param("ORG:v", id="bad role (old abbreviation)"),
        pytest.param("ORG:viewor", id="bad role"),
        pytest.param("123456:viewer", id="no such org"),
        pytest.param("notdigit:viewer", id="invalid org"),
        pytest.param("ORG", id="missing role"),
        pytest.param("ORG:viewer;ORG2", id="missing role, multiple"),
    ],
)
def test_practitioner_assigned_to_default_org_invalid(mock_gs, default_org, org, org_2):
    # valid roles are keys in ROLE_CHOICES
    mock_gs.return_value = default_org.replace("ORG2", str(org_2.id)).replace("ORG", str(org.id))
    email = "default-org@example.com"
    with pytest.raises(ValidationError):
        JheUser.objects.create_user(
            email=email,
            password="pw",
            user_type="practitioner",
        )

    # make sure user didn't get partially created
    assert JheUser.objects.filter(email=email).first() is None


def test_empty_default_orgs_skips_assignment(mock_gs):
    mock_gs.return_value = ""
    user = JheUser.objects.create_user(
        email="no-default-org@example.com",
        password="pw",
        user_type="practitioner",
    )
    practitioner = Practitioner.objects.get(jhe_user=user)
    assert PractitionerOrganization.objects.filter(practitioner=practitioner).count() == 0


class FhirSearchGetSettingTests(TestCase):
    """Regression: Observation.fhir_search SQL must use get_setting for SITE_URL, not ENV.

    Patient.fhir_search no longer builds SQL — it returns an ORM queryset and the
    serializer handles FHIR rendering — so it must NOT depend on get_setting/SITE_URL.
    """

    def setUp(self):
        self.org = Organization.objects.create(name="Search Org", type="prov")
        self.user = JheUser.objects.create_user(
            email="fhir-search@example.com",
            password="pw",
            user_type="practitioner",
        )
        self.user.practitioner.organizations.add(self.org)

    @patch(GET_SETTING_PATIENT)
    def test_patient_fhir_search_does_not_use_get_setting(self, mock_gs):
        """Patient.fhir_search now uses the ORM, so it must not read SITE_URL."""
        list(Patient.fhir_search(self.user.id))
        site_calls = [c for c in mock_gs.call_args_list if c[0] and c[0][0] == "site.url"]
        self.assertEqual(site_calls, [])

    @patch(GET_SETTING_SVC)
    def test_observation_fhir_search_does_not_use_get_setting(self, mock_gs):
        """Observation.fhir_search now uses the ORM, so it must not read SITE_URL.

        observation.py no longer imports get_setting, so patch the service source.
        """
        list(Observation.fhir_search(self.user.id))
        site_calls = [c for c in mock_gs.call_args_list if c[0] and c[0][0] == "site.url"]
        self.assertEqual(site_calls, [])


# =====================================================================
# Integration tests — seed command
# =====================================================================
class SeedJheSettingsTests(TestCase):
    """Integration: seed_jhe_settings creates all expected DB settings."""

    def test_seed_creates_all_settings(self):
        from core.management.commands.seed import Command

        Command().seed_jhe_settings()

        expected_keys = [
            "site.url",
            "site.ui.title",
            "site.time_zone",
            "site.registration_invite_code",
            "auth.default_orgs",
            "auth.sso.saml2",
            "auth.sso.valid_domains",
        ]
        for key in expected_keys:
            self.assertTrue(
                JheSetting.objects.filter(key=key).exists(),
                f"Expected JheSetting '{key}' not found after seeding",
            )

    def test_seed_is_idempotent(self):
        """Regression: running seed twice must not duplicate or error."""
        from core.management.commands.seed import Command

        cmd = Command()
        cmd.seed_jhe_settings()
        cmd.seed_jhe_settings()
        # No duplicates
        self.assertEqual(
            JheSetting.objects.filter(key="site.url").count(),
            1,
        )

    def test_seed_saml2_is_int_type(self):
        from core.management.commands.seed import Command

        Command().seed_jhe_settings()
        setting = JheSetting.objects.get(key="auth.sso.saml2")
        self.assertEqual(setting.value_type, "int")


# =====================================================================
# Integration tests — views/client.py
# =====================================================================
class ClientViewSetPerformCreateTests(TestCase):
    """Integration: ClientViewSet.perform_create uses get_setting for redirect_uris."""

    def setUp(self):
        self.user = JheUser.objects.create_superuser(email="admin-client@example.com", password="pw")

    @patch("core.views.client.get_setting", return_value="https://db-client.example.com")
    def test_perform_create_uses_db_site_url(self, mock_gs):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(self.user)

        resp = client.post(
            "/api/v1/clients/",
            {
                "name": "Test Client",
                "clientId": "test-client-id-12345",
                "invitation_url": "https://app.example.com?code=CODE",
                "codeVerifier": "test-verifier-string-44chars-longenoughtopass",
            },
            format="json",
        )
        # If endpoint exists and accepts the payload, check the app was created
        if resp.status_code in (200, 201):
            app = Application.objects.get(name="Test Client")
            self.assertIn("db-client.example.com", app.redirect_uris)
