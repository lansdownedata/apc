"""Cancel & refund by trip (APC-127, spec 2026-11-06-per-trip-cancel-refund-design.md)."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.dispatch import services as dispatch_services
from apps.dispatch.models import Assignment
from apps.leads.models import Lead
from apps.messaging import events
from apps.messaging.factories import MessageRowFactory
from apps.messaging.models import TouchPoint
from apps.payments import ledger, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

REFUND = "apps.payments.services.stripe.Refund.create"


def _plan(collected="1335.00"):
    plan = PaymentPlanFactory(quote_total=Decimal("2670.00"))
    plan.lead.reservations.all().delete()  # the factory's own trip; each test adds its own
    plan.lead.status = Lead.Status.BOOKED
    plan.lead.save(update_fields=["status", "updated_at"])
    plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=Decimal(collected),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=f"pi_bal_{plan.pk}",
        idempotency_key=f"seed-bal-{plan.pk}",
    )
    ledger.post_capture(
        lead=plan.lead,
        amount=Decimal(collected),
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key=f"cap-bal-{plan.pk}",
    )
    return plan


def _trip(lead, rate="1335.00", days=10):
    when = timezone.now() + timedelta(days=days)
    return TransferReservationFactory(
        lead=lead, rate=Decimal(rate), pickup_date=when.date(), pickup_time=when.time()
    )


def _admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def _agent():
    return UserFactory(role=User.Role.AGENT, can_manage_payments=True)


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}"))


# --- shares ------------------------------------------------------------------------------


def test_each_trips_share_is_its_own_money_plus_its_slice_of_the_order_level_money():
    plan = _plan("1000.00")
    a, b = _trip(plan.lead, "300.00"), _trip(plan.lead, "100.00")
    plan.charges.create(
        kind=Charge.Kind.TRIP,
        reservation=a,
        amount=Decimal("50.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_trip_a",
        idempotency_key="seed-trip-a",
    )
    shares = services.cancel_shares(plan.lead).trips
    assert shares == {a.pk: Decimal("800.00"), b.pk: Decimal("250.00")}


def test_the_shares_add_up_to_everything_refundable_with_the_rounding_on_the_last_trip():
    plan = _plan("100.00")
    trips = [_trip(plan.lead, "10.00", days=d) for d in (3, 5, 7)]
    shares = services.cancel_shares(plan.lead).trips
    assert [shares[t.pk] for t in trips] == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]
    assert sum(shares.values()) == services.refundable_total(plan)


def test_a_cancelled_trip_has_no_share_and_no_longer_counts_toward_the_order():
    plan = _plan("1000.00")
    a, b = _trip(plan.lead, "300.00"), _trip(plan.lead, "100.00")
    Reservation.objects.filter(pk=a.pk).update(
        trip_status=Reservation.TripStatus.CANCELLED,
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    assert services.cancel_shares(plan.lead).trips == {b.pk: Decimal("1000.00")}
    assert plan.lead.quote_total == b.line_total


@pytest.mark.parametrize(
    "earned", [Reservation.TripStatus.NO_SHOW, Reservation.TripStatus.LATE_CANCEL]
)
def test_cancelling_the_last_live_trip_beside_an_earned_one_keeps_the_earned_money(earned):
    # A no-show and a late cancel are chargeable: their money is no refund, and the order
    # they sit on is not wholly cancelled when the other trip goes.
    plan = _plan("2670.00")
    kept, b = _trip(plan.lead, days=-2), _trip(plan.lead)
    Reservation.objects.filter(pk=kept.pk).update(trip_status=earned)

    assert services.cancel_shares(plan.lead).trips == {b.pk: Decimal("1335.00")}
    with _refunds():
        result = services.cancel_trips(plan.lead, [b], user=_admin(), reason="Customer cancelled")

    plan.lead.refresh_from_db(), kept.refresh_from_db()
    assert result.order_cancelled is False and result.refunded == Decimal("1335.00")
    assert plan.lead.status == Lead.Status.BOOKED
    assert kept.trip_status == earned
    assert ledger.order_balances(plan.lead)["collected"] == Decimal("1335.00")


def test_a_processed_trip_keeps_the_share_it_was_settled_against():
    from apps.reservations.models import TripReview

    # Trip A ran and was processed with nothing prepaid: its $1,335 went on a trip charge.
    # The order's $1,335 balance is B's alone, all of it back when B is cancelled.
    plan = _plan("1335.00")
    a, b = _trip(plan.lead, days=-2), _trip(plan.lead)
    Reservation.objects.filter(pk=a.pk).update(trip_status=Reservation.TripStatus.DONE)
    TripReview.objects.create(
        reservation=a, processed_at=timezone.now(), prepaid_share=Decimal("0.00")
    )
    plan.charges.create(
        kind=Charge.Kind.TRIP,
        reservation=a,
        amount=Decimal("1335.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_trip_a",
        idempotency_key="seed-trip-a",
    )

    assert services.cancel_shares(plan.lead).trips == {
        a.pk: Decimal("1335.00"),
        b.pk: Decimal("1335.00"),
    }


# --- cancelling ----------------------------------------------------------------------------


def test_cancelling_one_trip_refunds_its_share_and_keeps_the_order_booked():
    plan = _plan()
    a, b = _trip(plan.lead), _trip(plan.lead)
    offer = dispatch_services.send_offer(a, VendorFactory(), payout=Decimal("900.00"))
    row = MessageRowFactory(trigger="pickup", recipients=["booking_contact"], send_email=False)
    queued = {
        t.pk: TouchPoint.objects.create(
            lead=plan.lead, reservation=t, message=row, kind=row.key, scheduled_for=timezone.now()
        )
        for t in (a, b)
    }

    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_agent(), reason="Customer cancelled")

    a.refresh_from_db(), b.refresh_from_db(), plan.lead.refresh_from_db(), offer.refresh_from_db()
    assert result.refunded == Decimal("667.50") and result.cancelled == [a]
    assert result.order_cancelled is False
    assert (a.trip_status, a.revenue_status) == ("cancelled", "reversed")
    assert (b.trip_status, b.revenue_status) == (b.trip_status, "deferred")
    assert plan.lead.status == Lead.Status.BOOKED
    assert offer.status == Assignment.Status.WITHDRAWN and offer.note == "Trip cancelled"
    assert TouchPoint.objects.get(pk=queued[a.pk].pk).status == TouchPoint.Status.CANCELLED
    assert TouchPoint.objects.get(pk=queued[b.pk].pk).status == TouchPoint.Status.SCHEDULED
    assert ledger.order_balances(plan.lead)["collected"] == Decimal("667.50")
    assert services.remaining_balance(plan.lead) == b.line_total - Decimal("667.50")


def test_cancelling_every_live_trip_loses_the_order_and_tells_the_customer():
    plan = _plan()
    a, b = _trip(plan.lead), _trip(plan.lead)
    notice = MessageRowFactory(
        trigger="order_cancelled", recipients=["booking_contact"], send_email=False
    )
    pickup = MessageRowFactory(trigger="pickup", recipients=["booking_contact"], send_email=False)
    per_trip = MessageRowFactory(
        trigger="trip_cancelled", recipients=["booking_contact"], send_email=False
    )
    stale = TouchPoint.objects.create(
        lead=plan.lead, reservation=b, message=pickup, kind=pickup.key, scheduled_for=timezone.now()
    )

    with _refunds(), patch.object(events, "_send_on_commit"):
        result = services.cancel_trips(
            plan.lead, [a, b], user=_agent(), reason="Customer cancelled"
        )

    plan.lead.refresh_from_db()
    assert result.order_cancelled is True and result.refunded == Decimal("1335.00")
    assert plan.lead.status == Lead.Status.LOST and plan.lead.lost_reason == "Cancelled"
    assert TouchPoint.objects.get(pk=stale.pk).status == TouchPoint.Status.CANCELLED
    queued = TouchPoint.objects.filter(status=TouchPoint.Status.SCHEDULED)
    assert queued.filter(message=notice).count() == 1
    assert sorted(queued.filter(message=per_trip).values_list("reservation_id", flat=True)) == [
        a.pk,
        b.pk,
    ]


def test_cancelling_the_whole_order_leaves_no_balance_scheduled():
    # The card stays on the plan; a balance left SCHEDULED would be charged by the cron the
    # moment the order is reopened and given a trip.
    from apps.payments.models import PaymentPlan

    plan = _plan()
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    plan.balance_status = PaymentPlan.BalanceStatus.SCHEDULED
    plan.stripe_payment_method_id = "pm_1"
    plan.save()
    a, b = _trip(plan.lead), _trip(plan.lead)

    with _refunds():
        services.cancel_trips(plan.lead, [a, b], user=_agent(), reason="Customer cancelled")

    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.NA
    # Every dollar went back: no deposit stands paid on the order any more.
    assert plan.deposit_status == PaymentPlan.DepositStatus.REQUESTED


def test_a_trip_whose_pickup_has_passed_needs_an_admin():
    plan = _plan()
    gone, ahead = _trip(plan.lead, days=-1), _trip(plan.lead)

    with pytest.raises(services.PaymentError, match="Admin"), _refunds():
        services.cancel_trips(plan.lead, [gone], user=_agent(), reason="Customer cancelled")
    gone.refresh_from_db()
    assert gone.trip_status != Reservation.TripStatus.CANCELLED

    with _refunds():
        services.cancel_trips(plan.lead, [gone], user=_admin(), reason="Customer cancelled")
    gone.refresh_from_db()
    assert gone.trip_status == Reservation.TripStatus.CANCELLED
    assert services.cancel_options(plan.lead, _agent())[0]["past"] is False
    assert [o["pk"] for o in services.cancel_options(plan.lead, _agent())] == [ahead.pk]


def test_nothing_chosen_or_a_trip_off_the_order_is_refused():
    plan = _plan()
    _trip(plan.lead)
    with pytest.raises(services.PaymentError):
        services.cancel_trips(plan.lead, [], user=_admin(), reason="Customer cancelled")
    with pytest.raises(services.PaymentError):
        services.cancel_trips(
            plan.lead, [_trip(_plan().lead)], user=_admin(), reason="Customer cancelled"
        )


def test_a_refund_stripe_refuses_leaves_the_trip_uncancelled():
    import stripe

    plan = _plan()
    a = _trip(plan.lead)
    with (
        patch(REFUND, side_effect=stripe.error.StripeError("no")),
        pytest.raises(stripe.error.StripeError),
    ):
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="Customer cancelled")
    a.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED


# --- the endpoint and the page -------------------------------------------------------------


def test_the_endpoint_cancels_the_chosen_trips_and_answers_json(client):
    plan = _plan()
    a, b = _trip(plan.lead), _trip(plan.lead)
    client.force_login(_admin())
    with _refunds():
        resp = client.post(
            reverse("order_cancel_refund", args=[plan.lead_id]),
            {"trips": [a.pk], "reason": "Customer cancelled"},
            HTTP_ACCEPT="application/json",
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "refunded": "667.50",
        "cancelled": [a.pk],
        "order_cancelled": False,
    }
    b.refresh_from_db()
    assert b.trip_status != Reservation.TripStatus.CANCELLED


def test_the_endpoint_refuses_an_agents_past_trip_with_the_reason(client):
    plan = _plan()
    gone = _trip(plan.lead, days=-1)
    client.force_login(_agent())
    resp = client.post(
        reverse("order_cancel_refund", args=[plan.lead_id]),
        {"trips": [gone.pk], "reason": "Customer cancelled"},
        HTTP_ACCEPT="application/json",
    )
    assert resp.status_code == 400 and "Admin" in resp.json()["error"]


def test_a_plain_post_still_cancels_the_whole_order(client):
    plan = _plan()
    _trip(plan.lead), _trip(plan.lead)
    client.force_login(_admin())
    with _refunds():
        resp = client.post(
            reverse("order_cancel_refund", args=[plan.lead_id]), {"reason": "Customer cancelled"}
        )
    assert resp.status_code == 302
    plan.lead.refresh_from_db()
    assert plan.lead.status == Lead.Status.LOST


def test_the_order_page_offers_the_trips_to_cancel(client):
    plan = _plan()
    a = _trip(plan.lead)
    client.force_login(_admin())
    html = client.get(reverse("lead_detail", args=[plan.lead_id])).content.decode()
    assert "cancelRefund(" in html
    assert a.reference in html and "1335.00" in html


def test_the_dialog_path_leaves_a_flash_for_the_reload(client):
    """PAY-16: the dialog posts for JSON and then reloads the page; the reload must say
    what happened, as a plain form post does."""
    from django.contrib.messages import get_messages

    plan = _plan()
    a, _b = _trip(plan.lead), _trip(plan.lead)
    client.force_login(_admin())
    with _refunds():
        resp = client.post(
            reverse("order_cancel_refund", args=[plan.lead_id]),
            {"trips": [a.pk], "reason": "Customer cancelled"},
            HTTP_ACCEPT="application/json",
        )
    assert [str(m) for m in get_messages(resp.wsgi_request)] == [
        "1 trip cancelled and $667.50 refunded."
    ]


# --- the reason (trip-status cleanup: every cancellation records a reason) -----------------


def test_cancel_trips_writes_a_status_event_with_reason_and_covid():
    from apps.reservations.models import TripStatusEvent

    plan = _plan()
    a, b = _trip(plan.lead), _trip(plan.lead)
    who = _agent()

    with _refunds():
        services.cancel_trips(plan.lead, [a], user=who, reason=" Event called off ", covid=True)

    a.refresh_from_db(), b.refresh_from_db()
    assert (a.trip_status, a.revenue_status) == ("cancelled", "reversed")
    assert (a.cancel_reason, a.cancel_covid, a.cancelled_by) == ("Event called off", True, who)
    assert a.cancelled_at is not None
    event = TripStatusEvent.objects.get(reservation=a)
    assert (event.status, event.changed_by) == (Reservation.TripStatus.CANCELLED, who)
    assert b.cancelled_at is None and not TripStatusEvent.objects.filter(reservation=b).exists()


def test_cancel_trips_emits_trip_cancelled_once_per_trip():
    plan = _plan()
    a, b = _trip(plan.lead), _trip(plan.lead)

    with _refunds(), patch.object(events, "emit") as emit:
        services.cancel_trips(plan.lead, [a, b], user=_agent(), reason="Wedding moved")

    fired = [(c.args[0], c.args[2].pk if len(c.args) > 2 else None) for c in emit.call_args_list]
    assert sorted(pk for trigger, pk in fired if trigger == "trip_cancelled") == [a.pk, b.pk]
    assert [t for t, _ in fired].count("order_cancelled") == 1


def test_cancel_trips_queues_one_message_per_trip():
    plan = _plan()
    a = _trip(plan.lead)
    _trip(plan.lead)
    per_trip = MessageRowFactory(
        trigger="trip_cancelled", recipients=["booking_contact"], send_email=False
    )

    with _refunds(), patch.object(events, "_send_on_commit"):
        services.cancel_trips(plan.lead, [a], user=_agent(), reason="Wedding moved")

    assert TouchPoint.objects.filter(message=per_trip, reservation=a).count() == 1


@pytest.mark.parametrize("reason", ["", "  "])
def test_cancel_trips_refuses_a_blank_reason_before_any_refund(reason):
    plan = _plan()
    a = _trip(plan.lead)

    with _refunds() as refund, pytest.raises(services.PaymentError, match="Give a reason."):
        services.cancel_trips(plan.lead, [a], user=_admin(), reason=reason)

    refund.assert_not_called()
    a.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED


def test_order_cancel_refund_view_requires_reason(client):
    plan = _plan()
    a = _trip(plan.lead)
    client.force_login(_admin())

    with _refunds() as refund:
        resp = client.post(
            reverse("order_cancel_refund", args=[plan.lead_id]),
            {"trips": [a.pk], "reason": "   "},
            HTTP_ACCEPT="application/json",
        )

    assert resp.status_code == 400
    assert resp.json() == {"ok": False, "error": "Give a reason."}
    refund.assert_not_called()
    a.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED


def test_order_cancel_refund_view_records_the_reason_and_covid(client):
    plan = _plan()
    a, _b = _trip(plan.lead), _trip(plan.lead)
    who = _admin()
    client.force_login(who)

    with _refunds():
        resp = client.post(
            reverse("order_cancel_refund", args=[plan.lead_id]),
            {"trips": [a.pk], "reason": "Venue closed", "covid": "1"},
            HTTP_ACCEPT="application/json",
        )

    assert resp.status_code == 200
    a.refresh_from_db()
    assert (a.cancel_reason, a.cancel_covid, a.cancelled_by) == ("Venue closed", True, who)


def test_an_agent_can_cancel_a_trip_with_no_pickup_time_on_its_own_day():
    """A blank time is not a midnight pickup: the trip may run any time that day, so its
    pickup hasn't passed until the day is over (bug hunt 2026-12-11)."""
    plan = _plan()
    today = _trip(plan.lead, days=0)
    today.pickup_date, today.pickup_time = timezone.localdate(), None
    today.save(update_fields=["pickup_date", "pickup_time"])
    _trip(plan.lead)

    (row,) = [r for r in services.cancel_options(plan.lead, _agent()) if r["pk"] == today.pk]
    assert (row["past"], row["allowed"]) == (False, True)
    with _refunds():
        result = services.cancel_trips(
            plan.lead, [today], reason="Customer cancelled", user=_agent()
        )
    assert result.cancelled == [today]
