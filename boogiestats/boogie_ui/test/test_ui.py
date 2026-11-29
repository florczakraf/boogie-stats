import pytest
from django.contrib.auth.models import User
from django.urls import reverse

from boogiestats.boogie_api.choices import (
    GSIntegration,
    IdentityProvider,
    LeaderboardSource,
)
from boogiestats.boogie_api.models import GSStatus, Player, PlayerIdentity, Score
from boogiestats.boogie_ui.forms import EditPlayerForm


def test_successful_login(client, player):
    response = client.post(reverse("login"), data={"gs_api_key": "playerkey"}, follow=True)

    assert response.status_code == 200
    assert "Signed-in successfully" in response.content.decode()


def test_failed_login(client, player):
    response = client.post(reverse("login"), data={"gs_api_key": "non-existent"}, follow=True)

    assert response.status_code == 401
    assert "Invalid GS API Key" in response.content.decode()


def test_full_account_cannot_log_in_with_gs_api_key(client, player):
    player.enable_password_login("fulluser", "a-strong-password-123")

    response = client.post(reverse("login"), data={"gs_api_key": "playerkey"}, follow=True)

    assert response.status_code == 401
    assert "only allows you to use the APIs, not to log in" in response.content.decode()
    assert "_auth_user_id" not in client.session


def test_full_account_can_log_in_with_username_and_password(client, player):
    player.enable_password_login("fulluser", "a-strong-password-123")

    response = client.post(
        reverse("login"),
        data={"username": "fulluser", "password": "a-strong-password-123"},
        follow=True,
    )

    assert response.status_code == 200
    assert "Signed-in successfully" in response.content.decode()
    assert client.session["_auth_user_id"] == str(player.user.pk)


def test_register_creates_a_full_account(client):
    response = client.post(
        reverse("register"),
        data={"username": "newuser", "password1": "a-strong-password-123", "password2": "a-strong-password-123"},
        follow=True,
    )

    player = Player.objects.get(user__username="newuser")
    assert response.status_code == 200
    assert "Account created successfully" in response.content.decode()
    assert player.has_full_access is True
    assert player.name == "newuser"
    assert player.machine_tag == "NEWU"
    assert client.session["_auth_user_id"] == str(player.user.pk)


def test_registered_account_can_attach_a_gs_api_key(client):
    client.post(
        reverse("register"),
        data={"username": "newuser", "password1": "a-strong-password-123", "password2": "a-strong-password-123"},
    )
    player = Player.objects.get(user__username="newuser")

    response = client.post(reverse("add_identity"), data={"gs_api_key": NEW_KEY}, follow=True)

    assert response.status_code == 200
    assert "GrooveStats API key attached to your profile." in response.content.decode()
    assert PlayerIdentity.get_by_gs_api_key(NEW_KEY) == player


def test_register_rejects_duplicate_username(client):
    User.objects.create_user(username="takenuser", password="a-strong-password-123")

    response = client.post(
        reverse("register"),
        data={"username": "TakenUser", "password1": "a-strong-password-123", "password2": "a-strong-password-123"},
    )

    assert response.status_code == 200
    assert "already exists" in response.content.decode()
    assert not Player.objects.filter(user__username="TakenUser").exists()


def test_register_rejects_password_shorter_than_12_characters(client):
    response = client.post(
        reverse("register"),
        data={"username": "newuser", "password1": "short-pass1", "password2": "short-pass1"},
    )

    assert response.status_code == 200
    assert "password is too short" in response.content.decode()
    assert not Player.objects.filter(user__username="newuser").exists()


def test_register_rejects_mismatching_passwords(client):
    response = client.post(
        reverse("register"),
        data={"username": "newuser", "password1": "a-strong-password-123", "password2": "a-strong-password-321"},
    )

    assert response.status_code == 200
    assert "The two password fields didn’t match" in response.content.decode()
    assert not Player.objects.filter(user__username="newuser").exists()


def test_create_account_rejects_mismatching_passwords(client, player):
    client.force_login(player.user)

    response = client.post(
        reverse("create_account"),
        data={
            "username": "playeraccount",
            "password1": "a-strong-password-123",
            "password2": "a-strong-password-312",
        },
        follow=True,
    )

    player.refresh_from_db()
    assert response.status_code == 200
    assert "two password fields didn’t match" in response.content.decode()
    assert player.has_full_access is False
    assert not player.user.check_password("a-strong-password-123")
    assert not player.user.check_password("a-strong-password-312")


