"""Where outgoing mail goes: to the relay when there is one. Without one, to the log only in
development or when the install asks for it, and otherwise nowhere, because every message
carries its recipient's address and its links and login codes."""

import os
import subprocess
import sys

import pytest
from django.conf import settings
from django.core.mail import EmailMessage, get_connection

from jhe.settings import OutgoingMail, outgoing_mail

MAIL_VARIABLES = frozenset({"SMTP_HOST", "DEBUG", "SMTP_LOG_WITHOUT_RELAY"})
DISCARD_WARNING = "Outgoing mail (invitations, verification links, login codes) is discarded"


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("log_without_relay", [False, True])
def test_relay_whenever_there_is_one(debug: bool, log_without_relay: bool) -> None:
    assert outgoing_mail("smtp.example.org", debug, log_without_relay) is OutgoingMail.RELAY


@pytest.mark.parametrize("smtp_host", [None, ""])
@pytest.mark.parametrize(("debug", "log_without_relay"), [(True, False), (False, True), (True, True)])
def test_log_without_a_relay_only_in_development_or_when_asked(
    smtp_host: str | None, debug: bool, log_without_relay: bool
) -> None:
    assert outgoing_mail(smtp_host, debug, log_without_relay) is OutgoingMail.LOG


@pytest.mark.parametrize("smtp_host", [None, ""])
def test_discarded_without_a_relay_otherwise(smtp_host: str | None) -> None:
    assert outgoing_mail(smtp_host, debug=False, log_without_relay=False) is OutgoingMail.DISCARD


def load_settings(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Load the settings in a fresh interpreter with only the given mail variables set, and
    print the backend they chose. The warning is logged at import, so it can only be seen
    this way."""
    environ = {name: value for name, value in os.environ.items() if name not in MAIL_VARIABLES}
    return subprocess.run(
        [sys.executable, "-c", "from jhe import settings; print(settings.EMAIL_BACKEND)"],
        cwd=settings.BASE_DIR,
        env=environ | {"JHE_IGNORE_DOTENV": "1"} | env,
        capture_output=True,
        text=True,
        check=True,
    )


def test_no_relay_outside_development_discards_mail_with_a_warning() -> None:
    loaded = load_settings({})
    assert loaded.stdout.strip() == OutgoingMail.DISCARD
    assert DISCARD_WARNING in loaded.stderr


@pytest.mark.parametrize(
    ("env", "backend"),
    [
        ({"SMTP_HOST": "smtp.example.org"}, OutgoingMail.RELAY),
        ({"DEBUG": "1"}, OutgoingMail.LOG),
        ({"SMTP_LOG_WITHOUT_RELAY": "true"}, OutgoingMail.LOG),
    ],
)
def test_no_warning_when_mail_is_sent_or_logged(env: dict[str, str], backend: OutgoingMail) -> None:
    loaded = load_settings(env)
    assert loaded.stdout.strip() == backend
    assert DISCARD_WARNING not in loaded.stderr


def test_a_discarded_message_leaves_nothing_in_the_output(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    message = EmailMessage(
        "Your sign-in code",
        "Your code is ABC-123",
        to=["patient@example.org"],
        connection=get_connection(OutgoingMail.DISCARD),
    )
    assert message.send() == 1
    output = capsys.readouterr()
    for detail in ("patient@example.org", "Your sign-in code", "ABC-123"):
        assert detail not in output.out + output.err + caplog.text
