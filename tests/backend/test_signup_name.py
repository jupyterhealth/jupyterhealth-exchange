"""Sign up asks for a first and last name, and stores them."""

import pytest

from core.models import JheUser
from core.services.jhe_settings import get_setting

EMAIL = "alice@example.org"


def sign_up(client, **overrides):
    data = {
        "joincode": get_setting("site.registration_invite_code"),
        "first_name": "Alice",
        "last_name": "Smith",
        "email": EMAIL,
        "password": "testpass123",
        **overrides,
    }
    return client.post("/accounts/signup/", data)


def test_sign_up_stores_the_name(seeded, client):
    assert sign_up(client).status_code == 302
    user = JheUser.objects.get(email=EMAIL)
    assert (user.first_name, user.last_name) == ("Alice", "Smith")
    assert (user.practitioner.name_given, user.practitioner.name_family) == ("Alice", "Smith")


@pytest.mark.parametrize("field", ["first_name", "last_name"])
@pytest.mark.parametrize("value", ["", "   "])
def test_sign_up_requires_a_name(seeded, client, field, value):
    response = sign_up(client, **{field: value})
    assert response.status_code == 200
    assert field in response.context["form"].errors
    assert not JheUser.objects.filter(email=EMAIL).exists()
