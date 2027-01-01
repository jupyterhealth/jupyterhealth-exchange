import json
import logging
from functools import lru_cache

from allauth.socialaccount.models import SocialApp
from django.conf import settings
from django.core.cache import cache
from oauth2_provider.models import get_application_model

from core.fhir.config import supported_resource_types
from core.models import DataSource, EhrClientKey, EhrVendor, JheSetting, Organization
from core.models.ehr_brand import CLIENT_TYPES as EHR_CLIENT_TYPES
from core.permissions import ROLE_PERMISSIONS
from core.services.jhe_settings import DEFAULT_CACHE_TTL, get_setting

logger = logging.getLogger(__name__)

# Patient-facing pages show this lockup unless site.ui.logo names a deployment's own mark.
DEFAULT_LOGO = "common/images/jupyterhealth-logo.png"

# The "exactly one SAML SocialApp" gate cached by _saml2_enabled(). A
# post_save/post_delete receiver on SocialApp (core/signals.py) clears it so
# adding or removing an IdP row takes effect at once, not after the TTL.
SAML2_SINGLE_SOCIAL_APP_CACHE_KEY = "saml2_single_social_app"


@lru_cache(maxsize=1)
def _cached_oidc_client_id() -> str:
    """The client id, cached for the process once found. Not finding it raises, and lru_cache
    does not cache exceptions: a fresh install whose `JHE Admin UI` application is created
    after the first request recovers on the next one, without a restart."""
    Application = get_application_model()
    client_id = Application.objects.filter(name="JHE Admin UI").values_list("client_id", flat=True).first()
    if client_id is None:
        raise LookupError("JHE Admin UI")
    return client_id


def _get_oidc_client_id():
    try:
        return _cached_oidc_client_id()
    except LookupError:
        logger.error(
            "Unable to load the OAuth2 client ID for 'JHE Admin UI' from the database. Make sure it is defined in Applications via the django admin interface (/admin/)."
        )
        return None
    except Exception:
        logger.exception("Error looking up OAuth2 client ID for 'JHE Admin UI'")
        return None


_get_oidc_client_id.cache_clear = _cached_oidc_client_id.cache_clear


def _saml2_enabled():
    # The login button's provider_login_url resolves only when exactly one saml
    # SocialApp exists (0 raises DoesNotExist, >1 MultipleObjectsReturned, either
    # of which would 500 the whole login page). Hide the button instead;
    # multi-IdP deployments need per-IdP buttons in a customized template.
    if not get_setting("auth.sso.saml2", 0):
        return False
    # Same TTL cache as get_setting (not lru_cache: SocialApp rows are runtime
    # admin config, so the two gates must go stale together, within 60s).
    enabled = cache.get(SAML2_SINGLE_SOCIAL_APP_CACHE_KEY)
    if enabled is None:
        enabled = SocialApp.objects.filter(provider="saml").count() == 1
        cache.set(SAML2_SINGLE_SOCIAL_APP_CACHE_KEY, enabled, DEFAULT_CACHE_TTL)
    return enabled


def _ehr_query_rows():
    """USCDI Patient Access query-table rows an EHR row may override, for the EHRs admin page."""
    from core.patient_access.vendor_rows import query_rows

    return query_rows()


def constants(request):
    site_url = get_setting("site.url", settings.SITE_URL)
    site_logo = get_setting("site.ui.logo", "")

    return {
        "JHE_VERSION": settings.JHE_VERSION,
        "SITE_TITLE": get_setting("site.ui.title"),
        "SITE_URL": site_url,
        "SITE_LOGO": site_logo or DEFAULT_LOGO,
        "SITE_LOGO_IS_CUSTOM": bool(site_logo),
        "SITE_THEME_CSS": get_setting("site.ui.theme_css", ""),  # static path of a token-override stylesheet
        "OIDC_CLIENT_AUTHORITY_PATH": settings.OIDC_CLIENT_AUTHORITY_PATH,
        "OAUTH2_CALLBACK_PATH": settings.OAUTH2_CALLBACK_PATH,
        "OIDC_CLIENT_ID": _get_oidc_client_id(),
        "SAML2_ENABLED": _saml2_enabled(),
        "ORGANIZATION_TYPES": json.dumps(Organization.ORGANIZATION_TYPES),
        "DATA_SOURCE_TYPES": json.dumps(DataSource.DATA_SOURCE_TYPES),
        "EHR_SUPPORTED_SCOPES": json.dumps(EhrVendor.SUPPORTED_SCOPES),
        "EHR_QUERY_ROWS": json.dumps(_ehr_query_rows()),
        "EHR_SCOPE_VERSIONS": json.dumps(dict(EhrVendor.SCOPE_VERSIONS)),
        "EHR_PATIENT_PORTAL_BASE_SCOPES": EhrVendor.BASE_SCOPES,
        "EHR_CLIENT_TYPES": json.dumps(dict(EHR_CLIENT_TYPES)),
        "EHR_CLIENT_KEY_ALGORITHMS": json.dumps(dict(EhrClientKey.ALGORITHMS)),
        "JHE_SETTING_VALUE_TYPES": json.dumps(JheSetting.JHE_SETTING_VALUE_TYPES),
        "ROLE_PERMISSIONS": json.dumps(ROLE_PERMISSIONS),
        "FHIR_RESOURCES": json.dumps(supported_resource_types()),
    }
