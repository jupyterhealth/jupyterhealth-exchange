"""
The JheSetting registry: a key an app declares (AppConfig.jhe_settings, gathered by
core.services.jhe_settings.registered_settings) is validated on both edit paths, the REST API and
the Django admin form; undeclared keys are unchanged. Saving or deleting a row drops its
get_setting() cache entry.
"""

import json

import pytest
from django.apps import apps
from django.contrib.admin.sites import site
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import RequestFactory
from rest_framework.test import APIClient

from core.admin import JheSettingAdmin
from core.jhe_settings_specs import CORE_SETTINGS
from core.management.commands.seed import Command as SeedCommand
from core.models import JheSetting
from core.patient_access.settings import SPECS as PATIENT_ACCESS_SETTINGS
from core.services import jhe_settings
from core.services.jhe_settings import (
    SettingSpec,
    SettingValueType,
    build_registry,
    get_setting,
    get_spec,
    registered_settings,
)

EXPIRATION_DAYS = "auth.patient.invitation_expiration_days"
REDEMPTION_WINDOW_HOURS = "auth.patient.invitation_redemption_window_hours"

# A value no message should ever repeat back.
SENTINEL = -987654


@pytest.fixture
def superuser_client(superuser):
    client = APIClient()
    client.default_format = "json"
    client.force_authenticate(superuser)
    return client


@pytest.fixture
def saved(db):
    def _saved(key: str, value_type: str, value) -> JheSetting:
        setting = JheSetting(key=key, value_type=value_type)
        setting.set_value(value_type, value)
        setting.save()
        return setting

    return _saved


@pytest.fixture
def clear_cache():
    cache.clear()
    yield
    cache.clear()


def _even(value: object) -> None:
    if not isinstance(value, int) or value % 2:
        raise ValueError("must be even")


EVEN = SettingSpec(
    key="test.even", value_type=SettingValueType.INT, help_text="An even number.", example="2", validator=_even
)
TEXT = SettingSpec(key="test.text", value_type=SettingValueType.STRING, help_text="Any text.", example="anything")


@pytest.fixture
def even_registered(monkeypatch):
    """The installed apps' registry plus EVEN, for a test of a validator no app declares."""
    registry = build_registry([*registered_settings().values(), EVEN])
    monkeypatch.setattr(jhe_settings, "registered_settings", lambda: registry)


# ---------------------------------------------------------------- registry


def test_core_declares_its_keys():
    # Its own, and the server-side EHR pull's (core/patient_access/settings.py), which live in this app.
    assert apps.get_app_config("core").jhe_settings == CORE_SETTINGS + PATIENT_ACCESS_SETTINGS
    assert {spec.key for spec in CORE_SETTINGS} == {EXPIRATION_DAYS, REDEMPTION_WINDOW_HOURS}
    assert all(spec.key.startswith("patient_access.") for spec in PATIENT_ACCESS_SETTINGS)
    assert {spec.key for spec in CORE_SETTINGS} <= set(registered_settings())


def test_build_registry_maps_each_key_to_its_spec():
    assert dict(build_registry([EVEN, TEXT])) == {"test.even": EVEN, "test.text": TEXT}
    assert dict(build_registry([])) == {}


def test_build_registry_is_read_only():
    registry = build_registry([EVEN])
    with pytest.raises(TypeError):
        registry["test.text"] = TEXT  # type: ignore[index]


@pytest.mark.parametrize(
    "specs",
    [
        [EVEN, EVEN],
        [EVEN, TEXT, EVEN.model_copy(update={"value_type": SettingValueType.STRING})],
    ],
    ids=["equal specs", "different specs"],
)
def test_build_registry_refuses_a_key_declared_twice(specs):
    with pytest.raises(ImproperlyConfigured, match="test.even"):
        build_registry(specs)


# Every installed app's keys, not only core's: an app's example must pass its own validator.
@pytest.mark.parametrize("spec", registered_settings().values(), ids=lambda s: s.key)
def test_every_registered_example_validates(spec):
    setting = JheSetting(key=spec.key, value_type=spec.value_type)
    example = json.loads(spec.example) if spec.value_type == SettingValueType.JSON else spec.example
    setting.set_value(spec.value_type, example)
    setting.clean()  # raises if the example is not acceptable


def test_seeded_values_satisfy_the_registry(db):
    # Seeding writes rows without validation, so a registered key's seeded type or default could
    # drift from its spec unnoticed. Every seeded row must pass the same check an edit does.
    SeedCommand().seed_jhe_settings()
    seeded = JheSetting.objects.filter(key__in=registered_settings())
    assert seeded.exists()
    for setting in seeded:
        setting.clean()


