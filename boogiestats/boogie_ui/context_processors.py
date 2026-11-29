from django.conf import settings

from boogiestats.boogie_api.utils import search_enabled
from boogiestats.boogie_ui.turnstile import turnstile_enabled


def logo(request):
    return {"BS_LOGO_PATH": settings.BS_LOGO_PATH, "BS_LOGO_CREDITS": settings.BS_LOGO_CREDITS}


def search(request):
    return {"BS_SEARCH_ENABLED": search_enabled()}


def turnstile(request):
    return {
        "BS_TURNSTILE_ENABLED": turnstile_enabled(),
        "BS_TURNSTILE_SITE_KEY": settings.BS_TURNSTILE_SITE_KEY,
    }
