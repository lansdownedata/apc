import hashlib
import hmac
import json
from unittest.mock import patch

import pytest
from django.core.cache import cache

from apps.contacts.factories import ContactFactory
from apps.contacts.models import Contact
from apps.integrations import podium, webhooks
from apps.integrations.models import PodiumEvent
from apps.integrations.webhooks import process_podium_webhook
from apps.leads.models import Lead
from apps.messaging.factories import ConversationFactory, MessageFactory
from apps.messaging.models import Conversation, Message, TouchPoint

pytestmark = pytest.mark.django_db


def _received(uid="m1", phone="+15551230000", body="Need a quote", name="Sarah", cuid="c1"):
    return {
        "eventType": "message.received",
        "data": {
            "uid": uid,
            "body": body,
            "contact": {"uid": cuid, "name": name, "phoneNumber": phone},
            "conversation": {"uid": "conv1", "channel": {"type": "phone", "identifier": phone}},
            "location": {"uid": "loc", "organizationUid": "org"},
        },
    }


def test_received_creates_contact_and_conversation_but_no_lead():
    event = process_podium_webhook(_received())
    assert event.event_type == "message.received"
    assert event.processed is True

    msg = Message.objects.get()
    assert msg.is_inbound is True
    assert msg.body == "Need a quote"
    assert msg.podium_message_uid == "m1"
    assert msg.delivery_status == Message.DeliveryStatus.RECEIVED

    contact = Contact.objects.get(phone="+15551230000")
    assert msg.conversation.contact == contact
    assert event.conversation == msg.conversation

    # The whole point: an inbound text is not a lead and gets no touch-points.
    assert Lead.objects.count() == 0
    assert TouchPoint.objects.count() == 0


def test_received_is_idempotent_on_message_uid():
    process_podium_webhook(_received(uid="dup"))
    process_podium_webhook(_received(uid="dup"))
    assert Message.objects.filter(podium_message_uid="dup").count() == 1


def test_received_reuses_an_existing_contacts_conversation():
    contact = ContactFactory(phone="+15559999999", podium_contact_uid="cX")
    convo = ConversationFactory(contact=contact)

    process_podium_webhook(_received(uid="m2", phone="+15559999999", cuid="cX"))

    assert Conversation.objects.count() == 1
    assert Message.objects.get().conversation == convo


def test_received_from_a_contacts_other_number_lands_in_their_thread():
    from apps.contacts.services import add_phone

    contact = ContactFactory(phone="+16175550207")
    add_phone(contact, "+12025550134")
    convo = ConversationFactory(contact=contact)

    process_podium_webhook(_received(uid="m3", phone="+12025550134", cuid=""))

    assert Contact.objects.count() == 1
    assert Message.objects.get().conversation == convo


def test_received_stamps_last_message_at():
    process_podium_webhook(_received())
    assert Conversation.objects.get().last_message_at is not None


def test_received_on_archived_conversation_does_not_reopen_it():
    """Dismissal is permanent — a later text is recorded but stays out of the inbox."""
    contact = ContactFactory(phone="+15551230000")
    ConversationFactory(contact=contact, status=Conversation.Status.ARCHIVED)

    process_podium_webhook(_received())

    convo = Conversation.objects.get()
    assert convo.status == Conversation.Status.ARCHIVED
    assert convo.messages.count() == 1


def test_failed_marks_outbound_message_failed():
    msg = MessageFactory(direction=Message.Direction.OUT, podium_message_uid="mf")
    process_podium_webhook(
        {"eventType": "message.failed", "data": {"uid": "mf", "failureReason": "landline"}}
    )
    msg.refresh_from_db()
    assert msg.delivery_status == Message.DeliveryStatus.FAILED
    assert msg.failure_reason == "landline"


def _sent(uid="s1", phone="+15551230000", body="On our way!", contact_uid="c1", conv_uid="conv1"):
    return {
        "eventType": "message.sent",
        "data": {
            "uid": uid,
            "body": body,
            "contact": {"uid": contact_uid, "phoneNumber": phone},
            "conversation": {"uid": conv_uid, "channel": {"type": "phone", "identifier": phone}},
        },
    }