def test_create_account_makes_the_player_full_and_preserves_the_session(client, player):
    client.force_login(player.user)

    response = client.post(
        reverse("create_account"),
        data={
            "username": "playeraccount",
            "password1": "a-strong-password-123",
            "password2": "a-strong-password-123",
        },
        follow=True,
    )

    player.refresh_from_db()
    assert response.status_code == 200
    assert "Account created successfully" in response.content.decode()
    assert player.has_full_access is True
    assert player.user.username == "playeraccount"
    assert player.user.check_password("a-strong-password-123")
    assert client.session["_auth_user_id"] == str(player.user.pk)
    assert client.get(reverse("edit")).status_code == 200


def test_create_account_rejects_duplicate_username(client, player):
    client.force_login(player.user)
    User.objects.create_user(username="takenuser", password="a-strong-password-123")

    response = client.post(
        reverse("create_account"),
        data={
            "username": "TakenUser",
            "password1": "a-strong-password-123",
            "password2": "a-strong-password-123",
        },
        follow=True,
    )

    player.refresh_from_db()
    assert response.status_code == 200
    assert "already exists" in response.content.decode()
    assert player.has_full_access is False


def test_create_account_rejects_invalid_password(client, player):
    client.force_login(player.user)

    response = client.post(
        reverse("create_account"),
        data={"username": "playeraccount", "password1": "123", "password2": "123"},
        follow=True,
    )

    player.refresh_from_db()
    assert response.status_code == 200
    assert "password is too short" in response.content.decode()
    assert "password is too common" in response.content.decode()
    assert "password is entirely numeric" in response.content.decode()
    assert player.has_full_access is False


def test_full_account_can_remove_its_last_gs_api_key(client, player):
    player.enable_password_login("fulluser", "a-strong-password-123")
    client.force_login(player.user)
    identity = player.identities.get()

    response = client.post(reverse("remove_identity", kwargs={"identity_id": identity.id}), follow=True)

    assert response.status_code == 200
    assert "GrooveStats API key removed from your profile." in response.content.decode()
    assert player.identities.count() == 0
    assert player.has_full_access is True


NEW_KEY = "newkeynewkeynewkeynewkeynewkeyne"


def test_add_identity_attaches_a_second_key(client, player):
    client.force_login(player.user)

    response = client.post(reverse("add_identity"), data={"gs_api_key": NEW_KEY}, follow=True)

    assert response.status_code == 200
    assert "GrooveStats API key attached to your profile." in response.content.decode()
    assert player.identities.count() == 2
    assert PlayerIdentity.get_by_gs_api_key(NEW_KEY) == player
    assert PlayerIdentity.get_by_gs_api_key("playerkey") == player  # old key still works


def test_add_identity_requires_login(client, player):
    response = client.post(reverse("add_identity"), data={"gs_api_key": NEW_KEY}, follow=True)

    assert response.request["PATH_INFO"] == reverse("login")
    assert player.identities.count() == 1


def test_add_identity_rejects_bad_key(client, player):
    client.force_login(player.user)

    response = client.post(reverse("add_identity"), data={"gs_api_key": "too-short"}, follow=True)

    assert "GrooveStats API key attached to your profile." not in response.content.decode()
    assert player.identities.count() == 1


def test_add_identity_rejects_duplicate_key(client, player):
    client.force_login(player.user)
    player.identities.create(provider=IdentityProvider.GS_API_KEY, external_id=Player.gs_api_key_to_bs_api_key(NEW_KEY))

    response = client.post(reverse("add_identity"), data={"gs_api_key": NEW_KEY}, follow=True)

    assert "already attached to your profile." in response.content.decode()
    assert player.identities.count() == 2


OTHER_KEY = "otherkeyotherkeyotherkeyotherkey"


def test_add_identity_rejects_key_used_by_other_player(client, player, rival1):
    client.force_login(player.user)
    rival1.identities.create(
        provider=IdentityProvider.GS_API_KEY, external_id=Player.gs_api_key_to_bs_api_key(OTHER_KEY)
    )

    response = client.post(
        reverse("add_identity"),
        data={"gs_api_key": OTHER_KEY},
        follow=True,
    )

    assert "already used by another profile." in response.content.decode()
    assert player.identities.count() == 1


def test_remove_identity_retires_the_key(client, player):
    client.force_login(player.user)
    identity = player.identities.create(
        provider=IdentityProvider.GS_API_KEY, external_id=Player.gs_api_key_to_bs_api_key(NEW_KEY)
    )

    response = client.post(reverse("remove_identity", kwargs={"identity_id": identity.id}), follow=True)

    assert response.status_code == 200
    assert "GrooveStats API key removed from your profile." in response.content.decode()
    assert player.identities.count() == 1
    assert PlayerIdentity.get_by_gs_api_key(NEW_KEY) is None
    assert PlayerIdentity.get_by_gs_api_key("playerkey") == player


def test_cannot_remove_the_last_identity(client, player):
    client.force_login(player.user)
    identity = player.identities.get()

    response = client.post(reverse("remove_identity", kwargs={"identity_id": identity.id}), follow=True)

    assert "You can't remove your last GrooveStats API key" in response.content.decode()
    assert player.identities.count() == 1


