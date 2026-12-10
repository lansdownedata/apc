"""Reservation-anchored touch-points (APC-18-22 engine foundation).

Structure / scheduling / skip-logic only — the message wording is draft copy pending the
client (APC-27), so nothing here asserts a body string.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.dispatch import services as dispatch_services
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.leads.factories import LeadFactory, ServiceTypeFactory
from apps.leads.models import Lead
from apps.messaging import events, sender
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.reservations.factories import ReservationFactory
from apps.reservations.services import set_trip_status

POSTMARK = "apps.notifications.email.deliver_html_email"

pytestmark = pytest.mark.django_db

K = TouchPoint.Kind


def _booked_lead(**kw):
    return LeadFactory(status=Lead.Status.BOOKED, **kw)


def _future(days=30):
    return (timezone.now() + timedelta(days=days)).date()


# --- schedule_service_touchpoints -----------------------------------------------------


def test_schedules_customer_confirmation_at_pickup_minus_72h():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(), pickup_time=None)

    events.schedule_dates(lead)

    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    assert tp.lead_id == lead.pk
    assert tp.scheduled_for == res.pickup_at - timedelta(hours=72)


def test_wedding_trip_also_schedules_the_t7d_message():
    wedding = ServiceTypeFactory(name="Wedding Transportation")
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, service_type=wedding, pickup_date=_future())

    events.schedule_dates(lead)

    tp = TouchPoint.objects.get(reservation=res, kind=K.WED_FINAL_DETAILS)
    assert tp.scheduled_for == res.pickup_at - timedelta(days=7)


def test_non_wedding_trip_gets_no_wedding_message():
    lead = _booked_lead()
    ReservationFactory(lead=lead, pickup_date=_future())
    events.schedule_dates(lead)
    assert not TouchPoint.objects.filter(kind=K.WED_FINAL_DETAILS).exists()


def test_source_leg_id_marks_a_trip_as_a_wedding():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(), source_leg_id="guests-in")
    events.schedule_dates(lead)
    assert TouchPoint.objects.filter(reservation=res, kind=K.WED_FINAL_DETAILS).exists()


def test_trip_without_a_pickup_date_is_skipped():
    lead = _booked_lead()
    ReservationFactory(lead=lead, pickup_date=None)
    events.schedule_dates(lead)
    assert not TouchPoint.objects.filter(kind=K.TRIP_CONFIRM_CUSTOMER).exists()


def test_scheduling_is_idempotent():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    events.schedule_dates(lead)
    events.schedule_dates(lead)
    assert TouchPoint.objects.filter(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER).count() == 1


def test_a_past_anchor_is_still_scheduled():
    """A late booking (< 72h out) still deserves a confirmation."""
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=(timezone.now() + timedelta(hours=12)).date())
    events.schedule_dates(lead)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    assert tp.scheduled_for < timezone.now()


# --- wiring ---------------------------------------------------------------------------


def test_book_lead_schedules_the_service_touchpoints():
    lead = LeadFactory(status=Lead.Status.NEW)
    ReservationFactory(lead=lead, pickup_date=_future())
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        from apps.leads.services import book_lead

        book_lead(lead)
    assert TouchPoint.objects.filter(lead=lead, kind=K.TRIP_CONFIRM_CUSTOMER).count() == 1


def test_reservation_editor_reschedules_on_a_pickup_date_change():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(10))
    events.schedule_dates(lead)
    original = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)

    from apps.reservations.drafts import save_reservation_from_draft

    payload = {
        "trip_type": "transfer",
        "date": _future(20).isoformat(),
        "time": "09:00",
        "passengers": 2,
        "vehicle_id": res.vehicle_id,
        "rate": "185",
        "hours": "1",
        "min_hours": "0",
        "stops": [{"address": "A"}, {"address": "B"}],
    }
    save_reservation_from_draft(lead, payload, instance=res)

    original.refresh_from_db()
    assert original.status == TouchPoint.Status.CANCELLED
    fresh = TouchPoint.objects.get(
        reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER, status=TouchPoint.Status.SCHEDULED
    )
    assert fresh.pk != original.pk


def test_reschedule_cancels_an_already_sent_confirmation_and_makes_a_fresh_one():
    """A trip inside its T-72h window already got the confirmation SENT; the pickup then
    moves further out. The old (now-wrong) SENT row must not block a new one — `_ensure`
    treats any non-CANCELLED row as "already handled"."""
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(2))
    sent = TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        status=TouchPoint.Status.SENT,
        scheduled_for=timezone.now() - timedelta(days=1),
        sent_at=timezone.now() - timedelta(days=1),
    )

    events.reschedule_trip(res)

    sent.refresh_from_db()
    assert sent.status == TouchPoint.Status.CANCELLED
    fresh = TouchPoint.objects.get(
        reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER, status=TouchPoint.Status.SCHEDULED
    )
    assert fresh.scheduled_for == res.pickup_at - timedelta(hours=72)


def test_reschedule_clears_a_stale_customer_and_affiliate_acknowledgement():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(), customer_confirmed_at=timezone.now())
    a = AssignmentFactory(
        reservation=res, status=Assignment.Status.CONFIRMED, affiliate_confirmed_at=timezone.now()
    )

    events.reschedule_trip(res)

    res.refresh_from_db()
    a.refresh_from_db()
    assert res.customer_confirmed_at is None
    assert a.affiliate_confirmed_at is None


def test_mark_lost_cancels_reservation_touchpoints(client):
    from django.urls import reverse

    from apps.accounts.factories import UserFactory

    lead = LeadFactory(status=Lead.Status.NEW)
    res = ReservationFactory(lead=lead, pickup_date=_future())
    tp = TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        scheduled_for=timezone.now() + timedelta(days=1),
    )
    client.force_login(UserFactory())
    client.post(reverse("lead_mark_lost", args=[lead.pk]), {"reason": "x"})
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.CANCELLED


def test_book_lead_cancel_pending_spares_reservation_kinds():
    lead = LeadFactory(status=Lead.Status.NEW)
    res = ReservationFactory(lead=lead, pickup_date=_future())
    TouchPoint.objects.create(
        lead=lead, kind=K.TP1_WELCOME, scheduled_for=timezone.now() + timedelta(hours=1)
    )
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        from apps.leads.services import book_lead

        book_lead(lead)
    welcome = TouchPoint.objects.get(lead=lead, kind=K.TP1_WELCOME)
    assert welcome.status == TouchPoint.Status.CANCELLED
    assert TouchPoint.objects.filter(
        reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER, status=TouchPoint.Status.SCHEDULED
    ).exists()


# --- affiliate confirmation (APC-20) -------------------------------------------------


def test_confirming_an_affiliate_schedules_the_t48h_confirmation():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    a = AssignmentFactory(reservation=res, status=Assignment.Status.OFFERED)

    dispatch_services.confirm(a)

    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_AFFILIATE)
    assert tp.scheduled_for == res.pickup_at - timedelta(hours=48)


def test_withdrawing_confirmed_coverage_cancels_the_affiliate_confirmation():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    a = AssignmentFactory(reservation=res, status=Assignment.Status.OFFERED)
    dispatch_services.confirm(a)
    dispatch_services.withdraw(a)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_AFFILIATE)
    assert tp.status == TouchPoint.Status.CANCELLED


def test_in_house_assignment_gets_no_affiliate_confirmation():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    AssignmentFactory(reservation=res, in_house=True)
    assert not TouchPoint.objects.filter(kind=K.TRIP_CONFIRM_AFFILIATE).exists()


def test_gnet_assignment_gets_no_affiliate_confirmation():
    """A GNet vendor's acceptance is its acknowledgement — no email/ack-link flow exists
    for one, and nothing would ever stamp affiliate_confirmed_at for it."""
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    a = AssignmentFactory(
        reservation=res, status=Assignment.Status.OFFERED, channel=Assignment.Channel.GNET
    )
    dispatch_services.confirm(a)
    assert not TouchPoint.objects.filter(kind=K.TRIP_CONFIRM_AFFILIATE).exists()


# --- triggered kinds (APC-21 / APC-22) ---------------------------------------------


def test_status_change_creates_a_message_only_when_enabled():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())

    set_trip_status(res, "on_the_way")
    assert not TouchPoint.objects.filter(kind=K.STATUS_ON_THE_WAY).exists()

    MessageTemplate.objects.filter(key="status_on_the_way").update(enabled=True)
    set_trip_status(res, "arrived")  # change again so the event fires
    set_trip_status(res, "on_the_way")
    tp = TouchPoint.objects.get(reservation=res, kind=K.STATUS_ON_THE_WAY)
    assert tp.scheduled_for <= timezone.now()


def test_sync_driver_message_needs_confirmed_plus_driver_info():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(), trip_status="dispatched")
    a = AssignmentFactory(
        reservation=res,
        status=Assignment.Status.CONFIRMED,
        driver_name="",
        driver_cell="",
    )
    events.sync_waiting(res)
    assert not TouchPoint.objects.filter(kind=K.DRIVER_RELEASED).exists()

    a.driver_name = "Sam Rivera"
    a.driver_cell = "+15715551212"
    a.save()
    events.sync_waiting(res)
    assert TouchPoint.objects.filter(reservation=res, kind=K.DRIVER_RELEASED).count() == 1
    events.sync_waiting(res)  # once only
    assert TouchPoint.objects.filter(reservation=res, kind=K.DRIVER_RELEASED).count() == 1


# --- _process skip logic + send ---------------------------------------------------


def _due(tp):
    tp.scheduled_for = timezone.now() - timedelta(minutes=1)
    tp.save(update_fields=["scheduled_for"])


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_customer_confirmation_sends_for_a_booked_lead():
    lead = _booked_lead()
    lead.contact.phone = "+15715551212"
    lead.contact.email = "rider@example.com"
    lead.contact.save()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    events.schedule_dates(lead)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    _due(tp)

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}) as send:
        assert sender.deliver(tp) is True
    body = send.call_args.kwargs["body"]
    assert "https://apc.example.com/trip/" in body


# --- APC-94: a wedding's confirmation goes to the billing contact ------------------------


def _wedding_confirm(lead):
    """A due 72h confirmation on a wedding trip of `lead`."""
    wedding = ServiceTypeFactory(name="Wedding Transportation")
    res = ReservationFactory(lead=lead, service_type=wedding, pickup_date=_future())
    events.schedule_dates(lead)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    _due(tp)
    return tp


def _contact(name, phone):
    from apps.contacts.factories import ContactFactory

    return ContactFactory(name=name, email="", phone=phone)


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_a_wedding_confirmation_goes_to_the_billing_contact():
    booker = _contact("Casey Booker", "+15715550001")
    payer = _contact("Pat Payer", "+15715550002")
    tp = _wedding_confirm(_booked_lead(contact=booker, billing_contact=payer))

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}) as send:
        assert sender.deliver(tp) is True

    assert send.call_args.kwargs["identifier"] == "+15715550002"
    body = send.call_args.kwargs["body"]
    assert "Pat" in body and "Casey" not in body  # greets who it is sent to
    assert "https://apc.example.com/trip/o/" in body  # the order-keyed link (APC-95)


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_a_mixed_day_sends_both_the_plain_and_the_wedding_confirmation():
    """Same booker, a plain order and a wedding the same day: neither notice may stand in
    for the other — they go to different people and carry different links."""
    booker = _contact("Casey Booker", "+15715550001")
    payer = _contact("Pat Payer", "+15715550002")
    wedding_tp = _wedding_confirm(_booked_lead(contact=booker, billing_contact=payer))
    day = wedding_tp.reservation.pickup_date
    plain_lead = _booked_lead(contact=booker)
    plain = ReservationFactory(lead=plain_lead, pickup_date=day)
    events.schedule_dates(plain_lead)
    plain_tp = TouchPoint.objects.get(reservation=plain, kind=K.TRIP_CONFIRM_CUSTOMER)
    _due(plain_tp)

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}) as send:
        assert sender.deliver(plain_tp) is True
        assert sender.deliver(wedding_tp) is True

    sent_to = [c.kwargs["identifier"] for c in send.call_args_list]
    assert sent_to == ["+15715550001", "+15715550002"]


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_the_second_wedding_notice_still_goes_while_the_fees_are_pending():
    booker = _contact("Casey Booker", "+15715550001")
    lead = _booked_lead(contact=booker)
    first = _wedding_confirm(lead)
    from apps.reservations.models import Reservation

    Reservation.objects.filter(pk=first.reservation_id).update(customer_confirmed_at=timezone.now())
    second = TouchPoint.objects.get(reservation=first.reservation, kind=K.TRIP_CONFIRM_CUSTOMER_2)
    _due(second)

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}):
        assert sender.deliver(second) is True


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_a_wedding_confirmation_falls_back_to_the_booking_contact():
    booker = _contact("Casey Booker", "+15715550001")
    tp = _wedding_confirm(_booked_lead(contact=booker))

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}) as send:
        assert sender.deliver(tp) is True

    assert send.call_args.kwargs["identifier"] == "+15715550001"


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_a_non_wedding_confirmation_still_goes_to_the_booking_contact():
    booker = _contact("Casey Booker", "+15715550001")
    payer = _contact("Pat Payer", "+15715550002")
    lead = _booked_lead(contact=booker, billing_contact=payer)
    res = ReservationFactory(lead=lead, pickup_date=_future())
    events.schedule_dates(lead)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    _due(tp)

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m"}) as send:
        assert sender.deliver(tp) is True

    assert send.call_args.kwargs["identifier"] == "+15715550001"


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_a_wedding_whose_billing_contact_has_no_channel_is_skipped_not_rerouted():
    booker = _contact("Casey Booker", "+15715550001")
    payer = _contact("Pat Payer", "")
    tp = _wedding_confirm(_booked_lead(contact=booker, billing_contact=payer))

    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False

    send.assert_not_called()
    tp.refresh_from_db()
    assert (tp.status, tp.error) == (TouchPoint.Status.SKIPPED, "recipient has no usable channel")


def test_reservation_kind_skips_when_lead_not_booked():
    lead = LeadFactory(status=Lead.Status.QUOTED)
    res = ReservationFactory(lead=lead, pickup_date=_future())
    tp = TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        scheduled_for=timezone.now() - timedelta(minutes=1),
    )
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


def test_reservation_kind_skips_a_cancelled_trip():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future(), trip_status="cancelled")
    tp = TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        scheduled_for=timezone.now() - timedelta(minutes=1),
    )
    assert sender.deliver(tp) is False
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_reservation_kind_skips_when_the_message_is_disabled():
    MessageTemplate.objects.filter(key="trip_confirm_customer").update(enabled=False)
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    tp = TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        scheduled_for=timezone.now() - timedelta(minutes=1),
    )
    assert sender.deliver(tp) is False
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


@override_settings(PUBLIC_BASE_URL="https://apc.example.com")
def test_affiliate_confirmation_goes_to_the_vendor_contact():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    a = AssignmentFactory(reservation=res, status=Assignment.Status.OFFERED)
    a.vendor.email = "dispatch@affiliate.test"
    a.vendor.phone = ""
    a.vendor.save()
    dispatch_services.confirm(a)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_AFFILIATE)
    _due(tp)

    with patch(POSTMARK, return_value="pm") as mail:
        assert sender.deliver(tp) is True
    assert mail.call_args.kwargs["to"] == "dispatch@affiliate.test"


def test_affiliate_confirmation_skips_when_coverage_was_dropped():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    a = AssignmentFactory(reservation=res, status=Assignment.Status.OFFERED)
    dispatch_services.confirm(a)
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_AFFILIATE)
    # simulate the row surviving but coverage gone (race between schedule + send)
    tp.status = TouchPoint.Status.SCHEDULED
    _due(tp)
    a.status = Assignment.Status.WITHDRAWN
    a.save(update_fields=["status"])
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


def test_lead_level_kind_still_skips_a_booked_lead():
    lead = _booked_lead()
    tp = TouchPoint.objects.create(
        lead=lead,
        kind=K.TP1_WELCOME,
        scheduled_for=timezone.now() - timedelta(minutes=1),
    )
    assert sender.deliver(tp) is False
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


# --- build_context -------------------------------------------------------------------


def test_build_context_fills_trip_vars_from_the_reservation():
    from apps.messaging.touchpoint_templates import build_context

    lead = _booked_lead()
    res = ReservationFactory(
        lead=lead,
        pickup_date=_future(),
        pickup_time=None,
        passengers=7,
        stops=["Dulles Airport", "The Ritz-Carlton"],
    )
    ctx = build_context(lead, res)
    assert ctx["trip_passengers"] == "7"
    assert "Dulles Airport" in ctx["trip_routing"]
    assert "The Ritz-Carlton" in ctx["trip_routing"]
    assert ctx["trip_pickup_date"]
    # No pickup_time on the trip: trip_pickup_time stays blank, and the combined var
    # (what the templates actually interpolate) drops the "at" clause rather than
    # rendering a dangling "... at ".
    assert ctx["trip_pickup_time"] == ""
    assert ctx["trip_pickup_when"] == ctx["trip_pickup_date"]
    # keys are always present even with no reservation
    assert build_context(lead)["trip_routing"] == ""


def test_build_context_time_carries_the_trip_timezone_abbreviation():
    """CLAUDE.md: a viewer must see the abbreviation whenever a trip's zone differs from
    the project's own (`pickup_tz_abbrev` is blank in-zone by design — nothing to add)."""
    from datetime import time

    from apps.messaging.touchpoint_templates import build_context

    lead = _booked_lead()
    res = ReservationFactory(
        lead=lead,
        pickup_date=_future(),
        pickup_time=time(14, 0),
        pickup_timezone="America/Los_Angeles",  # differs from settings.TIME_ZONE
    )
    ctx = build_context(lead, res)
    assert ctx["trip_pickup_time"].endswith(("PDT", "PST"))
    assert ctx["trip_pickup_when"] == f"{ctx['trip_pickup_date']} at {ctx['trip_pickup_time']}"


