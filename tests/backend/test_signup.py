import pytest

from core.forms import UserRegistrationForm
from core.models import InviteCode, InviteCodeOrganization, JheUser


@pytest.fixture
def invite_code(organization):
    code = "valid"
    invite_code = InviteCode.objects.create(code=code)
    InviteCodeOrganization.objects.create(
        invite_code=invite_code,
        organization=organization,
        role="member",
    )
    return invite_code


@pytest.fixture
def disabled_invite_code(organization):
    code = "disabled"
    invite_code = InviteCode.objects.create(code=code, enabled=False)
    InviteCodeOrganization.objects.create(
        invite_code=invite_code,
        organization=organization,
        role="viewer",
    )
    return invite_code


@pytest.mark.parametrize(
    "code, success, error",
    [
        ("valid", True, None),
        ("VALID", True, None),
        ("VaLiD", True, None),
        ("disabled", False, "Invite Code is invalid"),
        (None, False, "Invite Code is invalid"),
        ("", False, "Invite Code is invalid"),
    ],
)
def test_signup_invite_code(client, organization, invite_code, disabled_invite_code, code, success, error):
    form = dict(email="testuser@example.org", password="abc123")
    if code is not None:
        form["joincode"] = code
    response = client.post("/accounts/signup/", form)

    if not success:
        assert response.status_code == 200
        # could parse HTML for better results
        # ul.errorlist > li
        assert error in response.text
        with pytest.raises(JheUser.DoesNotExist):
            JheUser.objects.get(email=form["email"])
        return

    assert response.status_code == 302
    user = JheUser.objects.get(email=form["email"])
    assert user.is_active
    assert list(user.practitioner.organizations.all()) == [organization]


def test_signup_email_exists(client, user, invite_code):
    form = dict(email=user.email, password="abc123", joincode=invite_code.code)
    response = client.post("/accounts/signup/", form)
    assert response.status_code == 200
    # could parse HTML for better results
    # ul.errorlist > li
    assert "Email already exists" in response.text


# =====================================================================
# Unit tests — forms.py invite code
# =====================================================================
def test_valid_invite_code_from_db(invite_code):

    form = UserRegistrationForm(
        data={
            "email": "newuser@example.com",
            "password": "securepass123",
            "joincode": invite_code.code,
        }
    )
    assert form.is_valid(), form.errors


def test_invalid_invite_code_rejected(db):
    form = UserRegistrationForm(
        data={
            "email": "newuser2@example.com",
            "password": "securepass123",
            "joincode": "wrong_code",
        }
    )
    assert not form.is_valid()


def test_no_invite_code_in_db_rejects_any_code(db):
    """Regression: if no invite code exists in DB, no code should be accepted."""

    form = UserRegistrationForm(
        data={
            "email": "newuser3@example.com",
            "password": "securepass123",
            "joincode": "anything",
        }
    )
    assert not form.is_valid()
