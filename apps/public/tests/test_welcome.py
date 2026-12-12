"""What a website lead hears before a quote (client, 2026-12-12): one first message, and no
follow-up until they are quoted."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.messaging import rules, sender
from apps.messaging.models import Delivery, TouchPoint
from apps.public.forms import WeddingRequestForm
from apps.public.services import create_lead_from_booking, create_lead_from_wedding

from .test_services import _data
from .test_wedding_form import _post

pytestmark = pytest.mark.django_db


def _queued(lead) -> list[str]:
    return list(
        TouchPoint.objects.filter(lead=lead, status=TouchPoint.Status.SCHEDULED)
        .order_by("pk")
        .values_list("kind", flat=True)
    )


def test_a_booking_request_queues_the_welcome_and_no_follow_up():
    assert _queued(create_lead_from_booking(_data())) == ["tp1_welcome"]


def test_the_welcome_goes_out_at_its_time(settings):
    settings.OUTBOUND_ENABLED = True
    settings.TOUCHPOINTS_ENABLED = True
    lead = create_lead_from_booking(_data(phone="+16308801655"))
    tp = TouchPoint.objects.get(lead=lead)
    assert tp.scheduled_for > timezone.now() + timedelta(minutes=25)
    TouchPoint.objects.filter(pk=tp.pk).update(scheduled_for=timezone.now())  # its time comes
    tp.refresh_from_db()
    with (
        patch("apps.messaging.sender.podium.send_message", return_value={"uid": "u1"}),
        patch("apps.messaging.sender.quiet.hold_until", return_value=None),
    ):
        sender.deliver(tp)
    sent = Delivery.objects.filter(touchpoint=tp, status=Delivery.Status.SENT)
    assert {d.channel for d in sent} == {"sms", "email"}


def test_a_wedding_already_hears_back_at_once():
    """The details email (the form requires an address) promises a quote within a day: the
    Welcome would thank them a second time."""
    form = WeddingRequestForm(_post())
    assert form.is_valid(), form.errors
    assert _queued(create_lead_from_wedding(form.cleaned_data)) == []


def test_settings_says_who_the_follow_up_is_for():
    assert "Not sent for a website request" in rules.built_in_descriptions("tp2_lead_followup")