@override_settings(TOUCHPOINTS_ENABLED=False)
def test_run_touchpoints_disabled_in_dev_is_a_noop():
    lead = _booked_lead()
    res = ReservationFactory(lead=lead, pickup_date=_future())
    TouchPoint.objects.create(
        lead=lead,
        reservation=res,
        kind=K.TRIP_CONFIRM_CUSTOMER,
        scheduled_for=timezone.now() - timedelta(minutes=1),
    )
    assert sender.run_touchpoints() == 0


# --- grouped customer confirmation + second notice (APC-19) ---------------------------


def _customer_trip(contact, day, **kw):
    """A booked trip for this customer with its service-date messages scheduled."""
    res = ReservationFactory(lead=_booked_lead(contact=contact), pickup_date=day, **kw)
    events.schedule_dates(res.lead)
    return res


def _make_due(kind):
    TouchPoint.objects.filter(kind=kind).update(scheduled_for=timezone.now() - timedelta(minutes=1))


def test_schedules_both_the_72h_and_48h_customer_notices():
    res = ReservationFactory(lead=_booked_lead(), pickup_date=_future())

    events.schedule_dates(res.lead)

    kinds = set(TouchPoint.objects.filter(reservation=res).values_list("kind", flat=True))
    assert K.TRIP_CONFIRM_CUSTOMER in kinds
    assert K.TRIP_CONFIRM_CUSTOMER_2 in kinds


