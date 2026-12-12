"""Cancelling an order-level greeter, and cancelling the order it sits on (spec 2026-12-11,
"Money: order-level" → "Cancellation")."""

import json
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import stripe
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.leads.models import Lead
from apps.payments import ledger, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry
from apps.reservations.factories import GreeterFactory, TransferReservationFactory
from apps.reservations.greeter_views import order_greeter_context
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db

REFUND = "apps.payments.services.stripe.Refund.create"
CENTS = Decimal("0.01")
NY = "America/New_York"


def _plan(collected="1000.00", status=Lead.Status.BOOKED):
    plan = PaymentPlanFactory(quote_total=Decimal("2000.00"))
    plan.lead.reservations.all().delete()
    plan.lead.status = status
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


def _at(days: float):
    return (timezone.now() + timedelta(days=days)).astimezone(ZoneInfo(NY))


def _trip(lead, rate="300.00", days=3):
    when = _at(days)
    return TransferReservationFactory(
        lead=lead,
        rate=Decimal(rate),
        pickup_date=when.date(),
        pickup_time=when.time().replace(microsecond=0),
        pickup_timezone=NY,
    )


def _greeter(lead, amount="100.00", days=4, **over):
    when = _at(days)
    return GreeterFactory(
        order_level=True,
        lead=lead,
        amount=Decimal(amount),
        service_date=when.date(),
        start_time=when.time().replace(microsecond=0),
        timezone=NY,
        **over,
    )


def _admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def _agent(payments=True):
    return UserFactory(role=User.Role.AGENT, can_manage_payments=payments)


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}"))


def _expected_split(pool, claimants):
    """The proportional split by price, rounded down, the remainder on the last."""
    weights = [c.line_total if isinstance(c, Reservation) else c.total for c in claimants]
    total = sum(weights, Decimal("0.00"))
    out = [(pool * w / total).quantize(CENTS, rounding=ROUND_DOWN) for w in weights[:-1]]
    return [*out, pool - sum(out, Decimal("0.00"))]


# --- shares ------------------------------------------------------------------------------


def test_trip_and_greeter_shares_add_up_to_everything_refundable():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    b = _trip(plan.lead, "100.00", days=5)

    shares = services.cancel_shares(plan.lead)

    assert isinstance(shares, services.CancelShares)
    # Pickup order a, g, b: the remainder lands on b, the last by date.
    assert [shares.trips[a.pk], shares.greeters[g.pk], shares.trips[b.pk]] == _expected_split(
        Decimal("1000.00"), [a, g, b]
    )
    total = sum([*shares.trips.values(), *shares.greeters.values()], Decimal("0.00"))
    assert total == services.refundable_total(plan)


def test_an_order_with_no_live_trip_still_offers_its_greeters_share():
    plan = _plan("200.00")
    trip = _trip(plan.lead)
    g = _greeter(plan.lead)
    Reservation.objects.filter(pk=trip.pk).update(
        trip_status=Reservation.TripStatus.CANCELLED,
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )

    shares = services.cancel_shares(plan.lead)

    assert shares.trips == {}
    assert shares.greeters == {g.pk: Decimal("200.00")}


def test_a_kept_greeter_keeps_its_prepaid_share_out_of_the_others_refund():
    plan = _plan("400.00")
    trip = _trip(plan.lead, "300.00", days=3)
    kept = _greeter(
        plan.lead,
        "100.00",
        days=-1,
        booked_total=Decimal("100.00"),
        cancelled_at=timezone.now(),
    )
    shares = services.cancel_shares(plan.lead)
    assert shares.greeters == {}
    assert shares.trips == {trip.pk: Decimal("300.00")}
    assert kept.pk not in shares.greeters


# --- cancelling one greeter --------------------------------------------------------------


def test_a_late_cancelled_greeter_keeps_its_money_and_stays_in_the_total():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, "100.00", days=-0.1)  # its service time has passed
    total_before = plan.lead.quote_total
    user = _agent()

    with patch(REFUND) as refund:
        back = services.cancel_order_greeter(
            plan.lead, g, user=user, refund=False, reason="Called off an hour before"
        )

    g.refresh_from_db()
    refund.assert_not_called()
    assert back == Decimal("0.00")
    assert g.cancelled_at is not None and g.cancelled_by == user
    assert g.cancel_reason == "Called off an hour before"
    assert g.cancel_refund == Decimal("0.00")
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert Lead.objects.get(pk=plan.lead.pk).quote_total == total_before


