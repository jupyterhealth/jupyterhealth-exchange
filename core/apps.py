from django.apps import AppConfig

from core.jhe_settings_specs import CORE_SETTINGS
from core.services.jhe_settings import SettingSpec, registered_settings


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"
    # The JheSetting keys this app owns (core.services.jhe_settings). Each app declares its own.
    jhe_settings: tuple[SettingSpec, ...] = CORE_SETTINGS

    def ready(self) -> None:
        import core.signals  # noqa

        # Build the registry now, so a key declared twice stops startup instead of the first save.
        registered_settings()