def test_the_second_notice_lands_24h_after_the_first():
    res = ReservationFactory(lead=_booked_lead(), pickup_date=_future())

    events.schedule_dates(res.lead)

    first = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    second = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER_2)
    assert second.scheduled_for - first.scheduled_for == timedelta(hours=24)
    # Wall-clock hours in the trip's zone: across a DST change 48 of those are 47 or 49 real.
    local = second.scheduled_for.astimezone(res.pickup_at.tzinfo)
    assert res.pickup_at.replace(tzinfo=None) - local.replace(tzinfo=None) == timedelta(hours=48)


@override_settings(TOUCHPOINTS_ENABLED=True, PUBLIC_BASE_URL="https://apc.test")
def test_one_send_covers_every_trip_the_customer_has_that_day():
    from apps.contacts.factories import ContactFactory

    contact = ContactFactory(email="rider@example.com", phone="+12025550111")
    day = _future()
    for _ in range(3):
        _customer_trip(contact, day)
    _make_due(K.TRIP_CONFIRM_CUSTOMER)

    with (
        patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m1"}) as m,
        patch(POSTMARK, return_value="pm") as mail,
    ):
        sender.run_touchpoints()

    rows = TouchPoint.objects.filter(kind=K.TRIP_CONFIRM_CUSTOMER)
    assert rows.filter(status=TouchPoint.Status.SENT).count() == 1
    assert rows.filter(status=TouchPoint.Status.SKIPPED).count() == 2
    # one email + one SMS for the single grouped send, not three of each
    assert (m.call_count, mail.call_count) == (1, 1)


