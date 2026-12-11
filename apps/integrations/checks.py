"""Deploy-time guards for the integrations app."""

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register


@register(Tags.security, deploy=True)
def field_encryption_key_set(app_configs, **kwargs):
    """Stored secrets (QuickBooks tokens and company id, LA passwords) are encrypted with
    FIELD_ENCRYPTION_KEY, kept apart from SECRET_KEY as Intuit requires. An Error, so a
    release without a usable key never ships."""
    keys = settings.FIELD_ENCRYPTION_KEY
    for key in keys:
        try:
            Fernet(key)
        except (ValueError, TypeError):
            return [
                Error(
                    "FIELD_ENCRYPTION_KEY holds a value that is not a Fernet key.",
                    hint="Generate one with Fernet.generate_key(); separate keys with commas.",
                    id="integrations.E002",
                )
            ]
    if keys or settings.DEBUG:
        return []
    return [
        Error(
            "FIELD_ENCRYPTION_KEY is unset — stored secrets would be encrypted with a key "
            "derived from SECRET_KEY.",
            hint="Set FIELD_ENCRYPTION_KEY, then run `manage.py reencrypt_fields` once.",
            id="integrations.E001",
        )
    ]


@register(Tags.security, deploy=True)
def gnet_callback_secret_set(app_configs, **kwargs):
    """A blank GNET_CALLBACK_SECRET refuses every request to `/api/gnet/callback` and
    `/api/gnet/farm-in`. With GNet armed (farm-out or farm-in) nothing the gateway sends
    would land, so the release fails, like payments.E001 for Stripe."""
    armed = settings.GNET_ACTIVE or settings.GNET_FARM_IN_ENABLED
    if settings.DEBUG or not armed or settings.GNET_CALLBACK_SECRET:
        return []
    return [
        Error(
            "GNET_CALLBACK_SECRET is unset while GNet is on — every farm-out callback and "
            "farm-in delivery is refused.",
            hint="Set GNET_CALLBACK_SECRET to the shared secret configured in the gateway.",
            id="integrations.E003",
        )
    ]


@register(Tags.security, deploy=True)
def podium_webhook_secret_set(app_configs, **kwargs):
    """A blank PODIUM_WEBHOOK_SECRET refuses every Podium webhook, so with Podium
    configured no inbound message would reach the inbox."""
    if settings.DEBUG or not settings.PODIUM_CLIENT_ID or settings.PODIUM_WEBHOOK_SECRET:
        return []
    return [
        Error(
            "PODIUM_WEBHOOK_SECRET is unset — every Podium webhook is refused, so no "
            "customer message reaches the inbox.",
            hint="Set it to the secret the webhook was registered with (podium_create_webhook).",
            id="integrations.E004",
        )
    ]


@register(Tags.security, deploy=True)
def calendly_signing_key_set(app_configs, **kwargs):
    """A blank CALENDLY_WEBHOOK_SIGNING_KEY refuses every Calendly webhook, so with
    Calendly configured no booked chat would reach the pipeline."""
    if settings.DEBUG or not settings.CALENDLY_API_TOKEN or settings.CALENDLY_WEBHOOK_SIGNING_KEY:
        return []
    return [
        Error(
            "CALENDLY_WEBHOOK_SIGNING_KEY is unset — every Calendly webhook is refused, so "
            "no booked chat reaches the pipeline.",
            hint="Set it to the key the subscription was created with (calendly_create_webhook).",
            id="integrations.E005",
        )
    ]


@register(Tags.security, deploy=True)
def gnet_api_key_set_for_farm_in(app_configs, **kwargs):
    """With the farm-in receiver on, a blank GNET_API_KEY means no decision reaches GNet:
    accept is refused, and a decline's REJECT fails at once."""
    if not settings.GNET_FARM_IN_ENABLED or settings.GNET_API_KEY:
        return []
    return [
        Warning(
            "GNET_FARM_IN_ENABLED is on but GNET_API_KEY is unset — farm-ins cannot be "
            "accepted and no status reaches GNet.",
            hint="Set GNET_API_KEY to the gateway API key, or turn GNET_FARM_IN_ENABLED off.",
            id="integrations.W002",
        )
    ]