@pytest.mark.parametrize("key", [EXPIRATION_DAYS, REDEMPTION_WINDOW_HOURS])
@pytest.mark.parametrize("value", [0, -1, True])
def test_invitation_keys_need_a_whole_number_of_1_or_more(key, value):
    setting = JheSetting(key=key, value_type="int", value_int=value)
    with pytest.raises(ValidationError) as excinfo:
        setting.clean()
    assert "1 or more" in excinfo.value.message_dict["value_int"][0]


# ---------------------------------------------------------------- REST API


def test_api_rejects_a_bad_value_for_a_registered_key(superuser_client, saved):
    setting = saved(EXPIRATION_DAYS, "int", 7)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": SENTINEL})
    assert r.status_code == 400, r.text
    assert "1 or more" in r.json()["value"][0]
    assert str(SENTINEL) not in r.text
    setting.refresh_from_db()
    assert setting.value_int == 7


def test_api_rejects_the_wrong_type_for_a_registered_key(superuser_client, saved):
    setting = saved(REDEMPTION_WINDOW_HOURS, "int", 12)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"valueType": "string", "value": "12"})
    assert r.status_code == 400, r.text
    assert "must have value type int" in r.json()["valueType"][0]  # the API renders camelCase


def test_api_accepts_a_good_value_for_a_registered_key(superuser_client, saved):
    setting = saved(EXPIRATION_DAYS, "int", 7)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": "30"})
    assert r.status_code == 200, r.text
    assert r.json()["resolvedValue"] == 30


@pytest.mark.parametrize("value", [True, False, 1.9, 0.5], ids=["true", "false", "1.9", "0.5"])
@pytest.mark.parametrize("key", [EXPIRATION_DAYS, "free.form.int"], ids=["registered", "unregistered"])
def test_api_refuses_a_bool_or_a_fraction_for_an_int_row(superuser_client, saved, key, value):
    # Refused before int() can turn it into a whole number nobody sent (true -> 1, 1.9 -> 1),
    # which a registered validator would then accept. The stored value survives the refusal.
    setting = saved(key, "int", 7)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": value})
    assert r.status_code == 400, r.text
    assert r.json()["value"] == ["Invalid int"]
    setting.refresh_from_db()
    assert setting.value_int == 7


def test_api_create_refuses_a_bool_for_an_int_row(superuser_client, db):
    r = superuser_client.post("/api/v1/jhe_settings", {"key": EXPIRATION_DAYS, "valueType": "int", "value": True})
    assert r.status_code == 400, r.text
    assert not JheSetting.objects.filter(key=EXPIRATION_DAYS).exists()


@pytest.mark.parametrize("value", ["30", 30, 30.0], ids=["string", "int", "whole float"])
def test_api_stores_a_whole_number_however_it_is_spelled(superuser_client, saved, value):
    setting = saved(EXPIRATION_DAYS, "int", 7)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": value})
    assert r.status_code == 200, r.text
    setting.refresh_from_db()
    assert setting.value_int == 30


def test_an_infinite_float_is_not_an_int():
    with pytest.raises(ValidationError):
        JheSetting(key="free.form.int").set_value("int", float("inf"))


def test_api_create_validates_a_registered_key(superuser_client, db):
    r = superuser_client.post("/api/v1/jhe_settings", {"key": EXPIRATION_DAYS, "valueType": "int", "value": 0})
    assert r.status_code == 400, r.text
    assert "value" in r.json()
    assert not JheSetting.objects.filter(key=EXPIRATION_DAYS).exists()


def test_api_leaves_unregistered_keys_alone(superuser_client, saved):
    setting = saved("free.form", "int", 1)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": SENTINEL})
    assert r.status_code == 200, r.text
    assert r.json()["helpText"] is None and r.json()["example"] is None


def test_api_uncoercible_value_is_a_400_not_a_500(superuser_client, saved):
    # set_value used to raise jsonschema's ValidationError, which DRF does not translate.
    setting = saved("free.form.int", "int", 1)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": f"seven{SENTINEL}"})
    assert r.status_code == 400, r.text
    assert r.json()["value"] == ["Invalid int"]
    assert str(SENTINEL) not in r.text


