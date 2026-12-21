"""The ``JheSetting`` keys the core app owns and validates, declared on ``CoreConfig.jhe_settings``.

Two keys are registered for now; more will be added later.
"""

from __future__ import annotations

from core.services.jhe_settings import SettingSpec, SettingValueType


def positive_int(value: object) -> None:
    # bool is a subclass of int in Python, so True would otherwise pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("must be a whole number of 1 or more")


CORE_SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="auth.patient.invitation_expiration_days",
        value_type=SettingValueType.INT,
        help_text="How many days an unused patient invitation link stays valid.",
        example="7",
        validator=positive_int,
    ),
    SettingSpec(
        key="auth.patient.invitation_redemption_window_hours",
        value_type=SettingValueType.INT,
        help_text="How many hours a used patient invitation link keeps working, so the patient can open it again.",
        example="12",
        validator=positive_int,
    ),
)
