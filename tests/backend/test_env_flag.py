"""How a boolean is read from the environment: `DEBUG=false` must mean false."""

import pytest

from jhe.settings import env_flag, env_text


@pytest.mark.parametrize("value", ["1", "true", "True", "YES", "on"])
def test_true_spellings(monkeypatch, value):
    monkeypatch.setenv("JHE_TEST_FLAG", value)
    assert env_flag("JHE_TEST_FLAG") is True


@pytest.mark.parametrize("value", ["0", "false", "False", "no", "off", "", "  "])
def test_false_spellings(monkeypatch, value):
    """`bool()` of any non-empty string is true; that is what this replaces."""
    monkeypatch.setenv("JHE_TEST_FLAG", value)
    assert env_flag("JHE_TEST_FLAG") is False


def test_unset(monkeypatch):
    monkeypatch.delenv("JHE_TEST_FLAG", raising=False)
    assert env_flag("JHE_TEST_FLAG") is False


@pytest.mark.parametrize("value", ["", None])
def test_text_that_is_empty_or_unset_is_the_default(monkeypatch, value):
    """`os.getenv(name, default)` returns "" for `NAME=`, which an env file or a compose file
    produces for a variable named without a value."""
    if value is None:
        monkeypatch.delenv("JHE_TEST_TEXT", raising=False)
    else:
        monkeypatch.setenv("JHE_TEST_TEXT", value)
    assert env_text("JHE_TEST_TEXT", "/tmp/default") == "/tmp/default"


def test_text_that_is_set_is_used(monkeypatch):
    monkeypatch.setenv("JHE_TEST_TEXT", "/data/pulls")
    assert env_text("JHE_TEST_TEXT", "/tmp/default") == "/data/pulls"