def test_cannot_remove_someone_elses_identity(client, player, rival1):
    client.force_login(player.user)
    foreign_identity = rival1.identities.get()

    response = client.post(reverse("remove_identity", kwargs={"identity_id": foreign_identity.id}), follow=True)

    assert response.status_code == 405
    assert rival1.identities.count() == 1


def test_edit_form_does_not_touch_identities(player):
    form = EditPlayerForm(
        data={
            "machine_tag": "XX",
            "name": "XX",
            "gs_integration": GSIntegration.REQUIRE,
            "leaderboard_source": LeaderboardSource.BS,
            "rivals": [],
        },
        instance=player,
    )

    assert form.is_valid()
    form.save()

    assert player.identities.count() == 1
    assert PlayerIdentity.get_by_gs_api_key("playerkey") == player


def test_managing_rivals_requires_login(client, player, rival1):
    response = client.post(reverse("remove_rival", kwargs={"player_id": rival1.id}), follow=True)

    assert response.request["PATH_INFO"] == reverse("login")
    player.refresh_from_db()
    assert player.rivals.filter(id=rival1.id).exists()

    player.rivals.remove(rival1)
    player.save()

    response = client.post(reverse("add_rival", kwargs={"player_id": rival1.id}), follow=True)
    assert response.request["PATH_INFO"] == reverse("login")
    player.refresh_from_db()
    assert not player.rivals.filter(id=rival1.id).exists()


def test_managing_rivals(client, player, rival1):
    client.force_login(player.user)
    assert player.rivals.filter(id=rival1.id).exists()

    response = client.post(reverse("remove_rival", kwargs={"player_id": rival1.id}), follow=True)
    assert response.status_code == 200
    assert "Removed RIV1 from your rivals" in response.content.decode()

    player.refresh_from_db()
    assert not player.rivals.filter(id=rival1.id).exists()

    response = client.post(reverse("add_rival", kwargs={"player_id": rival1.id}), follow=True)
    assert response.status_code == 200
    assert "Added RIV1 to your rivals" in response.content.decode()

    player.refresh_from_db()
    assert player.rivals.filter(id=rival1.id).exists()


@pytest.mark.parametrize(
    ["is_owner_logged_in", "gs_status", "are_buttons_expected"],
    [
        (True, GSStatus.OK, False),
        (True, GSStatus.ERROR, True),
        (True, GSStatus.SKIPPED, True),
        (False, GSStatus.OK, False),
        (False, GSStatus.ERROR, False),
        (False, GSStatus.SKIPPED, False),
    ],
)
def test_show_gs_submission_buttons(client, player, is_owner_logged_in, gs_status, are_buttons_expected):
    score: Score = player.scores.first()
    score.gs_status = gs_status
    score.save()

    if is_owner_logged_in:
        client.force_login(player.user)

    response = client.get(reverse("score", kwargs={"pk": score.pk}))

    assert gs_status.label in response.content.decode()
    assert ("Submit to GS" in response.content.decode()) is are_buttons_expected
    assert ("Mark as successfully submitted" in response.content.decode()) is are_buttons_expected


def test_marking_score_as_submitted_to_gs_requires_login(client, player):
    score: Score = player.scores.first()
    score.gs_status = GSStatus.ERROR
    score.save()

    response = client.post(reverse("mark_score_as_gs_submitted", kwargs={"pk": score.pk}), follow=True)
    score.refresh_from_db()

    assert response.request["PATH_INFO"] == reverse("login")
    assert score.gs_status == GSStatus.ERROR


def test_marking_score_as_submitted_to_gs_for_fails_for_not_owned_scores(client, player, rival1):
    score: Score = player.scores.first()
    score.gs_status = GSStatus.ERROR
    score.save()

    client.force_login(rival1.user)
    response = client.post(reverse("mark_score_as_gs_submitted", kwargs={"pk": score.pk}), follow=True)
    score.refresh_from_db()

    assert response.request["PATH_INFO"] == reverse("score", kwargs={"pk": score.pk})
    assert score.gs_status == GSStatus.ERROR
    assert "You can only modify your own scores" in response.content.decode()


def test_marking_score_as_submitted_to_gs_for_owned_scores(client, player):
    score: Score = player.scores.first()
    score.gs_status = GSStatus.ERROR
    score.save()

    client.force_login(player.user)
    response = client.post(reverse("mark_score_as_gs_submitted", kwargs={"pk": score.pk}), follow=True)
    score.refresh_from_db()

    assert response.request["PATH_INFO"] == reverse("score", kwargs={"pk": score.pk})
    assert score.gs_status == GSStatus.OK
    assert "Score marked as successfully submitted to GS" in response.content.decode()