def test_a_refunded_greeter_takes_its_share_back_and_leaves_the_total():
    plan = _plan("400.00")
    trip = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    share = services.cancel_shares(plan.lead).greeters[g.pk]
    assert share > 0

    with _refunds() as refund:
        back = services.cancel_order_greeter(
            plan.lead, g, user=_agent(), refund=True, reason="No longer needed"
        )

    g.refresh_from_db()
    assert back == share
    assert refund.call_args.kwargs["amount"] == int(share * 100)
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert g.cancel_refund == share
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert lead.quote_total == trip.line_total
    # Its own line in the journal, at order level, naming the greeter.
    row = plan.charges.get(kind=Charge.Kind.REFUND)
    assert row.reservation_id is None and row.amount == share
    entry = JournalEntry.objects.get(charge=row)
    assert entry.memo == "Refund: Greeter Ana Diaz"
    # The trip keeps its share of the order's money: the refund came out of the pool.
    from apps.payments import trip_money

    assert trip_money.allocation(lead)[trip.pk] == Decimal("400.00") - share


def test_a_greeter_refund_never_takes_back_a_trips_own_charge():
    plan = _plan("100.00")
    trip = _trip(plan.lead, "300.00", days=3)
    plan.charges.create(
        kind=Charge.Kind.TRIP,
        reservation=trip,
        amount=Decimal("500.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_trip",
        idempotency_key="seed-trip",
    )
    g = _greeter(plan.lead, "100.00", days=4)

    with _refunds() as refund:
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")

    intents = {c.kwargs["payment_intent"] for c in refund.call_args_list}
    assert intents == {f"pi_bal_{plan.pk}"}


def test_an_unnamed_greeter_reads_as_greeter_in_the_journal():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, first_name="", last_name="")
    with _refunds():
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")
    row = plan.charges.get(kind=Charge.Kind.REFUND)
    assert JournalEntry.objects.get(charge=row).memo == "Refund: Greeter"


def test_cancelling_an_already_cancelled_greeter_refuses_and_refunds_nothing():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    with _refunds():
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")

    stale = Greeter.objects.get(pk=g.pk)
    stale.cancelled_at = None  # a second press working from the page's old copy
    with _refunds() as refund, pytest.raises(services.PaymentError) as exc:
        services.cancel_order_greeter(plan.lead, stale, user=_agent(), refund=True, reason="x")

    assert str(exc.value) == "This greeter is already cancelled."
    refund.assert_not_called()
    assert plan.charges.filter(kind=Charge.Kind.REFUND).count() == 1


def test_a_reason_is_required():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    with pytest.raises(services.PaymentError, match="Give a reason."):
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason=" ")


def test_refunding_after_the_service_time_takes_an_admin():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, days=-0.1)
    with _refunds() as refund, pytest.raises(services.PaymentError) as exc:
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")
    assert "Admin" in str(exc.value)
    refund.assert_not_called()

    with _refunds():
        services.cancel_order_greeter(plan.lead, g, user=_admin(), refund=True, reason="x")
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_a_stripe_refusal_cancels_nothing():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    with (
        patch(REFUND, side_effect=stripe.error.CardError("no", None, "card_declined")),
        pytest.raises(stripe.error.StripeError),
    ):
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")
    g.refresh_from_db()
    assert g.cancelled_at is None and g.revenue_status == Reservation.RevenueStatus.DEFERRED


def test_a_trip_greeter_is_cancelled_with_its_trip_not_here():
    plan = _plan("400.00")
    trip = _trip(plan.lead)
    g = GreeterFactory(reservation=trip, lead=plan.lead)
    with pytest.raises(services.PaymentError):
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")


