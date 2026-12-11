from unittest.mock import MagicMock, patch

import pytest
import requests
from django.contrib.messages import get_messages
from django.urls import reverse

from apps.integrations import services
from apps.integrations.factories import PodiumCredentialFactory
from apps.integrations.models import PodiumCredential

pytestmark = pytest.mark.django_db


# --- service: authorize URL ------------------------------------------------
def test_build_authorize_url_includes_params(settings):
    settings.PODIUM_CLIENT_ID = "cid"
    settings.PODIUM_REDIRECT_URI = "https://x.ngrok-free.dev/integrations/podium/callback/"
    settings.PODIUM_SCOPES = ["read_messages", "write_contacts"]
    url = services.build_authorize_url("st8")
    assert url.startswith("https://api.podium.com/oauth/authorize?")
    for fragment in ("client_id=cid", "response_type=code", "state=st8", "read_messages"):
        assert fragment in url


def test_the_oauth_urls_follow_the_podium_api_base_setting(settings):
    settings.PODIUM_API_BASE = "http://127.0.0.1:9"
    assert services.build_authorize_url("st8").startswith("http://127.0.0.1:9/oauth/authorize?")
    fake = MagicMock()
    fake.json.return_value = {"access_token": "AT", "expires_in": 36000}
    with patch.object(services.requests, "post", return_value=fake) as post:
        services.exchange_code("the-code")
        services.refresh(PodiumCredential.current())
    assert [c.args[0] for c in post.call_args_list] == ["http://127.0.0.1:9/oauth/token"] * 2


# --- service: token exchange + refresh -------------------------------------
def test_exchange_code_stores_credential():
    fake = MagicMock()
    fake.json.return_value = {
        "access_token": "AT",
        "refresh_token": "RT",
        "expires_in": 36000,
        "scope": "read_messages",
    }
    with patch.object(services.requests, "post", return_value=fake) as post:
        cred = services.exchange_code("the-code")
    assert cred.access_token == "AT"
    assert cred.refresh_token == "RT"
    assert cred.is_expired is False
    assert PodiumCredential.current() == cred
    assert post.call_args.kwargs["data"]["grant_type"] == "authorization_code"
    assert post.call_args.kwargs["data"]["code"] == "the-code"


def test_refresh_keeps_refresh_token_and_updates_access():
    cred = PodiumCredentialFactory(access_token="old", refresh_token="RT")
    fake = MagicMock()
    fake.json.return_value = {"access_token": "NEW", "expires_in": 36000}
    with patch.object(services.requests, "post", return_value=fake) as post:
        updated = services.refresh(cred)
    assert updated.pk == cred.pk
    assert updated.access_token == "NEW"
    assert updated.refresh_token == "RT"
    assert post.call_args.kwargs["data"]["grant_type"] == "refresh_token"


# --- views -----------------------------------------------------------------
@pytest.fixture
def owner(client):
    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User

    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def test_authorize_redirects_to_podium(owner, settings):
    settings.PODIUM_CLIENT_ID = "cid"
    resp = owner.get("/integrations/podium/authorize/")
    assert resp.status_code == 302
    assert resp["Location"].startswith("https://api.podium.com/oauth/authorize")


def test_callback_rejects_bad_state(owner):
    resp = owner.get("/integrations/podium/callback/?code=x&state=wrong")
    assert resp.status_code == 400


def test_callback_happy_path_stores_token(owner):
    client = owner
    session = client.session
    session["podium_oauth_state"] = "st8"
    session.save()
    fake = MagicMock()
    fake.json.return_value = {"access_token": "AT", "refresh_token": "RT", "expires_in": 36000}
    with patch.object(services.requests, "post", return_value=fake):
        resp = client.get("/integrations/podium/callback/?code=c&state=st8")
    assert resp.status_code == 302
    assert resp["Location"] == reverse("podium_settings")
    assert PodiumCredential.current().access_token == "AT"