@override_settings(TOUCHPOINTS_ENABLED=True, PUBLIC_BASE_URL="https://apc.test")
def test_trips_on_different_days_stay_separate_sends():
    from apps.contacts.factories import ContactFactory

    contact = ContactFactory(email="rider@example.com", phone="+12025550111")
    _customer_trip(contact, _future(30))
    _customer_trip(contact, _future(31))
    _make_due(K.TRIP_CONFIRM_CUSTOMER)

    with patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m1"}):
        sender.run_touchpoints()

    assert (
        TouchPoint.objects.filter(
            kind=K.TRIP_CONFIRM_CUSTOMER, status=TouchPoint.Status.SENT
        ).count()
        == 2
    )


@override_settings(TOUCHPOINTS_ENABLED=True, PUBLIC_BASE_URL="https://apc.test")
def test_the_second_notice_is_skipped_once_the_day_is_confirmed():
    from apps.contacts.factories import ContactFactory

    contact = ContactFactory(email="rider@example.com", phone="+12025550111")
    res = _customer_trip(contact, _future(), customer_confirmed_at=timezone.now())
    tp = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER_2)
    tp.scheduled_for = timezone.now() - timedelta(minutes=1)
    tp.save(update_fields=["scheduled_for"])

    with patch("apps.messaging.sender.podium.send_message") as m:
        sender.run_touchpoints()

    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED
    assert m.call_count == 0