def test_sent_updates_existing_message_by_uid_no_duplicate():
    contact = ContactFactory(phone="+15551230000", podium_contact_uid="c1")
    convo = ConversationFactory(contact=contact)
    msg = MessageFactory(
        conversation=convo,
        direction=Message.Direction.OUT,
        podium_message_uid="s1",
        delivery_status="",
        sent_at=None,
    )

    event = process_podium_webhook(_sent(uid="s1"))

    msg.refresh_from_db()
    assert msg.delivery_status == Message.DeliveryStatus.SENT
    assert msg.sent_at is not None
    assert Message.objects.filter(podium_message_uid="s1").count() == 1
    assert event.conversation == convo


def test_sent_unknown_uid_creates_outbound_message_on_matched_conversation():
    contact = ContactFactory(phone="+15551230000", podium_contact_uid="c1")
    convo = ConversationFactory(contact=contact)

    event = process_podium_webhook(_sent(uid="new-sent-uid"))

    msg = Message.objects.get(podium_message_uid="new-sent-uid")
    assert msg.direction == Message.Direction.OUT
    assert msg.conversation == convo
    assert msg.delivery_status == Message.DeliveryStatus.SENT
    assert event.conversation == convo


def test_sent_replay_of_same_event_stays_one_row():
    contact = ContactFactory(phone="+15551230000", podium_contact_uid="c1")
    ConversationFactory(contact=contact)

    process_podium_webhook(_sent(uid="dup-sent"))
    process_podium_webhook(_sent(uid="dup-sent"))

    assert Message.objects.filter(podium_message_uid="dup-sent").count() == 1


def test_sent_to_an_unknown_number_creates_a_conversation():
    """An agent texting a new number from the Podium web app belongs in the inbox.

    Previously skipped to avoid orphaning a contact on a lead; now that conversations
    are decoupled from leads there is nothing to orphan.
    """
    event = process_podium_webhook(_sent(uid="outreach", phone="+15550000000", contact_uid="new"))

    msg = Message.objects.get(podium_message_uid="outreach")
    assert msg.direction == Message.Direction.OUT
    assert msg.conversation.contact.phone == "+15550000000"
    assert event.conversation == msg.conversation
    assert Lead.objects.count() == 0


def _live_shape(event_type, uid="L1", phone="+17035736008", sender_uid=None, body="hi"):
    """The payload shape Podium actually sends: eventType nested under `metadata`.

    Captured from production (PodiumEvent rows 1-6). Every other fixture in this
    module puts eventType at the top level, which Podium never does — that mismatch
    is why message.sent was silently ingested as inbound.
    """
    return {
        "data": {
            "uid": uid,
            "body": body,
            "sender": {"uid": sender_uid},
            "senderUid": sender_uid,
            "contact": {"uid": "c1", "name": "Mark Shaltanis"},
            "conversation": {"uid": "conv1", "channel": {"type": "phone", "identifier": phone}},
            "location": {"uid": "loc", "organizationUid": "org"},
        },
        "metadata": {"eventUid": "ev-" + uid, "eventType": event_type},
    }


def test_live_shape_sent_is_stored_outbound():
    """Regression: metadata.eventType=message.sent must not land as an inbound message."""
    contact = ContactFactory(phone="+17035736008", podium_contact_uid="c1")
    convo = ConversationFactory(contact=contact)

    event = process_podium_webhook(
        _live_shape("message.sent", uid="LS1", sender_uid="8a320781-agent")
    )

    assert event.event_type == "message.sent"
    msg = Message.objects.get(podium_message_uid="LS1")
    assert msg.direction == Message.Direction.OUT
    assert msg.conversation == convo


def test_live_shape_received_is_stored_inbound():
    event = process_podium_webhook(_live_shape("message.received", uid="LR1"))

    assert event.event_type == "message.received"
    assert Message.objects.get(podium_message_uid="LR1").direction == Message.Direction.IN


def test_unknown_event_type_does_not_fabricate_an_inbound_message():
    """No silent default: an unrecognised event must not become a customer message."""
    event = process_podium_webhook(_live_shape("contact.updated", uid="LU1"))

    assert event.event_type == "contact.updated"
    assert not Message.objects.filter(podium_message_uid="LU1").exists()
    assert event.conversation is None