def test_callback_redirects_with_flash(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()
    fake = MagicMock()
    fake.json.return_value = {"access_token": "AT", "refresh_token": "RT", "expires_in": 36000}
    with patch.object(services.requests, "post", return_value=fake):
        resp = owner.get("/integrations/podium/callback/?code=c&state=st8")

    assert resp.status_code == 302
    assert resp["Location"] == reverse("podium_settings")
    assert [(m.level_tag, str(m)) for m in get_messages(resp.wsgi_request)] == [
        ("success", "Podium connected.")
    ]


def test_callback_error_param_redirects_with_error_flash(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()

    resp = owner.get("/integrations/podium/callback/?error=access_denied&state=st8")

    assert resp.status_code == 302
    assert resp["Location"] == reverse("podium_settings")
    assert [(m.level_tag, str(m)) for m in get_messages(resp.wsgi_request)] == [
        ("error", "Podium did not connect: access_denied")
    ]
    assert PodiumCredential.current() is None


def test_callback_error_with_bad_state_is_400_and_no_flash(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()

    resp = owner.get("/integrations/podium/callback/?error=x&state=wrong")

    assert resp.status_code == 400
    assert list(get_messages(resp.wsgi_request)) == []


def test_callback_refused_code_is_a_flash_not_a_500(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()
    refused = requests.Response()
    refused.status_code = 400
    with patch.object(services.requests, "post", side_effect=requests.HTTPError(response=refused)):
        resp = owner.get("/integrations/podium/callback/?code=c&state=st8")

    assert resp.status_code == 302
    assert resp["Location"] == reverse("podium_settings")
    assert [(m.level_tag, str(m)) for m in get_messages(resp.wsgi_request)] == [
        ("error", "Podium did not connect. Try Connect again.")
    ]
    assert PodiumCredential.current() is None


def test_callback_token_body_without_access_token_is_a_flash(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()
    fake = MagicMock()
    fake.json.return_value = {"error": "invalid_grant"}
    with patch.object(services.requests, "post", return_value=fake):
        resp = owner.get("/integrations/podium/callback/?code=c&state=st8")

    assert resp.status_code == 302
    assert [(m.level_tag, str(m)) for m in get_messages(resp.wsgi_request)] == [
        ("error", "Podium did not connect. Try Connect again.")
    ]
    assert PodiumCredential.current() is None


def test_callback_missing_code_is_400(owner):
    session = owner.session
    session["podium_oauth_state"] = "st8"
    session.save()

    assert owner.get("/integrations/podium/callback/?state=st8").status_code == 400


# --- who may connect Podium (2026-10-25) -------------------------------------
# Connecting replaces the one stored Podium credential every customer message is sent
# with, so only an owner-admin may start or finish it — never an anonymous visitor.


def test_an_anonymous_visitor_cannot_start_connecting_podium(client, settings):
    settings.PODIUM_CLIENT_ID = "cid"
    resp = client.get("/integrations/podium/authorize/")
    assert resp.status_code == 302
    assert "podium.com" not in resp["Location"]
    assert "podium_oauth_state" not in client.session


def test_an_anonymous_visitor_cannot_replace_the_podium_credential(client):
    PodiumCredentialFactory(access_token="OURS")
    session = client.session
    session["podium_oauth_state"] = "st8"
    session.save()
    with patch.object(services.requests, "post") as post:
        resp = client.get("/integrations/podium/callback/?code=c&state=st8")
    assert resp.status_code == 302
    post.assert_not_called()
    assert PodiumCredential.current().access_token == "OURS"


def test_staff_who_are_not_admins_cannot_connect_podium(client, settings):
    from apps.accounts.factories import UserFactory

    settings.PODIUM_CLIENT_ID = "cid"
    client.force_login(UserFactory())
    assert client.get("/integrations/podium/authorize/").status_code == 403
    assert client.get("/integrations/podium/callback/?code=c&state=x").status_code == 403
