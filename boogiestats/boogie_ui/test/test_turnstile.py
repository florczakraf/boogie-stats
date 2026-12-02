from unittest.mock import patch

import pytest
import requests
from django.urls import reverse

from boogiestats.boogie_api.models import Player

PASSWORD = "a-strong-password-123"
USERNAME = "newuser"
REGISTER_DATA = {
    "username": USERNAME,
    "password1": PASSWORD,
    "password2": PASSWORD,
}


@pytest.fixture
def turnstile_settings(settings):
    settings.BS_TURNSTILE_SITE_KEY = "site-key"
    settings.BS_TURNSTILE_SECRET_KEY = "secret-key"
    return settings


@pytest.fixture
def turnstile_verify():
    with patch("boogiestats.boogie_ui.turnstile.requests.post") as mocked_post:
        mocked_post.return_value.json.return_value = {"success": True}
        mocked_post.return_value.raise_for_status.return_value = None
        yield mocked_post


def test_widget_not_rendered_when_disabled(client):
    assert b"cf-turnstile" not in client.get(reverse("register")).content
    assert b"cf-turnstile" not in client.get(reverse("login")).content


def test_widget_not_rendered_when_only_site_key_is_set(client, settings):
    settings.BS_TURNSTILE_SITE_KEY = "site-key"

    assert b"cf-turnstile" not in client.get(reverse("register")).content
    assert b"cf-turnstile" not in client.get(reverse("login")).content


def test_widgets_rendered_when_enabled(client, turnstile_settings):
    register_content = client.get(reverse("register")).content.decode()
    login_content = client.get(reverse("login")).content.decode()

    assert register_content.count('class="cf-turnstile') == 1
    assert 'data-sitekey="site-key"' in register_content
    assert "challenges.cloudflare.com/turnstile/v0/api.js" in register_content

    # Login page has two separate forms, so each needs its own token/widget.
    assert login_content.count('class="cf-turnstile') == 2
    assert "challenges.cloudflare.com/turnstile/v0/api.js" in login_content


def test_register_with_valid_token(client, turnstile_settings, turnstile_verify):
    response = client.post(
        reverse("register"),
        data={**REGISTER_DATA, "cf-turnstile-response": "a-token"},
        follow=True,
    )

    assert response.status_code == 200
    assert "Account created successfully" in response.content.decode()
    assert Player.objects.filter(user__username=USERNAME).exists()

    sent = turnstile_verify.call_args.kwargs["data"]
    assert sent["secret"] == "secret-key"
    assert sent["response"] == "a-token"
    assert sent["remoteip"] == "127.0.0.1"


def test_register_rejected_without_token(client, turnstile_settings, turnstile_verify):
    response = client.post(reverse("register"), data=REGISTER_DATA)

    assert response.status_code == 200
    assert "Bot verification failed" in response.content.decode()
    assert not Player.objects.filter(user__username=USERNAME).exists()
    assert not turnstile_verify.called


def test_register_rejected_when_verification_fails(client, turnstile_settings, turnstile_verify):
    turnstile_verify.return_value.json.return_value = {
        "success": False,
        "error-codes": ["invalid-input-response"],
    }

    response = client.post(
        reverse("register"),
        data={**REGISTER_DATA, "cf-turnstile-response": "bad-token"},
    )

    assert response.status_code == 200
    assert "Bot verification failed" in response.content.decode()
    assert not Player.objects.filter(user__username=USERNAME).exists()


def test_register_rejected_when_verification_request_errors(client, turnstile_settings, turnstile_verify):
    turnstile_verify.side_effect = requests.RequestException("network error")

    response = client.post(
        reverse("register"),
        data={**REGISTER_DATA, "cf-turnstile-response": "a-token"},
    )

    assert response.status_code == 200
    assert "Bot verification failed" in response.content.decode()
    assert not Player.objects.filter(user__username=USERNAME).exists()


def test_login_with_password_and_valid_token(client, player, turnstile_settings, turnstile_verify):
    player.enable_password_login("fulluser", PASSWORD)

    response = client.post(
        reverse("login"),
        data={"username": "fulluser", "password": PASSWORD, "cf-turnstile-response": "a-token"},
        follow=True,
    )

    assert response.status_code == 200
    assert "Signed-in successfully" in response.content.decode()
    assert client.session["_auth_user_id"] == str(player.user.pk)


def test_login_with_gs_api_key_and_valid_token(client, player, turnstile_settings, turnstile_verify):
    response = client.post(
        reverse("login"),
        data={"gs_api_key": "playerkey", "cf-turnstile-response": "a-token"},
        follow=True,
    )

    assert response.status_code == 200
    assert "Signed-in successfully" in response.content.decode()
    assert client.session["_auth_user_id"] == str(player.user.pk)


def test_login_rejected_without_token(client, player, turnstile_settings, turnstile_verify):
    player.enable_password_login("fulluser", PASSWORD)

    response = client.post(
        reverse("login"),
        data={"username": "fulluser", "password": PASSWORD},
        follow=True,
    )

    assert response.status_code == 401
    assert "Bot verification failed" in response.content.decode()
    assert "_auth_user_id" not in client.session
    assert not turnstile_verify.called