@override_settings(TOUCHPOINTS_ENABLED=True, PUBLIC_BASE_URL="https://apc.test")
def test_the_grouped_body_lists_every_trip_in_the_day():
    from apps.contacts.factories import ContactFactory

    contact = ContactFactory(email="rider@example.com", phone="+12025550111")
    day = _future()
    _customer_trip(contact, day, stops=["Dulles International", "The Willard"])
    _customer_trip(contact, day, stops=["The Willard", "Reagan National"])
    _make_due(K.TRIP_CONFIRM_CUSTOMER)

    with (
        patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m1"}),
        patch(POSTMARK, return_value="pm") as mail,
    ):
        sender.run_touchpoints()

    email_body = mail.call_args.kwargs["context"]["body"]
    assert "Dulles International" in email_body
    assert "Reagan National" in email_body


def test_message_context_has_tz_for_eastern_trip():
    from datetime import date, time

    from apps.messaging.touchpoint_templates import build_context

    lead = _booked_lead()
    res = ReservationFactory(
        lead=lead,
        pickup_date=date(2026, 7, 14),
        pickup_time=time(14, 0),
        pickup_timezone="America/New_York",  # equals settings.TIME_ZONE
    )
    ctx = build_context(lead, res)
    assert ctx["trip_pickup_tz"] == "EDT"
    assert ctx["trip_pickup_time"].endswith(" EDT")