def test_sent_records_sender_uid_and_resolved_agent_name():
    """Podium sends only a user UID — the agent's name comes from /users."""
    cache.clear()
    contact = ContactFactory(phone="+17035736008", podium_contact_uid="c1")
    ConversationFactory(contact=contact)

    with patch.object(podium, "user_name_map", return_value={"8a320781-agent": "Tarrick Ghannam"}):
        process_podium_webhook(_live_shape("message.sent", uid="LS2", sender_uid="8a320781-agent"))

    msg = Message.objects.get(podium_message_uid="LS2")
    assert msg.podium_sender_uid == "8a320781-agent"
    assert msg.sender_name == "Tarrick Ghannam"


def test_sent_with_unresolvable_sender_still_ingests():
    """A failed /users lookup must not block the message."""
    cache.clear()
    contact = ContactFactory(phone="+17035736008", podium_contact_uid="c1")
    ConversationFactory(contact=contact)

    with patch.object(podium, "user_name_map", return_value={}):
        process_podium_webhook(_live_shape("message.sent", uid="LS3", sender_uid="unknown-agent"))

    msg = Message.objects.get(podium_message_uid="LS3")
    assert msg.podium_sender_uid == "unknown-agent"
    assert msg.sender_name == ""


def test_received_records_contact_name_as_sender():
    process_podium_webhook(_live_shape("message.received", uid="LR2"))

    msg = Message.objects.get(podium_message_uid="LR2")
    assert msg.sender_name == "Mark Shaltanis"
    assert msg.podium_sender_uid == ""


def _signed_podium_post(client, body: bytes, secret: str = "whsec"):
    sig = hmac.new(secret.encode(), b"1." + body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/podium/",
        data=body,
        content_type="application/json",
        HTTP_PODIUM_TIMESTAMP="1",
        HTTP_PODIUM_SIGNATURE=sig,
    )


def test_webhook_view_accepts_post(client, settings):
    settings.PODIUM_WEBHOOK_SECRET = "whsec"
    resp = _signed_podium_post(client, json.dumps(_received(uid="v1")).encode())
    assert resp.status_code == 200
    assert PodiumEvent.objects.filter(event_type="message.received").exists()


def test_webhook_view_rejects_bad_json(client, settings):
    settings.PODIUM_WEBHOOK_SECRET = "whsec"
    resp = _signed_podium_post(client, b"not-json")
    assert resp.status_code == 400


def test_received_matches_e164_contact_when_identifier_not_normalized():
    """Podium identifier arrives without the +; the old exact match would miss it and
    fork a duplicate. The normalized lookup matches the E.164-stored contact instead."""
    contact = ContactFactory(phone="+16175550207")
    convo = ConversationFactory(contact=contact)

    event = process_podium_webhook(_received(uid="mA", phone="6175550207", cuid="", name="Ada"))

    assert Contact.objects.count() == 1, "must not fork a duplicate contact"
    assert event.conversation == convo


def test_received_stores_new_contact_in_e164():
    """A brand-new contact created from an inbound webhook is stored canonical, even
    when the identifier arrives in raw display format."""
    process_podium_webhook(_received(uid="mB", phone="(617) 555-0208", cuid="pod-new", name="New"))

    contact = Contact.objects.get(podium_contact_uid="pod-new")
    assert contact.phone == "+16175550208"


def test_sent_mirror_matches_via_normalized_phone():
    """The outbound mirror is a second, separate match site — it must normalize too."""
    contact = ContactFactory(phone="+16175550207")
    convo = ConversationFactory(contact=contact)

    event = process_podium_webhook(_sent(uid="sA", phone="6175550207", contact_uid=""))

    msg = Message.objects.get(podium_message_uid="sA")
    assert msg.conversation == convo
    assert msg.direction == Message.Direction.OUT
    assert event.conversation == convo


# --- retry idempotency (2026-08-01 incident) ---------------------------------------------
# Podium retried one message.failed delivery 8 times when our responses exceeded its client
# timeout, and each retry wrote another PodiumEvent row. Every delivery carries a stable
# metadata.eventUid, so a retry is identifiable and must be a no-op.


