import pytest

from hutch.session import _LOGIN_REDIRECT


def _is_out(location):
    return bool(_LOGIN_REDIRECT.search(location.lower()))


@pytest.mark.parametrize("location", [
    "/account/login?next=/home",
    "https://accounts.google.com/servicelogin?x=1",
    "https://accounts.google.com/o/oauth2/v2/auth?client_id=x",   # logged-out oauth bounce
    "/auth/login",
    "/users/sign_in",
    "/signin", "/sign-in", "/logout", "/signout",
    "/sso/saml",
    "/authorize?client_id=x", "/authorize",
])
def test_login_and_logout_bounces_are_out(location):
    assert _is_out(location) is True


@pytest.mark.parametrize("location", [
    "https://myaccount.google.com/general-light?authuser=0",   # the reported false-negative
    "/myaccount?authuser=0",
    "/authorized-apps",                                        # authenticated settings, not a login
    "/authenticator/settings",
    "/dashboard", "/home", "/",
])
def test_authenticated_destinations_are_not_out(location):
    assert _is_out(location) is False
