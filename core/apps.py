import atexit

from django.apps import AppConfig
from django.core.signals import setting_changed

from core.jhe_settings_specs import CORE_SETTINGS
from core.patient_access.settings import SPECS as PATIENT_ACCESS_SETTINGS
from core.services.jhe_settings import SettingSpec, registered_settings


def _patient_access_setting_changed(*, setting, **kwargs):
    # Tests override the deploy-time settings; the module is rebuilt to match.
    if setting.startswith("PATIENT_ACCESS_"):
        from core.patient_access.wiring import configure

        configure()


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    # The JheSetting keys this app owns (core.services.jhe_settings). Each app declares its own;
    # the server-side EHR pull's live in this app too, under `patient_access.`.
    jhe_settings: tuple[SettingSpec, ...] = CORE_SETTINGS + PATIENT_ACCESS_SETTINGS

    def ready(self) -> None:
        import core.signals  # noqa
        from core.patient_access.wiring import configure, release_all

        # Build the registry now, so a key declared twice stops startup instead of the first save.
        registered_settings()
        # The server-side EHR pull: off, and nothing built, unless PATIENT_ACCESS_ENABLED is true.
        configure()
        setting_changed.connect(_patient_access_setting_changed)
        atexit.register(release_all)