def test_retried_delivery_creates_one_event_row():
    payload = _live_shape("message.failed", uid="retry-1")

    first = process_podium_webhook(payload)
    second = process_podium_webhook(payload)
    third = process_podium_webhook(payload)

    assert PodiumEvent.objects.count() == 1
    assert second.pk == first.pk == third.pk
    assert first.event_uid == "ev-retry-1"


def test_retried_inbound_does_not_reprocess():
    payload = _live_shape("message.received", uid="retry-2")

    process_podium_webhook(payload)
    process_podium_webhook(payload)

    assert PodiumEvent.objects.count() == 1
    assert Message.objects.filter(podium_message_uid="retry-2").count() == 1
    assert Conversation.objects.count() == 1


def test_retry_of_an_unhandled_event_is_still_deduped():
    """Unhandled types are left unprocessed on purpose — retries must not pile up rows."""
    payload = _live_shape("contact.updated", uid="retry-3")

    process_podium_webhook(payload)
    process_podium_webhook(payload)

    assert PodiumEvent.objects.count() == 1
    assert PodiumEvent.objects.get().processed is False


def test_payload_without_event_uid_is_not_deduped():
    """Hand-built and replayed payloads carry no metadata — keep the old behaviour rather
    than collapsing unrelated events onto a single NULL key."""
    process_podium_webhook(_received(uid="no-meta"))
    process_podium_webhook(_received(uid="no-meta"))

    assert PodiumEvent.objects.count() == 2
    assert PodiumEvent.objects.filter(event_uid__isnull=True).count() == 2
    # Message-level dedupe still holds.
    assert Message.objects.filter(podium_message_uid="no-meta").count() == 1


def test_event_uid_is_unique_at_the_database_level():
    """Attempts 1 and 2 overlapped in the real incident, so the app-level pre-check alone
    cannot guarantee one row — the constraint is what does."""
    from django.db import IntegrityError, transaction

    winner = process_podium_webhook(_live_shape("message.failed", uid="retry-race"))

    with pytest.raises(IntegrityError), transaction.atomic():
        PodiumEvent.objects.create(
            event_type="message.failed", payload={}, event_uid=winner.event_uid
        )


def test_insert_race_returns_the_existing_row_instead_of_raising():
    """When the pre-check misses and the INSERT loses, callers still get the winner back."""
    from unittest.mock import patch as _patch

    payload = _live_shape("message.failed", uid="retry-lost")
    winner = process_podium_webhook(payload)

    # Pre-check misses (as it would if the other attempt hadn't committed yet), the INSERT
    # then loses to the unique constraint, and the recovery lookup finds the winner.
    with _patch.object(webhooks, "_event_for_uid", side_effect=[None, winner]):
        result = process_podium_webhook(payload)

    assert result.pk == winner.pk
    assert PodiumEvent.objects.count() == 1


def test_echo_with_a_stored_uid_is_skipped():
    from apps.accounts.factories import SignInCodeFactory

    SignInCodeFactory(podium_message_uid="code-1")
    event = process_podium_webhook(_sent(uid="code-1", body="whatever"))
    assert event.processed is True and event.conversation is None
    assert not Contact.objects.exists()
    assert not Conversation.objects.exists()
    assert not Message.objects.exists()


def test_echo_matching_code_body_is_skipped_without_uid():
    body = "All Pro Charter: your sign-in code is 123456. It expires in 10 minutes."
    event = process_podium_webhook(_sent(uid="unknown", body=body))
    assert event.processed is True
    assert not Contact.objects.exists() and not Message.objects.exists()


def test_a_code_echo_is_stored_without_its_text():
    body = "All Pro Charter: your sign-in code is 123456. It expires in 10 minutes."
    event = process_podium_webhook(_sent(uid="unknown", body=body))
    event.refresh_from_db()
    assert "123456" not in str(event.payload)
    assert event.payload["data"]["uid"] == "unknown"


def test_ordinary_outbound_echo_still_mirrors():
    process_podium_webhook(_sent(uid="plain-1", body="On our way!"))
    assert Message.objects.filter(podium_message_uid="plain-1", direction="out").count() == 1
