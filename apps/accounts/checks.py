"""Deploy-time guards for the accounts app."""

from django.conf import settings
from django.core.checks import Error, Tags, register

from apps.integrations import twilio_verify


@register(Tags.security, deploy=True)
def two_factor_on_in_production(app_configs, **kwargs) -> list[Error]:
    """`TWO_FACTOR_ENABLED` off means a password alone signs staff and planners in. It exists
    for local development and the e2e rig only, so a release with it off must not ship."""
    if settings.DEBUG or settings.TWO_FACTOR_ENABLED:
        return []
    return [
        Error(
            "TWO_FACTOR_ENABLED is off — a password alone signs staff and planners in.",
            hint="Unset TWO_FACTOR_ENABLED (it defaults to on) or set it to True.",
            id="accounts.E001",
        )
    ]


@register(Tags.security, deploy=True)
def sign_in_texts_configured(app_configs, **kwargs) -> list[Error]:
    """Sign-in codes are texted through Twilio Verify. Without its keys every code falls back
    to email, so a release with codes on and the keys blank must not ship."""
    if settings.DEBUG or not settings.TWO_FACTOR_ENABLED or twilio_verify.configured():
        return []
    return [
        Error(
            "Twilio Verify keys are unset — sign-in codes can only go by email.",
            hint=("Set TWILIO_API_KEY_SID, TWILIO_API_KEY_SECRET and TWILIO_VERIFY_SERVICE_SID."),
            id="accounts.E002",
        )
    ]
