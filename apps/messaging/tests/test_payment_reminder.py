"""The 72-hour pre-charge notice (spec 2026-08-30 §9).

Not general dunning: it exists because `charge-due-balances` takes the balance off-session on
`balance_due_date`, and the customer should be told before that happens. So it only fires for a
BOOKED lead with a card on file and the balance scheduled — the exact case every TP1–TP8 kind
skips. Unpaid deposits are the office's job (the deposit report + Send payment link).
"""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import events, sender
from apps.messaging.models import TouchPoint
from apps.payments import services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import PaymentPlan
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db

PICKUP = date(2026, 12, 1)  # balance due 2026-11-01, reminder 2026-10-29 00:00


def _plan(**kwargs):
    kwargs.setdefault("quote_total", "1000.00")
    kwargs.setdefault("deposit_pct", 50)
    kwargs.setdefault("stripe_payment_method_id", "pm_1")
    kwargs.setdefault("card_last4", "4242")
    kwargs.setdefault("balance_status", PaymentPlan.BalanceStatus.SCHEDULED)
    lead = kwargs.pop("lead", None) or LeadFactory(status=Lead.Status.BOOKED)
    # The one trip is worth the whole quote total: what is owed reads the live trip
    # totals, not the plan's snapshot (spec 2026-10-25 §3).
    ReservationFactory(
        lead=lead,
        pickup_date=PICKUP,
        rate=Decimal(str(kwargs["quote_total"])),
        hours=1,
        min_hours=0,
    )
    return PaymentPlanFactory(lead=lead, **kwargs)


def _reminder(lead):
    return TouchPoint.objects.filter(lead=lead, kind=TouchPoint.Kind.PAYMENT_REMINDER)


# --- scheduling -----------------------------------------------------------
def test_scheduled_when_the_balance_flips_to_scheduled():
    plan = _plan()
    events.schedule_dates(plan.lead)
    assert _reminder(plan.lead).count() == 1


def test_scheduling_is_idempotent():
    plan = _plan()
    events.schedule_dates(plan.lead)
    events.schedule_dates(plan.lead)
    assert _reminder(plan.lead).count() == 1


def test_anchor_is_72_hours_before_the_balance_due_date():
    # Booked well before the window opens, so the date is pickup less 30 days.
    with patch("django.utils.timezone.now", return_value=datetime(2026, 10, 1, 12, tzinfo=UTC)):
        plan = _plan()
        events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    expected = timezone.make_aware(
        datetime.combine(PICKUP - timedelta(days=30), time.min),
        timezone.get_default_timezone(),
    ) - timedelta(hours=72)
    assert tp.scheduled_for == expected


def test_not_scheduled_for_a_card_less_booking():
    plan = _plan(stripe_payment_method_id="", card_last4="")
    events.schedule_dates(plan.lead)
    assert not _reminder(plan.lead).exists()


def test_not_scheduled_without_a_dated_trip():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    PaymentPlanFactory(
        lead=lead,
        quote_total="1000.00",
        stripe_payment_method_id="pm_1",
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
    )
    ReservationFactory(lead=lead, pickup_date=None)
    events.schedule_dates(lead)
    assert not _reminder(lead).exists()


def test_sync_plan_from_collected_schedules_it_when_the_balance_becomes_scheduled():
    plan = _plan(balance_status=PaymentPlan.BalanceStatus.NA)
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    ledger.post_capture(
        lead=plan.lead,
        amount=plan.deposit_amount,
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="seed-dep",
    )
    services.sync_plan_from_collected(plan)
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.SCHEDULED
    assert _reminder(plan.lead).count() == 1


# --- sending -------------------------------------------------------------
def _due(tp):
    tp.scheduled_for = timezone.now() - timedelta(minutes=1)
    tp.save(update_fields=["scheduled_for"])


def test_sends_for_a_booked_lead_with_a_card_and_the_balance_scheduled(settings):
    settings.PUBLIC_BASE_URL = "https://pay.example.com"
    plan = _plan()
    plan.lead.contact.phone = "+15715551212"
    plan.lead.contact.save()
    events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    _due(tp)
    send_path = "apps.messaging.sender.podium.send_message"
    with patch(send_path, return_value={"uid": "m1"}) as send:
        assert sender.deliver(tp) is True
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SENT
    body = send.call_args.kwargs["body"]
    assert "https://pay.example.com/quote/" in body
    assert "4242" in body


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda p: setattr_and_save(p.lead, "status", Lead.Status.LOST), "LOST"),
        (lambda p: setattr_and_save(p, "stripe_payment_method_id", ""), "no card"),
        (
            lambda p: setattr_and_save(p, "balance_status", PaymentPlan.BalanceStatus.PAID),
            "balance not scheduled",
        ),
    ],
)
def test_skips(settings, mutate, reason):
    settings.PUBLIC_BASE_URL = "https://pay.example.com"
    plan = _plan()
    events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    _due(tp)
    mutate(plan)
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SKIPPED


def test_skips_when_nothing_is_owed(settings):
    settings.PUBLIC_BASE_URL = "https://pay.example.com"
    plan = _plan()
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    ledger.post_capture(
        lead=plan.lead,
        amount=plan.quote_total,
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="seed-full",
    )
    events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    _due(tp)
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()


def test_left_scheduled_when_public_base_url_is_unset(settings):
    settings.PUBLIC_BASE_URL = ""
    plan = _plan()
    events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    _due(tp)
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()
    tp.refresh_from_db()
    assert tp.status == TouchPoint.Status.SCHEDULED
    assert tp.error == "waiting for PUBLIC_BASE_URL"