# --- a changed trip sheet re-sends and re-asks (MSG-05) --------------------------------


def _confirmed_booked_trip(**kw):
    """A booked trip both sides have confirmed, its customer confirmation already sent."""
    from datetime import time

    lead = _booked_lead()
    res = ReservationFactory(
        lead=lead,
        pickup_date=_future(10),
        pickup_time=time(9, 0),
        pickup_timezone="America/New_York",
        customer_confirmed_at=timezone.now(),
        **kw,
    )
    assignment = AssignmentFactory(
        reservation=res, status=Assignment.Status.CONFIRMED, affiliate_confirmed_at=timezone.now()
    )
    events.schedule_dates(lead)
    sent = TouchPoint.objects.get(reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER)
    TouchPoint.objects.filter(pk=sent.pk).update(status=TouchPoint.Status.SENT)
    return res, assignment, sent


def _edit(res, change):
    """Save the trip through the editor exactly as it stands, with ``change`` applied to
    its draft."""
    from apps.reservations.drafts import save_reservation_from_draft
    from apps.reservations.editor import reservation_draft
    from apps.reservations.models import Reservation

    res = Reservation.objects.get(pk=res.pk)
    draft = reservation_draft(res)
    change(draft)
    return save_reservation_from_draft(res.lead, draft, instance=res)


