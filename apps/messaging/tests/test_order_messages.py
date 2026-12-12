"""An order's Messages card: the automated sends, the customer's Inbox thread, and the box
that writes to them from the order (client, 2026-12-12)."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.integrations.podium import PodiumAPIError
from apps.leads.factories import LeadFactory
from apps.messaging import history
from apps.messaging.factories import (
    ConversationFactory,
    DeliveryFactory,
    MessageFactory,
    MessageRowFactory,
    TouchPointFactory,
)
from apps.messaging.models import Conversation, Delivery, Message, TouchPoint

pytestmark = pytest.mark.django_db

SEND = "apps.messaging.services.podium.send_message"


@pytest.fixture
def lead():
    return LeadFactory(
        contact=ContactFactory(name="Abbe Murphy", phone="+16308801655", email="abbe@example.com")
    )


@pytest.fixture
def thread(lead):
    return ConversationFactory(contact=lead.contact)


def _delivery(lead, **kwargs) -> Delivery:
    tp = TouchPointFactory(
        lead=lead, message=MessageRowFactory(name="Quote sent"), status=TouchPoint.Status.SENT
    )
    return DeliveryFactory(touchpoint=tp, message=tp.message, status=Delivery.Status.SENT, **kwargs)


def _post(client, lead, **payload):
    return client.post(
        reverse("lead_message_send", args=[lead.pk]),
        data=json.dumps(payload),
        content_type="application/json",
    )


# --- the timeline ---


def test_the_customers_messages_join_the_automated_ones_newest_first(lead, thread):
    sent = _delivery(lead, wording="Your quote is ready")
    asked = MessageFactory(
        conversation=thread,
        direction=Message.Direction.IN,
        body="Can we leave at 5?",
        sender_name="Abbe",
    )
    Message.objects.filter(pk=asked.pk).update(
        created_at=sent.updated_at + timedelta(minutes=5), sent_at=None
    )
    inbound, automated = history.for_lead(lead)
    assert (inbound.name, inbound.wording, inbound.inbound) == (
        "From Abbe",
        "Can we leave at 5?",
        True,
    )
    assert inbound.status == "Received"
    assert (automated.name, automated.wording) == ("Quote sent", "Your quote is ready")


def test_a_mirrored_automated_text_is_one_row_with_its_wording(lead, thread):
    """Podium sends our own texts back to the Inbox: the order shows the send once, and one
    from before wordings were kept reads the mirror's."""
    _delivery(lead, provider_id="uid-1")
    MessageFactory(
        conversation=thread,
        direction=Message.Direction.OUT,
        podium_message_uid="uid-1",
        body="Your quote is ready",
    )
    (row,) = history.for_lead(lead)
    assert (row.name, row.wording) == ("Quote sent", "Your quote is ready")


def test_an_emailed_link_recorded_in_the_inbox_is_one_row(lead, thread):
    _delivery(lead, channel="email", provider_id="mail-9", wording="Pay here\n\nhttps://x.test")
    MessageFactory(
        conversation=thread,
        direction=Message.Direction.OUT,
        podium_message_uid="",
        body="Pay here\n\nhttps://x.test",
    )
    assert [r.name for r in history.for_lead(lead)] == ["Quote sent"]


def test_another_orders_automated_message_stays_on_that_order(lead, thread):
    _delivery(LeadFactory(contact=lead.contact), provider_id="uid-2", wording="Other order")
    MessageFactory(
        conversation=thread,
        direction=Message.Direction.OUT,
        podium_message_uid="uid-2",
        body="Other order",
    )
    assert history.for_lead(lead) == []


def test_a_message_that_failed_says_why(lead, thread):
    MessageFactory(
        conversation=thread,
        direction=Message.Direction.OUT,
        delivery_status=Message.DeliveryStatus.FAILED,
        failure_reason="Landline",
        sender_name="Sam Reyes",
        body="Hi",
    )
    (row,) = history.for_lead(lead)
    assert (row.name, row.status, row.reason) == ("From Sam Reyes", "Failed", "Landline")


def test_the_history_costs_the_same_however_long_the_thread(
    lead, thread, django_assert_max_num_queries
):
    for n in range(20):
        MessageFactory(conversation=thread, body=f"m{n}")
        _delivery(lead)
    with django_assert_max_num_queries(5):
        assert len(history.for_lead(lead)) == 40


