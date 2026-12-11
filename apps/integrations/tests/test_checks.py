import pytest
from django.core.checks import Error, Warning

from apps.integrations import checks


@pytest.mark.parametrize("active,farm_in", [(True, False), (False, True), (True, True)])
def test_blank_callback_secret_with_gnet_armed_fails_the_deploy(settings, active, farm_in):
    """Every GNet request is refused while the secret is blank, so an armed GNet with no
    secret never hears a confirmation, cancellation or farm-in: fail the release."""
    settings.DEBUG = False
    settings.GNET_ACTIVE, settings.GNET_FARM_IN_ENABLED = active, farm_in
    settings.GNET_CALLBACK_SECRET = ""
    [e] = checks.gnet_callback_secret_set(None)
    assert isinstance(e, Error) and e.id == "integrations.E003"
    assert "refused" in e.msg and "unsigned" not in e.msg


@pytest.mark.parametrize(
    "debug,active,farm_in,secret",
    [(True, True, True, ""), (False, False, False, ""), (False, True, True, "s")],
)
def test_callback_secret_check_silent(settings, debug, active, farm_in, secret):
    settings.DEBUG, settings.GNET_CALLBACK_SECRET = debug, secret
    settings.GNET_ACTIVE, settings.GNET_FARM_IN_ENABLED = active, farm_in
    assert checks.gnet_callback_secret_set(None) == []


def test_blank_podium_secret_with_podium_configured_fails_the_deploy(settings):
    settings.DEBUG = False
    settings.PODIUM_CLIENT_ID, settings.PODIUM_WEBHOOK_SECRET = "client", ""
    [e] = checks.podium_webhook_secret_set(None)
    assert isinstance(e, Error) and e.id == "integrations.E004"


@pytest.mark.parametrize(
    "debug,client_id,secret", [(True, "client", ""), (False, "", ""), (False, "client", "s")]
)
def test_podium_secret_check_silent(settings, debug, client_id, secret):
    settings.DEBUG = debug
    settings.PODIUM_CLIENT_ID, settings.PODIUM_WEBHOOK_SECRET = client_id, secret
    assert checks.podium_webhook_secret_set(None) == []


def test_blank_calendly_key_with_calendly_configured_fails_the_deploy(settings):
    settings.DEBUG = False
    settings.CALENDLY_API_TOKEN, settings.CALENDLY_WEBHOOK_SIGNING_KEY = "pat", ""
    [e] = checks.calendly_signing_key_set(None)
    assert isinstance(e, Error) and e.id == "integrations.E005"


@pytest.mark.parametrize(
    "debug,token,key", [(True, "pat", ""), (False, "", ""), (False, "pat", "k")]
)
def test_calendly_key_check_silent(settings, debug, token, key):
    settings.DEBUG = debug
    settings.CALENDLY_API_TOKEN, settings.CALENDLY_WEBHOOK_SIGNING_KEY = token, key
    assert checks.calendly_signing_key_set(None) == []


def test_farm_in_without_api_key_warns_on_deploy(settings):
    settings.GNET_FARM_IN_ENABLED, settings.GNET_API_KEY = True, ""
    [w] = checks.gnet_api_key_set_for_farm_in(None)
    assert isinstance(w, Warning) and w.id == "integrations.W002"


@pytest.mark.parametrize("enabled,key", [(False, ""), (True, "k")])
def test_farm_in_api_key_check_silent(settings, enabled, key):
    settings.GNET_FARM_IN_ENABLED, settings.GNET_API_KEY = enabled, key
    assert checks.gnet_api_key_set_for_farm_in(None) == []