def _flight(draft):
    from apps.addresses.factories import AirportFactory

    draft["stops"][0]["airport"] = AirportFactory().pk


def _new_vehicle(draft):
    from apps.leads.factories import VehicleTypeFactory

    draft["vehicle"] = VehicleTypeFactory(name="Sprinter Van").pk


_SHEET_CHANGES = {
    "pickup time": lambda d: d.update(time="08:15"),
    "stop address": lambda d: d["stops"][-1].update(address="Union Station"),
    # The first stop is always the pickup (APC-143): the moved rows keep the ends' types.
    "stop order": lambda d: d.update(
        stops=[
            {**d["stops"][1], "type": "pickup"},
            {**d["stops"][0], "type": "stop"},
            d["stops"][2],
        ]
    ),
    "stop type": lambda d: d["stops"][1].update(type="dropoff"),
    "stop time": lambda d: d["stops"][1].update(time="10:30"),
    "vehicle": _new_vehicle,
    "passenger count": lambda d: d.update(pax=7),
    "flight": _flight,
}
_OFF_SHEET_CHANGES = {
    "price": lambda d: d.update(rate=999),
    "passenger names": lambda d: d.update(passengerList=[{"name": "Ann Rider", "mobile": ""}]),
    "stop note": lambda d: d["stops"][0].update(note="Door 4"),
    "extras": lambda d: d.update(extras=[{"kind": "tolls", "label": "Tolls", "amount": 12}]),
}


@pytest.mark.parametrize("change", list(_SHEET_CHANGES))
def test_a_change_to_the_trip_sheet_resends_and_clears_both_acknowledgements(change):
    res, assignment, sent = _confirmed_booked_trip(stops=["Dulles", "The Willard", "Reagan"])
    res = _edit(res, lambda d: None)  # the editor's own normalising save changes nothing
    sent.refresh_from_db()
    assert sent.status == TouchPoint.Status.SENT

    _edit(res, _SHEET_CHANGES[change])

    sent.refresh_from_db()
    res.refresh_from_db()
    assignment.refresh_from_db()
    assert sent.status == TouchPoint.Status.CANCELLED
    assert TouchPoint.objects.filter(
        reservation=res, kind=K.TRIP_CONFIRM_CUSTOMER, status=TouchPoint.Status.SCHEDULED
    ).exists()
    assert res.customer_confirmed_at is None
    assert assignment.affiliate_confirmed_at is None


@pytest.mark.parametrize("change", list(_OFF_SHEET_CHANGES))
def test_a_change_off_the_trip_sheet_leaves_messages_and_acknowledgements(change):
    res, assignment, sent = _confirmed_booked_trip(stops=["Dulles", "The Willard", "Reagan"])

    _edit(res, _OFF_SHEET_CHANGES[change])

    sent.refresh_from_db()
    res.refresh_from_db()
    assignment.refresh_from_db()
    assert sent.status == TouchPoint.Status.SENT
    assert res.customer_confirmed_at is not None
    assert assignment.affiliate_confirmed_at is not None


def test_a_vehicle_change_puts_a_dispatched_trip_back_to_assigned():
    from apps.reservations.models import Reservation, TripStatusEvent

    res, _, _ = _confirmed_booked_trip(trip_status=Reservation.TripStatus.DISPATCHED)

    _edit(res, _new_vehicle)

    res.refresh_from_db()
    assert res.trip_status == Reservation.TripStatus.ASSIGNED
    events_ = TripStatusEvent.objects.filter(reservation=res)
    assert list(events_.values_list("status", "source")) == [
        (Reservation.TripStatus.ASSIGNED, TripStatusEvent.Source.SYSTEM)
    ]


def test_a_changed_trip_reopens_its_affiliate_confirmed_task():
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    res, _, _ = _confirmed_booked_trip()
    tasks.ensure_tasks(res.lead)
    task = Task.objects.get(reservation=res, kind="affiliate_confirmed")
    assert task.status == Task.Status.DONE

    _edit(res, _new_vehicle)

    task.refresh_from_db()
    assert task.status in Task.UNRESOLVED
