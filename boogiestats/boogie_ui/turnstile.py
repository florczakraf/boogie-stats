import requests
import sentry_sdk
from django.conf import settings
from django.http import HttpRequest

from boogiestats.boogie_api.utils import get_client_ip


def turnstile_enabled() -> bool:
    return bool(settings.BS_TURNSTILE_SITE_KEY and settings.BS_TURNSTILE_SECRET_KEY)


def verify_turnstile(request: HttpRequest) -> bool:
    """Verifies the Cloudflare Turnstile token sent with the request.

    Returns True when Turnstile is disabled or the token is valid.
    """
    if not turnstile_enabled():
        return True

    token = request.POST.get("cf-turnstile-response", "")
    if not token:
        return False

    data = {
        "secret": settings.BS_TURNSTILE_SECRET_KEY,
        "response": token,
    }
    client_ip, _ = get_client_ip(request)
    if client_ip:
        data["remoteip"] = client_ip

    try:
        response = requests.post(
            settings.BS_TURNSTILE_VERIFY_URL,
            data=data,
            timeout=settings.BS_TURNSTILE_TIMEOUT,
        )
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError) as exc:
        sentry_sdk.capture_exception(exc)
        return False

    return bool(result.get("success"))