def test_api_value_the_database_would_refuse_is_a_400_not_a_500(superuser_client, saved):
    # The API runs the model's full validation for every key, so an int outside the column's
    # range is refused before the database sees it.
    setting = saved("free.form.int", "int", 1)
    r = superuser_client.patch(f"/api/v1/jhe_settings/{setting.id}", {"value": 2**31})
    assert r.status_code == 400, r.text
    assert "value" in r.json()
    setting.refresh_from_db()
    assert setting.value_int == 1


def test_api_duplicate_key_is_a_400(superuser_client, saved):
    saved("free.form", "string", "a")
    r = superuser_client.post("/api/v1/jhe_settings", {"key": "free.form", "valueType": "string", "value": "b"})
    assert r.status_code == 400, r.text
    assert "key" in r.json()


def test_api_exposes_help_and_example_for_registered_keys(superuser_client, saved):
    setting = saved(REDEMPTION_WINDOW_HOURS, "int", 12)
    r = superuser_client.get(f"/api/v1/jhe_settings/{setting.id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["helpText"] == get_spec(REDEMPTION_WINDOW_HOURS).help_text
    assert body["example"] == "12"


# ---------------------------------------------------------------- Django admin form


def _admin_form(setting: JheSetting, superuser, **overrides):
    request = RequestFactory().get("/admin/core/jhesetting/")
    request.user = superuser
    form_class = JheSettingAdmin(JheSetting, site).get_form(request, setting)
    data = {
        "key": setting.key,
        "value_type": setting.value_type,
        "value_string": setting.value_string or "",
        "value_int": "" if setting.value_int is None else setting.value_int,
        "value_float": "" if setting.value_float is None else setting.value_float,
        "value_json": "" if setting.value_json is None else json.dumps(setting.value_json),
    }
    if setting.value_bool:
        data["value_bool"] = "on"
    data.update(overrides)
    return form_class(data=data, instance=setting)


def test_admin_form_rejects_a_bad_value_for_a_registered_key(saved, superuser):
    setting = saved(EXPIRATION_DAYS, "int", 7)
    form = _admin_form(setting, superuser, value_int=SENTINEL)
    assert not form.is_valid()
    assert "1 or more" in form.errors["value_int"][0]
    assert str(SENTINEL) not in str(form.errors)


def test_admin_form_rejects_a_missing_value_for_a_registered_key(saved, superuser):
    setting = saved(EXPIRATION_DAYS, "int", 7)
    form = _admin_form(setting, superuser, value_int="")
    assert not form.is_valid()
    assert "needs a value" in form.errors["value_int"][0]


def test_admin_form_accepts_a_good_value_and_unregistered_keys(saved, superuser):
    assert _admin_form(saved(EXPIRATION_DAYS, "int", 7), superuser, value_int=30).is_valid()
    assert _admin_form(saved("free.form", "string", "x"), superuser, value_string="anything").is_valid()


def test_admin_form_uses_a_registered_validator(saved, superuser, even_registered):
    setting = saved("test.even", "int", 2)
    assert not _admin_form(setting, superuser, value_int=3).is_valid()
    assert _admin_form(setting, superuser, value_int=4).is_valid()


def test_admin_add_form_without_a_value_type_is_a_form_error(db, superuser):
    form = _admin_form(JheSetting(), superuser, key=EXPIRATION_DAYS, value_type="", value_int=7)
    assert not form.is_valid()
    assert "value_type" in form.errors


# ---------------------------------------------------------------- cache invalidation


# Tests run inside a transaction that never commits, so on_commit callbacks are captured and run
# by hand.


def test_save_drops_the_cached_value(saved, clear_cache, django_capture_on_commit_callbacks):
    setting = saved("free.form", "string", "before")
    assert get_setting("free.form") == "before"
    with django_capture_on_commit_callbacks(execute=True):
        setting.set_value("string", "after")
        setting.save()
    assert get_setting("free.form") == "after"


def test_delete_drops_the_cached_value(saved, clear_cache, django_capture_on_commit_callbacks):
    setting = saved("free.form", "string", "before")
    assert get_setting("free.form") == "before"
    with django_capture_on_commit_callbacks(execute=True):
        setting.delete()
    assert get_setting("free.form", "default") == "default"


def test_the_cached_value_is_dropped_only_after_the_commit(saved, clear_cache, django_capture_on_commit_callbacks):
    setting = saved("free.form", "string", "before")
    assert get_setting("free.form") == "before"
    with django_capture_on_commit_callbacks() as callbacks:
        setting.set_value("string", "after")
        setting.save()
        assert get_setting("free.form") == "before"
    assert len(callbacks) == 1
    callbacks[0]()
    assert get_setting("free.form") == "after"
