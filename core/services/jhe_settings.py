"""Runtime settings stored in ``JheSetting`` rows, and the registry that describes known keys.

``get_setting`` is the read path every caller uses: one cache lookup, then the row.

Each app declares the keys it owns on its ``AppConfig``, as ``jhe_settings: tuple[SettingSpec, ...]``:
the type a key's value must have, a validator, and the help text and example the settings page
shows. ``registered_settings()`` gathers every installed app's declarations into one read-only
mapping. ``JheSetting.clean`` consults it, so a bad value is refused on both edit paths (the REST
API and the Django admin). Keys nobody declared keep today's behaviour: any type, any value.

The models are imported lazily, so an app's ``apps.py`` can import its specs, and this module,
before the models are loaded.
"""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from django.apps import apps
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from pydantic import BaseModel, ConfigDict

DEFAULT_CACHE_TTL = 60  # seconds


class SettingValueType(StrEnum):
    """The typed columns a ``JheSetting`` row can hold; ``JheSetting.JHE_SETTING_VALUE_TYPES`` is built from it."""

    STRING = "string"
    INT = "int"
    BOOL = "bool"
    FLOAT = "float"
    JSON = "json"

    @property
    def column(self) -> str:
        """The model column that stores a value of this type."""
        return f"value_{self.value}"


Validator = Callable[[Any], None]
"""Checks one value, already coerced to the key's type, and raises ``ValueError`` with a message an
operator can act on. The message must not repeat the value: it is shown in the browser, and a
setting's value can be sensitive."""


class SettingSpec(BaseModel):
    """What the registry knows about one key."""

    model_config = ConfigDict(frozen=True)

    key: str
    value_type: SettingValueType
    help_text: str
    example: str
    validator: Validator | None = None


def build_registry(specs: Iterable[SettingSpec]) -> Mapping[str, SettingSpec]:
    """A read-only mapping from each spec's key to the spec. A key that appears more than once is
    an error, even with equal specs: each app declares only its own keys, so a repeat is always a
    mistake."""
    declared = tuple(specs)
    repeated = sorted(key for key, count in Counter(spec.key for spec in declared).items() if count > 1)
    if repeated:
        raise ImproperlyConfigured(f"JheSetting keys declared more than once: {', '.join(repeated)}")
    return MappingProxyType({spec.key: spec for spec in declared})


@functools.cache
def registered_settings() -> Mapping[str, SettingSpec]:
    """Every key the installed apps declare (``AppConfig.jhe_settings``), built once.
    ``CoreConfig.ready`` calls it, so a key declared twice stops startup instead of the first save."""
    return build_registry(spec for config in apps.get_app_configs() for spec in getattr(config, "jhe_settings", ()))


def get_spec(key: str) -> SettingSpec | None:
    return registered_settings().get(key)


def validate_setting(key: str, value_type: str, value: Any) -> None:
    """Raise Django's ``ValidationError`` if ``value`` is not acceptable for ``key``.

    Errors are keyed by model field (``value_type`` or the typed value column) so the Django admin's
    ModelForm can attach them to the right input; the REST serializer folds the columns onto its one
    ``value`` input. Messages name the key, the rule and the example, never the submitted value.
    Unregistered keys always pass.
    """
    spec = get_spec(key)
    if spec is None:
        return
    if value_type != spec.value_type:
        raise ValidationError({"value_type": f"{key} must have value type {spec.value_type}"})
    if value is None:
        raise ValidationError({spec.value_type.column: f"{key} needs a value (example: {spec.example})"})
    if spec.validator is None:
        return
    try:
        spec.validator(value)
    except ValueError as e:
        raise ValidationError({spec.value_type.column: f"{key} {e} (example: {spec.example})"}) from e


def setting_cache_key(key: str) -> str:
    return f"jhe_setting:{key}"


def get_setting(key: str, default: Any = None) -> Any:
    cache_key = setting_cache_key(key)
    value = cache.get(cache_key)

    if value is not None:
        return value

    # Lazy import to avoid circular dependency with core.models
    from core.models import JheSetting

    try:
        setting = JheSetting.objects.get(key=key)
        value = setting.get_value()
    except JheSetting.DoesNotExist:
        value = default

    cache.set(cache_key, value, DEFAULT_CACHE_TTL)
    return value