def test_cancel_greeter_options_follow_the_service_time():
    plan = _plan("400.00")
    _trip(plan.lead)
    ahead = _greeter(plan.lead, days=4)
    passed = _greeter(plan.lead, days=-0.1)

    agent = services.greeter_cancel_options(plan.lead, _agent())
    assert agent[ahead.pk]["past"] is False and agent[ahead.pk]["keep"] is False
    assert agent[ahead.pk]["can_refund"] is True
    assert agent[passed.pk]["past"] is True and agent[passed.pk]["keep"] is True
    assert agent[passed.pk]["can_refund"] is False
    assert services.greeter_cancel_options(plan.lead, _admin())[passed.pk]["can_refund"] is True


# --- cancelling the order ----------------------------------------------------------------


def test_cancelling_every_trip_cancels_the_greeter_with_its_own_share():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    shares = services.cancel_shares(plan.lead)

    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_agent(), reason="Event off")

    g.refresh_from_db(), a.refresh_from_db()
    assert result.order_cancelled is True
    assert result.refunded == Decimal("1000.00")
    assert a.cancel_refund == shares.trips[a.pk]
    assert g.cancel_refund == shares.greeters[g.pk]
    assert a.cancel_refund + g.cancel_refund == Decimal("1000.00")
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert Lead.objects.get(pk=plan.lead.pk).quote_total == Decimal("0.00")


def test_cancelling_some_trips_leaves_the_greeter_alone():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    _trip(plan.lead, "300.00", days=5)
    g = _greeter(plan.lead, "100.00", days=4)
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_agent(), reason="x")
    g.refresh_from_db()
    assert g.cancelled_at is None and g.revenue_status == Reservation.RevenueStatus.DEFERRED


def test_a_kept_greeter_stops_the_order_being_wholly_cancelled():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    _greeter(
        plan.lead, "100.00", days=-1, booked_total=Decimal("100.00"), cancelled_at=timezone.now()
    )
    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_agent(), reason="x")
    assert result.order_cancelled is False
    assert result.refunded == Decimal("900.00")


