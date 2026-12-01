from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.models import User

from boogiestats.boogie_api.models import PlayerIdentity


class GSApiKeyBackend(BaseBackend):
    def authenticate(self, request, gs_api_key=None, **kwargs):
        if not gs_api_key:
            return None

        player = PlayerIdentity.get_by_gs_api_key(gs_api_key)
        if player is None or player.has_full_access:
            return None

        return player.user

    def get_user(self, user_id):
        try:
            return User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return None