# --- cancel_pending leaves it alone ------------------------------------------
def test_cancel_pending_default_does_not_cancel_the_reminder():
    plan = _plan()
    events.schedule_dates(plan.lead)
    events.cancel(plan.lead)
    tp = _reminder(plan.lead).get()
    assert tp.status == TouchPoint.Status.SCHEDULED


def setattr_and_save(obj, field, value):
    setattr(obj, field, value)
    obj.save(update_fields=[field, "updated_at"])


# --- an order billed to an account (APC-105) -------------------------------------------
def _on_account(lead):
    from apps.billing.factories import AccountGroupFactory

    lead.billing_group = AccountGroupFactory(account__contact=lead.contact)
    lead.save(update_fields=["billing_group"])


def test_not_scheduled_for_an_order_billed_to_an_account():
    plan = _plan()
    _on_account(plan.lead)
    events.schedule_dates(plan.lead)
    assert not _reminder(plan.lead).exists()


def test_a_queued_reminder_skips_once_the_order_is_billed_to_an_account(settings):
    settings.PUBLIC_BASE_URL = "https://pay.example.com"
    plan = _plan()
    events.schedule_dates(plan.lead)
    tp = _reminder(plan.lead).get()
    _due(tp)
    _on_account(plan.lead)
    with patch("apps.messaging.sender.podium.send_message") as send:
        assert sender.deliver(tp) is False
    send.assert_not_called()
    tp.refresh_from_db()
    assert (tp.status, tp.error) == (TouchPoint.Status.SKIPPED, "billed to an account")


# --- it follows the balance due date (the earliest pickup) ---------------------------------
def _reminder_at(pickup: date) -> datetime:
    due = datetime.combine(pickup - timedelta(days=30), time.min)
    return timezone.make_aware(due, timezone.get_default_timezone()) - timedelta(hours=72)


def _booked_ahead(days: int = 90):
    """A booked order with one trip `days` out and its reminder queued."""
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead, pickup_date=timezone.localdate() + timedelta(days=days), pickup_time=time(9)
    )
    PaymentPlanFactory(
        lead=lead,
        quote_total="1000.00",
        stripe_payment_method_id="pm_1",
        card_last4="4242",
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
    )
    events.schedule_dates(lead)
    return lead, trip


@pytest.mark.parametrize("move", [-20, 20])
def test_a_moved_trip_re_times_the_queued_reminder(move):
    lead, trip = _booked_ahead()
    trip.pickup_date += timedelta(days=move)
    trip.save()

    events.reschedule_trip(trip)

    assert _reminder(lead).get().scheduled_for == _reminder_at(trip.pickup_date)


def test_an_earlier_trip_added_re_times_the_queued_reminder():
    lead, _ = _booked_ahead()
    earlier = ReservationFactory(
        lead=lead, pickup_date=timezone.localdate() + timedelta(days=50), pickup_time=time(9)
    )

    events.schedule_dates(lead)

    assert _reminder(lead).get().scheduled_for == _reminder_at(earlier.pickup_date)


def test_a_cancelled_trip_re_times_the_queued_reminder():
    """Cancelling a trip can move the balance due date; the notice follows whatever the
    due date is once the trip is cancelled."""
    lead, trip = _booked_ahead()
    later = timezone.localdate() + timedelta(days=120)
    ReservationFactory(lead=lead, pickup_date=later, pickup_time=time(9))
    trip.delete()  # as if the due date now ran from the later trip alone

    events.emit("trip_cancelled", lead, lead.reservations.get())

    assert _reminder(lead).get().scheduled_for == _reminder_at(later)


def test_a_sent_reminder_is_left_alone():
    lead, trip = _booked_ahead()
    _reminder(lead).update(status=TouchPoint.Status.SENT)
    sent_for = _reminder(lead).get().scheduled_for
    trip.pickup_date -= timedelta(days=20)
    trip.save()

    events.reschedule_trip(trip)

    assert _reminder(lead).count() == 1
    assert _reminder(lead).get().scheduled_for == sent_for


# --- a message never states a past balance date -------------------------------------------
def test_a_trip_added_inside_the_window_states_today_not_the_deposit_day(settings):
    """The stored date floors at the deposit's capture day; once that day has passed, a
    message must say the next balance run (today), never a day already gone."""
    from zoneinfo import ZoneInfo

    from apps.messaging.touchpoint_templates import build_context
    from apps.payments.factories import ChargeFactory
    from apps.payments.models import Charge

    settings.PUBLIC_BASE_URL = "https://pay.example.com"
    lead, trip = _booked_ahead(90)
    lead.contact.email = "dana@example.com"
    lead.contact.save()
    plan = lead.payment
    deposit_at = timezone.now() - timedelta(days=10)
    ChargeFactory(
        plan=plan, status=Charge.Status.SUCCEEDED, amount=Decimal("500.00"), captured_at=deposit_at
    )
    events.schedule_dates(lead)
    ReservationFactory(
        lead=lead, pickup_date=timezone.localdate() + timedelta(days=9), pickup_time=time(9)
    )
    events.schedule_dates(lead)

    zone = ZoneInfo(trip.pickup_timezone or settings.TIME_ZONE)
    today = timezone.now().astimezone(zone).date()
    deposit_day = deposit_at.astimezone(zone).date()
    lead = Lead.objects.get(pk=lead.pk)
    assert build_context(lead)["balance_due_date"] == f"{today:%b %-d, %Y}"

    tp = _reminder(lead).get()
    _due(tp)
    with (
        patch("apps.messaging.sender.podium.send_message", return_value={"uid": "m1"}),
        patch("apps.notifications.email.deliver_html_email", return_value="pm") as mail,
    ):
        sender.deliver(tp)
    body = mail.call_args.kwargs["context"]["body"]
    assert f"{today:%b %-d, %Y}" in body
    assert f"{deposit_day:%b %-d, %Y}" not in body
