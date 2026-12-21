from django.core.exceptions import ValidationError
from django.db import models

from core.services.jhe_settings import SettingValueType, validate_setting


class JheSetting(models.Model):
    # Built from SettingValueType's plain string values, so the dict and the field's choices
    # match what the migrations recorded.
    JHE_SETTING_VALUE_TYPES = {t.value: t.value for t in SettingValueType}

    key = models.CharField(null=False, blank=False, unique=True)

    value_type = models.TextField(choices=list(JHE_SETTING_VALUE_TYPES.items()))

    value_string = models.TextField(null=True, blank=True)
    value_int = models.IntegerField(null=True, blank=True)
    value_bool = models.BooleanField(null=True, blank=True)
    value_float = models.FloatField(null=True, blank=True)
    value_json = models.JSONField(null=True, blank=True)

    last_updated = models.DateTimeField(auto_now=True)

    def get_value(self):
        return {
            "string": self.value_string,
            "int": self.value_int,
            "bool": self.value_bool,
            "float": self.value_float,
            "json": self.value_json,
        }[self.value_type]

    def clean(self) -> None:
        # Runs on both edit paths: the REST serializer calls full_clean(), and the Django admin's
        # ModelForm does so itself. Registered keys (core.services.jhe_settings) must have their
        # declared type and pass their validator; unregistered keys are not checked. An unknown
        # value_type has already failed field validation, and get_value() cannot read it.
        if self.value_type not in self.JHE_SETTING_VALUE_TYPES:
            return
        validate_setting(self.key, self.value_type, self.get_value())

    def set_value(self, value_type: str, value):
        self.value_type = value_type

        # clear all typed columns first (important)
        self.value_string = None
        self.value_int = None
        self.value_bool = None
        self.value_float = None
        self.value_json = None

        if value_type == "string":
            self.value_string = "" if value is None else str(value)

        elif value_type == "int":
            # int() would turn JSON true into 1 and 1.9 into 1, so the row would hold a value
            # nobody sent, and a registered key's validator would only ever see the 1. A float
            # with no fractional part (3.0) is a whole number and is kept; an infinite one is not.
            if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                raise ValidationError({"value_int": "Invalid int"})
            try:
                self.value_int = int(value)
            except (TypeError, ValueError):
                raise ValidationError({"value_int": "Invalid int"})

        elif value_type == "bool":
            # Accept booleans or common strings
            if isinstance(value, bool):
                self.value_bool = value
            elif isinstance(value, str):
                v = value.strip().lower()
                if v in ("true", "1", "yes", "y", "on"):
                    self.value_bool = True
                elif v in ("false", "0", "no", "n", "off"):
                    self.value_bool = False
                else:
                    raise ValidationError({"value_bool": "Invalid bool"})
            elif isinstance(value, (int, float)) and value in (0, 1):
                self.value_bool = bool(value)
            else:
                raise ValidationError({"value_bool": "Invalid bool"})

        elif value_type == "float":
            try:
                self.value_float = float(value)
            except (TypeError, ValueError):
                raise ValidationError({"value_float": "Invalid float"})

        elif value_type == "json":
            # DRF will usually give you dict/list already
            self.value_json = value

        else:
            raise ValidationError({"value_type": "Unknown value_type"})