# --- the wording kept ---


def test_an_orders_send_keeps_what_it_said(lead):
    from apps.messaging import sender

    row = MessageRowFactory(
        trigger="send_quote",
        recipients=["booking_contact"],
        sms_body="Hello {first_name}",
        subject="Your quote",
        email_body="Hi {first_name}",
    )
    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "u1"}):
        result = sender.send_now(row.key, lead)
    assert {d.channel: d.wording for d in result.deliveries} == {
        "sms": "Hello Abbe",
        "email": "Your quote\n\nHi Abbe",
    }


def test_a_send_tied_to_no_order_keeps_no_wording():
    """An invite or a password reset carries a link nobody else may read."""
    from apps.messaging import sender

    row = MessageRowFactory(sms_body="Reset: {link}")
    tp = TouchPoint(lead=None, message=row, kind=row.key)
    assert sender._wording(tp, row, "sms", {"link": "https://x.test/secret"}) == ""


# --- writing from the order ---


def test_a_text_goes_out_and_starts_the_conversation(client, lead):
    client.force_login(UserFactory(first_name="Sam", last_name="Reyes"))
    with patch(SEND, return_value={"uid": "m1"}) as send:
        resp = _post(client, lead, channel="sms", body="On our way")
    assert resp.status_code == 200
    assert send.call_args.kwargs == {
        "identifier": "+16308801655",
        "body": "On our way",
        "channel_type": "phone",
    }
    message = Message.objects.get(conversation__contact=lead.contact)
    assert (message.body, message.sender_name, message.podium_message_uid) == (
        "On our way",
        "Sam Reyes",
        "m1",
    )
    html = resp.json()["html"]
    assert "On our way" in html
    assert "From Sam Reyes" in html


def test_an_email_goes_to_the_email_on_file(client, lead):
    client.force_login(UserFactory())
    with patch(SEND, return_value={"uid": "m2"}) as send:
        assert _post(client, lead, channel="email", body="Hello").status_code == 200
    assert send.call_args.kwargs["identifier"] == "abbe@example.com"
    assert send.call_args.kwargs["channel_type"] == "email"


def test_a_refused_send_records_nothing(client, lead):
    client.force_login(UserFactory())
    with patch(SEND, side_effect=PodiumAPIError("nope")):
        resp = _post(client, lead, channel="sms", body="Hello")
    assert resp.status_code == 502
    assert resp.json()["ok"] is False
    assert not Conversation.objects.filter(contact=lead.contact).exists()


@pytest.mark.parametrize(
    "payload", [{"channel": "fax", "body": "x"}, {"channel": "sms", "body": "  "}]
)
def test_a_bad_message_is_refused(client, lead, payload):
    client.force_login(UserFactory())
    with patch(SEND) as send:
        assert _post(client, lead, **payload).status_code == 400
    send.assert_not_called()


def test_nothing_goes_while_outbound_is_off(client, lead, settings):
    settings.OUTBOUND_ENABLED = False
    client.force_login(UserFactory())
    with patch(SEND) as send:
        assert _post(client, lead, channel="sms", body="Hello").status_code == 409
    send.assert_not_called()


def test_a_message_is_escaped(client, lead, thread):
    MessageFactory(conversation=thread, body="<script>alert(1)</script>")
    client.force_login(UserFactory())
    html = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "&lt;script&gt;alert(1)" in html
    assert "<script>alert(1)" not in html


def test_the_card_offers_only_the_channels_on_file(client):
    client.force_login(UserFactory())
    both = LeadFactory(contact=ContactFactory(phone="+16308801655", email="a@example.com"))
    none = LeadFactory(contact=ContactFactory(phone="", email=""))
    html = client.get(reverse("lead_detail", args=[both.pk])).content.decode()
    assert "channel = 'sms'" in html and "channel = 'email'" in html
    html = client.get(reverse("lead_detail", args=[none.pk])).content.decode()
    assert "channel = 'sms'" not in html
    assert "Add a phone number or email" in html


def test_staff_only(client, lead):
    with patch(SEND) as send:
        assert _post(client, lead, channel="sms", body="Hello").status_code == 302
    send.assert_not_called()