def test_cancel_booked_order_cancels_the_greeters_too():
    plan = _plan("0.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    services.cancel_booked_order(plan.lead)
    g.refresh_from_db()
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_releasing_an_engaged_hold_leaves_the_greeters_alone():
    plan = _plan("0.00", status=Lead.Status.ENGAGED)
    _trip(plan.lead)
    g = _greeter(plan.lead)
    plan.charges.create(
        kind=Charge.Kind.DEPOSIT,
        amount=Decimal("100.00"),
        status=Charge.Status.AUTHORIZED,
        stripe_payment_intent_id="pi_hold",
        idempotency_key="seed-hold",
    )
    with patch("apps.payments.services.stripe.PaymentIntent.cancel"):
        services.cancel_order(plan.lead, user=_admin(), reason="No cars")
    g.refresh_from_db()
    assert g.cancelled_at is None


def test_the_order_cancel_dialog_lists_greeters_as_their_own_lines():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    shares = services.cancel_shares(plan.lead)

    rows = services.cancel_options(plan.lead, _agent())

    trip_rows = [r for r in rows if r.get("kind") != "greeter"]
    (greeter_row,) = [r for r in rows if r.get("kind") == "greeter"]
    assert [r["pk"] for r in trip_rows] == [a.pk]
    assert greeter_row["pk"] == g.pk
    assert greeter_row["reference"] == "Greeter · Ana Diaz"
    assert greeter_row["amount"] == f"{shares.greeters[g.pk]:.2f}"


def test_the_order_cancel_dialog_leaves_greeters_out_when_the_order_cannot_go_wholly():
    plan = _plan("1000.00")
    _trip(plan.lead, "300.00", days=3)
    late = _trip(plan.lead, "300.00", days=-2)
    Reservation.objects.filter(pk=late.pk).update(trip_status=Reservation.TripStatus.LATE_CANCEL)
    _greeter(plan.lead, "100.00", days=4)
    rows = services.cancel_options(plan.lead, _agent())
    assert not [r for r in rows if r.get("kind") == "greeter"]


# --- the endpoint and the order page -----------------------------------------------------


def _cancel_url(g) -> str:
    return reverse("order_greeter_cancel", args=[g.lead_id, g.pk])


def test_the_cancel_endpoint_refunds_and_answers_like_the_others(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    client.force_login(_agent())
    with _refunds():
        res = client.post(
            _cancel_url(g),
            json.dumps({"refund": True, "reason": "Not needed"}),
            content_type="application/json",
        )
    body = res.json()
    assert res.status_code == 200 and body["ok"] is True
    assert body["greeter"]["id"] == g.pk
    assert "owing" in body
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_the_cancel_endpoint_refuses_a_second_cancel(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, cancelled_at=timezone.now())
    client.force_login(_agent())
    res = client.post(
        _cancel_url(g), json.dumps({"refund": True, "reason": "x"}), content_type="application/json"
    )
    assert res.status_code == 400
    assert res.json()["error"] == "This greeter is already cancelled."


def test_the_cancel_endpoint_takes_payments_access(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    client.force_login(_agent(payments=False))
    res = client.post(
        _cancel_url(g), json.dumps({"refund": True, "reason": "x"}), content_type="application/json"
    )
    assert res.status_code in (302, 403)
    g.refresh_from_db()
    assert g.cancelled_at is None


def test_the_cancel_endpoint_only_cancels_a_greeter_of_that_order(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    other = _plan("400.00")
    g = _greeter(other.lead)
    client.force_login(_agent())
    res = client.post(
        reverse("order_greeter_cancel", args=[plan.lead.pk, g.pk]),
        json.dumps({"refund": True, "reason": "x"}),
        content_type="application/json",
    )
    assert res.status_code == 404


def test_remove_without_payments_access_says_who_can_cancel(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    client.force_login(_agent(payments=False))
    res = client.post(reverse("order_greeter_remove", args=[g.pk]))
    assert res.status_code == 400
    said = res.json()["error"]
    assert said == "Cancel this greeter instead. Cancelling it needs payments access."


def test_the_order_page_offers_cancel_with_the_greeters_money_to_payments_users():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    share = services.cancel_shares(plan.lead).greeters[g.pk]

    (item,) = order_greeter_context(plan.lead, _agent())["order_greeters"]
    assert item["mustCancel"] is True
    assert item["cancel"] == {
        "url": _cancel_url(g),
        "share": f"{share:.2f}",
        "past": False,
        "keep": False,
        "can_refund": True,
    }

    (plain,) = order_greeter_context(plan.lead, _agent(payments=False))["order_greeters"]
    assert plain["mustCancel"] is True
    assert "cancel" not in plain


def test_a_cancelled_row_says_what_was_kept_or_refunded_to_payments_users_only():
    plan = _plan("400.00")
    _trip(plan.lead)
    _greeter(
        plan.lead,
        cancelled_at=timezone.now(),
        cancel_refund=Decimal("80.00"),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _greeter(plan.lead, "50.00", cancelled_at=timezone.now())

    refunded, kept = order_greeter_context(plan.lead, _agent())["order_greeters"]
    assert refunded["cancelNote"] == "Refunded $80.00"
    assert kept["cancelNote"] == "Kept $50.00"
    for item in order_greeter_context(plan.lead, _agent(payments=False))["order_greeters"]:
        assert item["cancelNote"] == ""


def test_the_order_page_offers_cancel_greeter_only_to_payments_users(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    page = reverse("order_detail", args=[plan.lead.pk])

    client.force_login(_agent())
    html = client.get(page).content.decode()
    assert "data-cancel-order-greeter" in html and f'@click="remove({g.pk})"' not in html

    client.force_login(_agent(payments=False))
    html = client.get(page).content.decode()
    assert "data-cancel-order-greeter" not in html and f'@click="remove({g.pk})"' in html
    assert _cancel_url(g) not in html


def test_the_order_page_marks_a_cancelled_greeter_in_muted_text_with_its_money(client):
    plan = _plan("400.00")
    _trip(plan.lead)
    _greeter(
        plan.lead,
        cancelled_at=timezone.now(),
        cancel_refund=Decimal("80.00"),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    page = reverse("order_detail", args=[plan.lead.pk])
    client.force_login(_agent())
    html = client.get(page).content.decode()
    assert '<span class="font-normal text-muted">&middot; Cancelled</span>' in html
    assert "Refunded $80.00" in html
    client.force_login(_agent(payments=False))
    html = client.get(page).content.decode()
    assert "&middot; Cancelled" in html and "Refunded $80.00" not in html
