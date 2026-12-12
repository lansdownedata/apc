"""The "Send payment link" agent action (spec 2026-08-30 §9).

Sends the customer pay-page link over Podium (SMS preferred, email fallback) and records it
as an outbound message on the conversation, so the office can nudge a no-card order without
waiting for the automated reminder.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging.models import Conversation, Message
from apps.payments.factories import PaymentPlanFactory

pytestmark = pytest.mark.django_db


def _setup(**contact_kwargs):
    contact = ContactFactory(**contact_kwargs)
    lead = LeadFactory(status=Lead.Status.BOOKED, contact=contact)
    PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"), deposit_pct=50)
    return lead


def _owner_client(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def test_sends_over_sms_when_a_phone_exists(client):
    lead = _setup(phone="+15715551212", email="rider@example.com")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}) as send:
        resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 200
    body = resp.json()
    assert body.pop("link").endswith("/pay/")
    assert body == {
        "ok": True,
        "channel": "sms",
        "label": "Card · link sent",
        "state": "set",
    }
    assert send.call_args.kwargs["channel_type"] == "phone"
    assert "/quote/" in send.call_args.kwargs["body"]


def test_falls_back_to_email_when_there_is_no_phone(client):
    lead = _setup(phone="", email="rider@example.com")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m2"}) as send:
        resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    body = resp.json()
    assert body.pop("link").endswith("/pay/")
    assert body == {
        "ok": True,
        "channel": "email",
        "label": "Card · link sent",
        "state": "set",
    }
    send.assert_not_called()  # every email goes through our own mail
    assert mail.outbox[-1].to == ["rider@example.com"]


def test_records_an_outbound_message_on_the_conversation(client):
    lead = _setup(phone="+15715551212", email="rider@example.com")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m3"}):
        client.post(reverse("order_send_pay_link", args=[lead.pk]))
    convo = Conversation.objects.get(contact=lead.contact)
    msg = convo.messages.get()
    assert msg.direction == Message.Direction.OUT
    assert msg.channel == Message.Channel.SMS
    assert "/quote/" in msg.body


def test_refuses_when_the_contact_has_no_phone_or_email(client):
    lead = _setup(phone="", email="")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message") as send:
        resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 400
    assert "No phone or email" in resp.json()["error"]
    send.assert_not_called()


def test_requires_login(client):
    lead = _setup(phone="+15715551212")
    resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 302


def test_requires_payments_access(client):
    lead = _setup(phone="+15715551212")
    client.force_login(UserFactory(role=User.Role.AGENT))
    resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code in (302, 403)


def test_get_not_allowed(client):
    lead = _setup(phone="+15715551212")
    _owner_client(client)
    assert client.get(reverse("order_send_pay_link", args=[lead.pk])).status_code == 405


def test_a_successful_send_stamps_pay_link_sent_at(client):
    lead = _setup(phone="+15715551212")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        client.post(reverse("order_send_pay_link", args=[lead.pk]))
    lead.payment.refresh_from_db()
    assert lead.payment.pay_link_sent_at is not None


def test_a_podium_failure_leaves_pay_link_sent_at_empty(client):
    from apps.integrations.podium import PodiumAPIError

    lead = _setup(phone="+15715551212", email="")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")):
        client.post(reverse("order_send_pay_link", args=[lead.pk]))
    lead.payment.refresh_from_db()
    assert lead.payment.pay_link_sent_at is None


def test_a_payment_error_leaves_pay_link_sent_at_empty(client):
    lead = _setup(phone="", email="")
    _owner_client(client)
    client.post(reverse("order_send_pay_link", args=[lead.pk]))
    lead.payment.refresh_from_db()
    assert lead.payment.pay_link_sent_at is None


# --- a failed text falls back to email, and the link is always there to copy ----------


def _text_fails(error=None):
    from apps.integrations.podium import PodiumNotConnected

    return patch(
        "apps.integrations.podium.send_message",
        side_effect=error or PodiumNotConnected("No Podium credential — authorize at /x/."),
    )


def test_pay_link_falls_back_to_email_when_the_text_fails():
    from apps.payments import services

    lead = _setup(phone="+15715551212", email="rider@example.com")
    with _text_fails():
        result = services.send_pay_link(lead, base_url="https://x.test", sender_name="A")
    assert result.channel == "email"
    assert result.link.startswith("https://x.test")
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["rider@example.com"]
    assert result.errors  # what the text said, for the office
    msg = Conversation.objects.get(contact=lead.contact).messages.get()
    assert msg.channel == Message.Channel.EMAIL
    lead.payment.refresh_from_db()
    assert lead.payment.pay_link_sent_at is not None


def test_pay_link_unsent_still_returns_the_link_and_unclaims():
    from apps.payments import services

    lead = _setup(phone="+15715551212", email="")
    with _text_fails(), pytest.raises(services.PayLinkNotSent) as e:
        services.send_pay_link(lead, base_url="https://x.test", sender_name="A")
    assert e.value.link.startswith("https://x.test")
    lead.payment.refresh_from_db()
    assert lead.payment.pay_link_sent_at is None  # the order stays discardable


def test_pay_link_error_never_shows_a_url_path(client):
    lead = _setup(phone="+15715551212", email="")
    _owner_client(client)
    with _text_fails():
        resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    body = resp.json()
    assert resp.status_code == 502
    assert "/integrations/" not in body["error"] and "/x/" not in body["error"]
    assert body["error"].startswith("The link could not be sent by text or email.")
    assert "Texting is not connected: Settings → Integrations." in body["error"]
    assert body["link"].startswith("http") and "/quote/" in body["link"]


def test_a_failure_that_is_not_a_missing_connection_has_no_connection_hint(client):
    from apps.integrations.models import PodiumCredential
    from apps.integrations.podium import PodiumAPIError

    lead = _setup(phone="+15715551212", email="")
    _owner_client(client)
    with (
        patch.object(PodiumCredential, "current", return_value=object()),
        _text_fails(PodiumAPIError("boom")),
    ):
        body = client.post(reverse("order_send_pay_link", args=[lead.pk])).json()
    assert body["error"] == "The link could not be sent by text or email."
    assert body["link"]


def test_the_view_answers_the_link_on_success(client):
    lead = _setup(phone="+15715551212", email="rider@example.com")
    _owner_client(client)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        body = client.post(reverse("order_send_pay_link", args=[lead.pk])).json()
    assert body["channel"] == "sms" and "/quote/" in body["link"]


def test_the_view_reports_the_email_fallback(client):
    lead = _setup(phone="+15715551212", email="rider@example.com")
    _owner_client(client)
    with _text_fails():
        resp = client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 200 and resp.json()["channel"] == "email"


def test_the_terms_link_falls_back_to_email_too():
    from apps.payments import services

    lead = _setup(phone="+15715551212", email="rider@example.com")
    with _text_fails():
        channel = services.send_terms_link(lead, base_url="https://x.test", sender_name="A")
    assert channel == "email"
