"""Message-write helpers.

Three call sites create Message rows — the inbound Podium webhook, the outbound
webhook mirror, and the inbox composer — and all three must stamp the conversation's
`last_message_at`. Routing them through here keeps that from drifting (the Podium
channel map has already been duplicated and diverged once; see apps/messaging/views.py).
"""

from __future__ import annotations

import logging

from django.utils import timezone

from apps.contacts.models import Contact
from apps.core import outbound
from apps.integrations import podium
from apps.integrations.podium import PodiumAPIError, PodiumNotConnected

from .models import Conversation, Message

logger = logging.getLogger(__name__)

# The channels staff can write on, by the name the composers send.
COMPOSE_CHANNELS = {"sms": Message.Channel.SMS, "email": Message.Channel.EMAIL}


class ComposeError(Exception):
    """A message staff wrote that did not go, in words for them, with the HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def conversation_for(contact: Contact) -> Conversation:
    """Get or create the contact's conversation.

    Conversations are created lazily — a contact from the website form or the New Lead
    modal has none until a message is written. Callers must never assume
    `contact.conversation` exists; the reverse OneToOne accessor raises
    `RelatedObjectDoesNotExist` when it doesn't.
    """
    conversation, _ = Conversation.objects.get_or_create(contact=contact)
    return conversation


def _touch(conversation: Conversation, when) -> None:
    """Advance `last_message_at`. Never changes `status` — archiving is permanent."""
    conversation.last_message_at = when
    conversation.save(update_fields=["last_message_at", "updated_at"])


def record_inbound(
    conversation: Conversation,
    *,
    channel: str,
    body: str,
    podium_message_uid: str = "",
    podium_conversation_uid: str = "",
    sender_name: str = "",
) -> Message:
    """Persist a message received from the customer."""
    message = Message.objects.create(
        conversation=conversation,
        direction=Message.Direction.IN,
        channel=channel,
        body=body,
        podium_message_uid=podium_message_uid,
        podium_conversation_uid=podium_conversation_uid,
        sender_name=sender_name,
        delivery_status=Message.DeliveryStatus.RECEIVED,
    )
    _touch(conversation, message.created_at)
    return message


def record_outbound(
    conversation: Conversation,
    *,
    channel: str,
    body: str,
    podium_message_uid: str = "",
    podium_conversation_uid: str = "",
    sender_name: str = "",
    podium_sender_uid: str = "",
) -> Message:
    """Persist a message we sent — from our composer or mirrored from Podium."""
    now = timezone.now()
    message = Message.objects.create(
        conversation=conversation,
        direction=Message.Direction.OUT,
        channel=channel,
        body=body,
        podium_message_uid=podium_message_uid,
        podium_conversation_uid=podium_conversation_uid,
        podium_sender_uid=podium_sender_uid,
        sender_name=sender_name,
        delivery_status=Message.DeliveryStatus.SENT,
        sent_at=now,
    )
    _touch(conversation, now)
    return message


def send_from_staff(contact: Contact, *, channel: str, body: str, sender_name: str) -> Message:
    """Text or email the contact through Podium and record it on their conversation, which
    starts here if they have none. Raises `ComposeError`, with nothing recorded, when it
    can't go."""
    from .sender import PODIUM_CHANNEL, podium_uid

    if not outbound.enabled():
        raise ComposeError(outbound.OFF_MESSAGE, 409)
    if channel not in COMPOSE_CHANNELS:
        raise ComposeError("Channel must be 'sms' or 'email'.")
    if not body:
        raise ComposeError("Message body cannot be blank.")
    identifier = contact.phone if channel == "sms" else contact.email
    if not identifier:
        label = "phone number" if channel == "sms" else "email address"
        raise ComposeError(f"This contact has no {label} on file.")
    try:
        response = podium.send_message(
            identifier=identifier, body=body, channel_type=PODIUM_CHANNEL[channel]
        )
    except (PodiumAPIError, PodiumNotConnected) as exc:
        logger.warning("staff message to contact %s refused: %s", contact.pk, exc)
        raise ComposeError(podium.describe_error(str(exc)), 502) from exc
    return record_outbound(
        conversation_for(contact),
        channel=COMPOSE_CHANNELS[channel],
        body=body,
        podium_message_uid=podium_uid(response),
        sender_name=sender_name,
    )
