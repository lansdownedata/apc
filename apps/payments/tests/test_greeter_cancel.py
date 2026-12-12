"""Cancelling an order-level greeter, and cancelling the order it sits on (spec 2026-12-11,
"Money: order-level" → "Cancellation")."""

import json
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import stripe
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.core.choices import Account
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
        **{"timezone": NY, **over},
    )


def _admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def _agent(payments=True):
    return UserFactory(role=User.Role.AGENT, can_manage_payments=payments)


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}"))


def _expected_split(pool, trips):
    """The trips' proportional split by price, rounded down, the remainder on the last."""
    weights = [t.line_total for t in trips]
    total = sum(weights, Decimal("0.00"))
    out = [(pool * w / total).quantize(CENTS, rounding=ROUND_DOWN) for w in weights[:-1]]
    return [*out, pool - sum(out, Decimal("0.00"))]


def _ledger_lines(entry) -> dict:
    return {line.account: (line.debit, line.credit) for line in entry.lines.all()}


# --- shares ------------------------------------------------------------------------------


def test_trip_and_greeter_shares_add_up_to_everything_refundable():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    b = _trip(plan.lead, "100.00", days=5)

    shares = services.cancel_shares(plan.lead)

    assert isinstance(shares, services.CancelShares)
    # Its slice by price would be $200, but only its $100 price was paid for it.
    assert shares.greeters == {g.pk: Decimal("100.00")}
    # The trips split the rest by the trip rule: the remainder on b, the last by date.
    assert [shares.trips[a.pk], shares.trips[b.pk]] == _expected_split(Decimal("900.00"), [a, b])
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
    assert shares.greeters == {g.pk: Decimal("100.00")}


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
    assert kept.cancelled_at is not None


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
    assert entry.kind == JournalEntry.Kind.REFUND_ISSUED
    assert _ledger_lines(entry) == {
        Account.CASH: (Decimal("0.00"), share),
        Account.CUSTOMER_DEPOSITS: (share, Decimal("0.00")),
    }
    assert ledger.order_balances(lead)["collected"] == Decimal("400.00") - share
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
    # One refund on the books for the whole order, everything back.
    (entry,) = JournalEntry.objects.filter(lead=plan.lead, kind=JournalEntry.Kind.REFUND_ISSUED)
    assert _ledger_lines(entry)[Account.CASH] == (Decimal("0.00"), Decimal("1000.00"))
    balances = ledger.order_balances(plan.lead)
    assert balances["collected"] == Decimal("0.00") and balances["deferred"] == Decimal("0.00")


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
    assert res.status_code == 403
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
        "kept": f"{share:.2f}",
        "past": False,
        "keep": False,
        "can_refund": True,
    }

    (plain,) = order_greeter_context(plan.lead, _agent(payments=False))["order_greeters"]
    assert plain["mustCancel"] is True
    assert "cancel" not in plain


def test_a_cancelled_row_says_what_was_kept_or_refunded_to_payments_users_only():
    # $350 covers the $300 trip and the $50 booked greeter, and nothing else: a kept
    # greeter tops up like a live one, so a bigger pool would pay the third one too.
    plan = _plan("350.00")
    _trip(plan.lead)
    _greeter(
        plan.lead,
        cancelled_at=timezone.now(),
        cancel_refund=Decimal("80.00"),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _greeter(plan.lead, "50.00", cancelled_at=timezone.now(), booked_total=Decimal("50.00"))
    _greeter(plan.lead, "60.00", cancelled_at=timezone.now())  # nothing paid for it
    _greeter(
        plan.lead,
        "70.00",
        cancelled_at=timezone.now(),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )

    refunded, kept, unpaid, nothing_back = order_greeter_context(plan.lead, _agent())[
        "order_greeters"
    ]
    assert refunded["cancelNote"] == "Refunded $80.00"
    assert kept["cancelNote"] == "Kept $50.00"
    assert unpaid["cancelNote"] == ""
    assert nothing_back["cancelNote"] == ""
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


# --- fix round 1 ---------------------------------------------------------------------------


@pytest.mark.parametrize("greeter_day", [4, 2], ids=["after-the-trip", "before-the-trip"])
def test_an_unpaid_greeter_added_after_the_balance_refunds_no_trip_money(greeter_day):
    # $300 trip booked (its total frozen, as `book_lead` does) and paid in full, then a
    # $100 greeter added: nothing was paid for the greeter. Even dated before the trip it
    # takes nothing: the booked pass hands the $300 to the trip's frozen total first.
    plan = _plan("300.00")
    trip = _trip(plan.lead, "300.00", days=3)
    Reservation.objects.filter(pk=trip.pk).update(booked_total=Decimal("300.00"))
    g = _greeter(plan.lead, "100.00", days=greeter_day)
    assert services.cancel_shares(plan.lead).greeters == {g.pk: Decimal("0.00")}
    assert services.greeter_cancel_options(plan.lead, _agent())[g.pk]["share"] == "0.00"

    with patch(REFUND) as refund:
        back = services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")

    refund.assert_not_called()
    g.refresh_from_db()
    assert back == Decimal("0.00") and g.cancel_refund == Decimal("0.00")
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    from apps.payments import trip_money

    trip.refresh_from_db()
    assert trip_money.money_for(trip).difference == Decimal("0.00")
    assert services.remaining_balance(Lead.objects.get(pk=plan.lead.pk)) == Decimal("0.00")


def test_a_partly_paid_greeter_refunds_only_what_was_paid_for_it():
    plan = _plan("340.00")
    trip = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    assert services.cancel_shares(plan.lead).greeters == {g.pk: Decimal("40.00")}

    with _refunds() as refund:
        back = services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")

    assert back == Decimal("40.00")
    assert refund.call_args.kwargs["amount"] == 4000
    from apps.payments import trip_money

    trip.refresh_from_db()
    assert trip_money.money_for(trip).difference == Decimal("0.00")


def test_a_trip_only_orders_shares_are_unchanged_by_greeter_support():
    plan = _plan("100.00")
    trips = [_trip(plan.lead, "10.00", days=d) for d in (3, 5, 7)]
    shares = services.cancel_shares(plan.lead)
    assert [shares.trips[t.pk] for t in trips] == [
        Decimal("33.33"),
        Decimal("33.33"),
        Decimal("33.34"),
    ]
    assert shares.greeters == {}


def test_a_greeters_share_never_promises_money_only_a_trip_charge_holds():
    # The order's own money was paid off-card (no Stripe intent), and the only card money
    # left is a cancelled trip's own charge, which a greeter refund can't draw on.
    plan = _plan("0.00")
    gone = _trip(plan.lead, "500.00", days=2)
    live = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    Reservation.objects.filter(pk=gone.pk).update(
        trip_status=Reservation.TripStatus.CANCELLED,
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    plan.charges.create(
        kind=Charge.Kind.TRIP,
        reservation=gone,
        amount=Decimal("500.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_trip_gone",
        idempotency_key="seed-trip-gone",
    )
    plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=live.line_total + g.total,
        status=Charge.Status.SUCCEEDED,
        idempotency_key="seed-offline",
    )
    from apps.payments import trip_money

    assert trip_money.greeter_allocation(plan.lead)[g.pk] == Decimal("100.00")
    assert services.cancel_shares(plan.lead).greeters == {g.pk: Decimal("0.00")}
    with patch(REFUND) as refund:
        back = services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")
    refund.assert_not_called()
    assert back == Decimal("0.00")


def test_a_greeter_past_its_service_time_takes_an_admin_in_the_order_cancel():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=-0.1)

    (row,) = [r for r in services.cancel_options(plan.lead, _agent()) if r.get("kind")]
    assert row["pk"] == g.pk and row["past"] is True and row["allowed"] is False
    (row,) = [r for r in services.cancel_options(plan.lead, _admin()) if r.get("kind")]
    assert row["allowed"] is True

    with patch(REFUND) as refund, pytest.raises(services.PaymentError, match="Admin"):
        services.cancel_trips(plan.lead, [a], user=_agent(), reason="x")
    refund.assert_not_called()
    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED and g.cancelled_at is None

    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")
    assert result.order_cancelled is True


def test_the_order_cancel_skips_a_greeter_cancelled_a_moment_before():
    plan = _plan("0.00")
    trip = _trip(plan.lead)
    g = _greeter(plan.lead)
    stale = Greeter.objects.get(pk=g.pk)
    services.cancel_order_greeter(plan.lead, g, user=_admin(), refund=True, reason="first")

    with patch("apps.payments.services._live_greeters", return_value=[stale]):
        services._cancel(plan.lead, [trip], whole=True, reason="second", user=_admin())

    g.refresh_from_db()
    assert g.cancel_reason == "first"
    assert Lead.objects.get(pk=plan.lead.pk).status == Lead.Status.LOST


def test_a_bad_zone_reads_as_the_default_zone():
    g = _greeter(_plan("0.00").lead, timezone="Not/AZone")
    assert g.service_passed_at is not None
    assert str(g.service_passed_at.tzinfo) == settings.TIME_ZONE
    assert services._greeter_when(g)


# --- an unpaid greeter: cancel with nothing to refund, or keep it owed --------------------


def test_an_unpaid_greeter_kept_after_its_service_time_stays_owed():
    plan = _plan("300.00")
    _trip(plan.lead, "300.00", days=-0.2)  # the trip comes first, and the $300 is its
    g = _greeter(plan.lead, "100.00", days=-0.1)  # added unpaid; its service time has passed
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert services.cancel_shares(lead).greeters == {g.pk: Decimal("0.00")}
    options = services.greeter_cancel_options(lead, _agent())[g.pk]
    assert options["keep"] is True  # the dialog starts on Keep

    with patch(REFUND) as refund:
        services.cancel_order_greeter(lead, g, user=_agent(), refund=False, reason="No-show")

    refund.assert_not_called()
    g.refresh_from_db()
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert lead.quote_total == Decimal("400.00")
    # Billed like a late-cancelled trip: the order owes the greeter's whole price.
    assert services.remaining_balance(lead) == g.total


def test_an_unpaid_greeter_cancelled_before_its_service_time_leaves_the_total():
    plan = _plan("300.00")
    _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert services.remaining_balance(lead) == Decimal("100.00")
    assert services.greeter_cancel_options(lead, _agent())[g.pk]["keep"] is False

    with patch(REFUND) as refund:
        services.cancel_order_greeter(lead, g, user=_agent(), refund=True, reason="Not needed")

    refund.assert_not_called()
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert lead.quote_total == Decimal("300.00")
    assert services.remaining_balance(lead) == Decimal("0.00")


def test_the_unpaid_greeter_dialog_offers_cancel_or_keep_owed():
    from pathlib import Path

    js = (Path(settings.BASE_DIR) / "static" / "js" / "app.js").read_text()
    assert "Cancel — nothing to refund" in js
    assert "Keep on the order (${money(item.total)} still owed)" in js
    assert "Keep ${money(kept)} (late cancel)" in js
    assert "Nothing was paid for this greeter." in js
    assert "Its money was paid outside the card and can't be refunded here." in js
    assert "Its service time has passed — an Admin can take it off the order." in js


def test_a_non_admin_cannot_take_an_unpaid_greeter_off_after_its_service_time():
    plan = _plan("300.00")
    _trip(plan.lead, "300.00", days=-0.2)
    g = _greeter(plan.lead, "100.00", days=-0.1)
    assert services.cancel_shares(plan.lead).greeters == {g.pk: Decimal("0.00")}
    assert services.greeter_cancel_options(plan.lead, _agent())[g.pk]["can_refund"] is False

    with pytest.raises(services.PaymentError, match="Only an Admin can take a greeter off"):
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=True, reason="x")
    g.refresh_from_db()
    assert g.cancelled_at is None

    services.cancel_order_greeter(plan.lead, g, user=_admin(), refund=True, reason="x")
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_keep_names_the_money_held_for_the_greeter_not_its_refund_slice():
    plan = _plan("450.00")
    a = _trip(plan.lead, "300.00", days=3)
    b = _trip(plan.lead, "100.00", days=5)
    Reservation.objects.filter(pk=a.pk).update(booked_total=Decimal("300.00"))
    Reservation.objects.filter(pk=b.pk).update(booked_total=Decimal("100.00"))
    g = _greeter(plan.lead, "100.00", days=4, booked_total=Decimal("100.00"))

    options = services.greeter_cancel_options(plan.lead, _agent())[g.pk]

    assert options["share"] == "90.00"  # its slice of $450 by price
    assert options["kept"] == "100.00"  # what the order holds for it
    with patch(REFUND):
        services.cancel_order_greeter(plan.lead, g, user=_agent(), refund=False, reason="x")
    (item,) = order_greeter_context(plan.lead, _agent())["order_greeters"]
    assert item["cancelNote"] == "Kept $100.00"


def test_a_greeter_paid_off_card_offers_keep_with_its_money_and_nothing_to_refund():
    plan = _plan("0.00")
    _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=Decimal("400.00"),
        status=Charge.Status.SUCCEEDED,
        idempotency_key="seed-offline-all",
    )
    options = services.greeter_cancel_options(plan.lead, _agent())[g.pk]
    assert options["share"] == "0.00" and options["kept"] == "100.00"


# --- the last live trip (Review Focus 3) ---------------------------------------------------


def _no_show(lead, rate="200.00"):
    trip = _trip(lead, rate, days=-2)
    Reservation.objects.filter(pk=trip.pk).update(
        trip_status=Reservation.TripStatus.NO_SHOW, booked_total=Decimal(rate)
    )
    return trip


def _kept_greeter(lead):
    return _greeter(
        lead, "100.00", days=-1, booked_total=Decimal("100.00"), cancelled_at=timezone.now()
    )


@pytest.mark.parametrize("chargeable", [_no_show, _kept_greeter], ids=["no-show", "kept-greeter"])
def test_cancelling_the_last_live_trip_cancels_the_greeter_with_its_own_refund(chargeable):
    # Something chargeable stays on the order, so this is the partial path: the order stays
    # booked. The greeter still goes with its last trip, in the same step, refunded on its own.
    plan = _plan("1000.00")
    chargeable(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    shares = services.cancel_shares(plan.lead)
    assert shares.greeters[g.pk] > 0

    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_agent(), reason="Event off")

    a.refresh_from_db(), g.refresh_from_db()
    lead = Lead.objects.get(pk=plan.lead.pk)
    assert result.order_cancelled is False and lead.status == Lead.Status.BOOKED
    assert result.refunded == shares.trips[a.pk] + shares.greeters[g.pk]
    assert a.cancel_refund == shares.trips[a.pk]
    assert g.cancel_refund == shares.greeters[g.pk]
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert g.cancel_reason == "Event off" and g.cancelled_by is not None
    # One moment for the whole step, so the trip's restore can find its greeter.
    assert g.cancelled_at == a.cancelled_at
    # Its own refund line, order-level, naming the greeter, as a greeter cancel has.
    row = plan.charges.get(kind=Charge.Kind.REFUND, reservation__isnull=True)
    assert row.amount == shares.greeters[g.pk]
    assert JournalEntry.objects.get(charge=row).memo == "Refund: Greeter Ana Diaz"
    # No live order is left with greeters but no trips.
    assert services._live_trips(lead) == [] and services._live_greeters(lead) == []


def test_the_whole_cancel_stamps_its_greeters_with_the_trips_cancel_time():
    plan = _plan("1000.00")
    a = _trip(plan.lead, "300.00", days=3)
    b = _trip(plan.lead, "200.00", days=5)
    g = _greeter(plan.lead, "100.00", days=4)
    with _refunds():
        services.cancel_trips(plan.lead, [a, b], user=_agent(), reason="x")
    a.refresh_from_db(), b.refresh_from_db(), g.refresh_from_db()
    assert a.cancelled_at == b.cancelled_at == g.cancelled_at


def test_the_last_trip_takes_an_admin_for_a_greeter_past_its_service_time():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=-0.1)

    with patch(REFUND) as refund, pytest.raises(services.PaymentError, match="Admin"):
        services.cancel_trips(plan.lead, [a], user=_agent(), reason="x")
    refund.assert_not_called()
    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED and g.cancelled_at is None

    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_a_stripe_refusal_of_the_greeters_refund_cancels_nothing():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)

    # The trip's refund goes through; the greeter's, the next one, is refused.
    answers = [MagicMock(id="re_trip"), stripe.error.APIConnectionError("down")]
    with patch(REFUND, side_effect=answers), pytest.raises(stripe.error.StripeError):
        services.cancel_trips(plan.lead, [a], user=_agent(), reason="x")
    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED and g.cancelled_at is None


def test_cancel_booked_order_with_only_greeters_left_cancels_them():
    plan = _plan("0.00")
    trip = _trip(plan.lead)
    g = _greeter(plan.lead)
    Reservation.objects.filter(pk=trip.pk).update(
        trip_status=Reservation.TripStatus.CANCELLED,
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    services.cancel_booked_order(plan.lead)
    g.refresh_from_db()
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_the_cancel_dialog_lists_the_greeters_when_the_order_cannot_go_wholly():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    share = services.cancel_shares(plan.lead).greeters[g.pk]
    (row,) = [r for r in services.cancel_options(plan.lead, _agent()) if r.get("kind")]
    assert (row["pk"], row["amount"]) == (g.pk, f"{share:.2f}")


# --- restoring the trip, and its greeters ---------------------------------------------------


@pytest.fixture
def _no_la(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


def _card(plan):
    plan.stripe_customer_id, plan.stripe_payment_method_id = "cus_1", "pm_1"
    plan.card_brand, plan.card_last4 = "visa", "4242"
    plan.save()
    return plan


def _charges(pi="pi_restore"):
    return patch.object(
        stripe.PaymentIntent,
        "create",
        side_effect=lambda **kw: MagicMock(id=pi, status="succeeded", amount=kw["amount"]),
    )


def _fresh(lead):
    return Lead.objects.get(pk=lead.pk)


def _pay(plan, amount):
    """Collect `amount` more on the order, as a paid balance."""
    charge = plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=amount,
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=f"pi_more_{plan.pk}",
        idempotency_key=f"seed-more-{plan.pk}",
    )
    ledger.post_capture(
        lead=plan.lead,
        amount=amount,
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key=f"cap-more-{plan.pk}",
        charge=charge,
    )


def _wholly_cancelled():
    """$300 trip and $100 greeter, $400 paid, both cancelled with the order."""
    plan = _card(_plan("400.00"))
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="Event off")
    a.refresh_from_db(), g.refresh_from_db()
    assert (a.cancel_refund, g.cancel_refund) == (Decimal("300.00"), Decimal("100.00"))
    return plan, a, g


def test_restore_lists_the_greeters_cancelled_with_the_trip_ticked(_no_la):
    plan, a, g = _wholly_cancelled()
    # One cancelled on its own, at another moment, is not the trip's to bring back.
    _greeter(plan.lead, "50.00", cancelled_at=timezone.now() - timedelta(hours=1))

    row = services.restore_options(_fresh(plan.lead), _admin())[a.pk]

    (item,) = row["greeters"]
    assert item["pk"] == g.pk and item["reference"] == "Greeter · Ana Diaz"
    assert item["refund"] == "100.00" and item["total"] == "100.00"
    # The amount shown (every greeter ticked) charges back the greeter's refund too.
    assert row["amount"] == "400.00" and row["can_charge"] is True


def test_restoring_with_the_greeter_ticked_charges_both_back_and_it_rejoins_the_total(_no_la):
    plan, a, g = _wholly_cancelled()

    with _charges() as create:
        result = services.restore_trip(
            _fresh(plan.lead), a, user=_admin(), charge=True, greeter_ids=[g.pk]
        )

    g.refresh_from_db()
    lead = _fresh(plan.lead)
    assert result.charged == Decimal("400.00") and result.owed == Decimal("0.00")
    assert create.call_args.kwargs["amount"] == 40000
    assert result.greeters == [g]
    assert lead.status == Lead.Status.BOOKED
    assert (g.cancelled_at, g.cancelled_by, g.cancel_reason) == (None, None, "")
    assert g.cancel_refund == Decimal("0.00")
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert lead.quote_total == Decimal("400.00")
    assert services.remaining_balance(lead) == Decimal("0.00")
    assert services._live_greeters(lead) == [g]
    # The plan books again on the order as it stands, greeter included.
    plan.refresh_from_db()
    assert plan.quote_total == Decimal("400.00")


def test_an_unticked_greeter_stays_cancelled_and_is_not_charged(_no_la):
    plan, a, g = _wholly_cancelled()

    with _charges() as create:
        result = services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    g.refresh_from_db()
    assert result.charged == Decimal("300.00") and result.greeters == []
    assert create.call_args.kwargs["amount"] == 30000
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert _fresh(plan.lead).quote_total == Decimal("300.00")


def test_restoring_without_charging_leaves_the_greeters_refund_owed(_no_la):
    plan, a, g = _wholly_cancelled()

    with patch.object(stripe.PaymentIntent, "create") as create:
        result = services.restore_trip(
            _fresh(plan.lead), a, user=_admin(), charge=False, greeter_ids=[g.pk]
        )

    create.assert_not_called()
    assert result.owed == Decimal("400.00")
    assert services.remaining_balance(_fresh(plan.lead)) == Decimal("400.00")


BOOKED_ALREADY = "This greeter's revenue was already booked. Add the greeter again instead."


def _recognised_then_cancelled():
    """$300 trip and $100 greeter, $400 paid; the greeter's revenue booked, then both
    cancelled with the order."""
    plan = _card(_plan("400.00"))
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    Greeter.objects.filter(pk=g.pk).update(recognized_at=timezone.now())
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")
    a.refresh_from_db(), g.refresh_from_db()
    return plan, a, g


@pytest.mark.parametrize("charge", [True, False], ids=["charge", "leave-owed"])
def test_a_recognised_greeter_cannot_be_restored(_no_la, charge):
    plan, a, g = _recognised_then_cancelled()

    with (
        patch.object(stripe.PaymentIntent, "create") as create,
        pytest.raises(services.PaymentError, match=BOOKED_ALREADY),
    ):
        services.restore_trip(
            _fresh(plan.lead), a, user=_admin(), charge=charge, greeter_ids=[g.pk]
        )

    # Refused before any money moves: nothing is charged and nothing comes back.
    create.assert_not_called()
    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status == Reservation.TripStatus.CANCELLED
    assert g.cancelled_at is not None
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert _fresh(plan.lead).status == Lead.Status.LOST


def test_the_restore_dialog_offers_a_recognised_greeter_disabled_and_charges_without_it(_no_la):
    plan, a, g = _recognised_then_cancelled()

    row = services.restore_options(_fresh(plan.lead), _admin())[a.pk]

    (item,) = row["greeters"]
    assert item["pk"] == g.pk and item["blocked"] == BOOKED_ALREADY
    # The charge-back figure is the trip's alone.
    assert row["amount"] == "300.00"

    with _charges() as create:
        result = services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    assert result.charged == Decimal("300.00") and result.greeters == []
    assert create.call_args.kwargs["amount"] == 30000
    g.refresh_from_db()
    assert g.cancelled_at is not None


def test_a_greeter_cancelled_before_its_revenue_was_booked_is_not_blocked(_no_la):
    plan, a, g = _wholly_cancelled()
    (item,) = services.restore_options(_fresh(plan.lead), _admin())[a.pk]["greeters"]
    assert item["blocked"] == ""


@pytest.mark.parametrize("which", ["live", "on-its-own", "other-order", "trip-level", "unknown"])
def test_restore_refuses_a_greeter_that_was_not_cancelled_with_the_trip(_no_la, which):
    plan, a, g = _wholly_cancelled()
    if which == "live":
        other = _greeter(plan.lead)
    elif which == "on-its-own":
        other = _greeter(plan.lead, cancelled_at=timezone.now() - timedelta(hours=1))
    elif which == "other-order":
        other = _greeter(_plan("0.00").lead, cancelled_at=a.cancelled_at)
    elif which == "trip-level":
        other = GreeterFactory(reservation=a, lead=plan.lead)
    pk = other.pk if which != "unknown" else 999999

    with (
        patch.object(stripe.PaymentIntent, "create") as create,
        pytest.raises(services.PaymentError, match="wasn't cancelled with this trip"),
    ):
        services.restore_trip(
            _fresh(plan.lead), a, user=_admin(), charge=True, greeter_ids=[g.pk, pk]
        )
    create.assert_not_called()
    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status == Reservation.TripStatus.CANCELLED and g.cancelled_at is not None


def test_a_restored_greeter_is_never_charged_twice(_no_la):
    plan = _card(_plan("600.00"))
    a = _trip(plan.lead, "300.00", days=3)
    b = _trip(plan.lead, "200.00", days=5)
    g = _greeter(plan.lead, "100.00", days=4)
    with _refunds():
        services.cancel_trips(plan.lead, [a, b], user=_admin(), reason="x")
    b.refresh_from_db(), g.refresh_from_db()
    g_refund, b_refund = g.cancel_refund, b.cancel_refund
    assert g_refund > 0

    with _charges("pi_a"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True, greeter_ids=[g.pk])
    # b was cancelled in the same step, but the greeter is back already.
    assert services.restore_options(_fresh(plan.lead), _admin())[b.pk]["greeters"] == []
    with pytest.raises(services.PaymentError, match="wasn't cancelled with this trip"):
        services.restore_trip(_fresh(plan.lead), b, user=_admin(), charge=True, greeter_ids=[g.pk])
    with _charges("pi_b") as create:
        result = services.restore_trip(_fresh(plan.lead), b, user=_admin(), charge=True)
    assert result.charged == b_refund
    assert create.call_args.kwargs["amount"] == int(b_refund * 100)
    lead = _fresh(plan.lead)
    assert ledger.order_balances(lead)["collected"] == Decimal("600.00")
    assert services.remaining_balance(lead) == Decimal("0.00")


def test_the_partial_path_round_trip_puts_the_money_back_as_it_was(_no_la):
    from apps.payments import trip_money

    plan = _card(_plan("0.00"))
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    _pay(plan, _fresh(plan.lead).quote_total)  # paid in full, nothing over
    before = (
        services.remaining_balance(_fresh(plan.lead)),
        trip_money.money_for(a).difference,
        trip_money.greeter_allocation(plan.lead),
        _fresh(plan.lead).quote_total,
    )
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")
    a.refresh_from_db(), g.refresh_from_db()
    refunded = a.cancel_refund + g.cancel_refund

    with _charges():
        result = services.restore_trip(
            _fresh(plan.lead), a, user=_admin(), charge=True, greeter_ids=[g.pk]
        )

    assert result.charged == refunded
    a.refresh_from_db()
    after = (
        services.remaining_balance(_fresh(plan.lead)),
        trip_money.money_for(a).difference,
        trip_money.greeter_allocation(plan.lead),
        _fresh(plan.lead).quote_total,
    )
    assert after == before
    # Part of it refills the order's money (the greeter's refund was order-level), so the
    # charge-back is order money, never booked against the trip.
    charge = plan.charges.get(stripe_payment_intent_id="pi_restore")
    assert (charge.kind, charge.reservation_id) == (Charge.Kind.BALANCE, None)


def test_a_trip_level_greeter_comes_back_with_its_trip(_no_la):
    plan = _card(_plan("0.00"))
    a = _trip(plan.lead, "300.00", days=3)
    b = _trip(plan.lead, "300.00", days=5)
    GreeterFactory(reservation=a, lead=plan.lead, amount=Decimal("50.00"))
    a.refresh_from_db()
    price = a.line_total
    before = _fresh(plan.lead).quote_total
    _pay(plan, before)
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")
    a.refresh_from_db()
    refunded = a.cancel_refund
    assert refunded > 0
    assert services.restore_options(_fresh(plan.lead), _admin())[a.pk]["greeters"] == []

    with _charges():
        result = services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    a.refresh_from_db()
    assert result.charged == refunded
    assert a.greeter_total == Decimal("50.00") and a.line_total == price
    assert _fresh(plan.lead).quote_total == before == price + b.line_total


def test_the_restore_endpoint_brings_the_ticked_greeters_back(client, _no_la):
    plan, a, g = _wholly_cancelled()
    client.force_login(_admin())
    with _charges():
        res = client.post(
            reverse("order_restore_trip", args=[plan.lead.pk, a.pk]),
            {"charge": "1", "greeters": [str(g.pk)]},
        )
    assert res.status_code == 200, res.content
    assert res.json()["charged"] == "400.00"
    assert "greeter" in res.json()["message"]
    g.refresh_from_db()
    assert g.cancelled_at is None


def test_the_restore_endpoint_refuses_a_bad_greeter_value(client, _no_la):
    plan, a, g = _wholly_cancelled()
    client.force_login(_admin())
    res = client.post(reverse("order_restore_trip", args=[plan.lead.pk, a.pk]), {"greeters": ["x"]})
    assert res.status_code == 400
    a.refresh_from_db()
    assert a.trip_status == Reservation.TripStatus.CANCELLED


# --- the dialogs (static/js/app.js), run under node ------------------------------------------

_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const calls = { shown: [], posts: [], toggles: [] };
const el = (value) => ({ value, textContent: "", classList: {
  remove: () => {}, toggle: (c, on) => calls.toggles.push([c, on]) } });
const amount = el("");
const els = {};
const get = (q) => (els[q] = els[q] || el(""));
const ctx = {
  calls,
  URLSearchParams,
  window: { location: { reload: () => {} } },
  document: {
    querySelector: (q) => (q.includes("restore-charge") ? el(input.charge) : null),
    querySelectorAll: (q) => (input.checked[q.match(/name="([^"]+)"/)[1]] || []).map(el),
    getElementById: () => el(""),
  },
  Alpine: { store: () => ({ show: (o) => calls.shown.push(o), push: () => {} }) },
  escapeHtml: (s) => String(s),
  postForm: async (url, body) => {
    calls.posts.push(body instanceof URLSearchParams ? [...body] : Object.entries(body));
    return { ok: true };
  },
};
vm.createContext(ctx);
vm.runInContext(input.source + "; " + input.call, ctx);
(async () => {
  const shown = calls.shown[0];
  const root = { querySelector: (q) => (q.includes("restore-amount") || q.includes("total")
    ? amount : get(q)) };
  const sync = ctx.window.syncRestoreTrip || ctx.window.syncCancelRefund;
  sync(root);
  if (input.confirm) await shown.onConfirm();
  process.stdout.write(JSON.stringify({
    message: shown.message, html: shown.html, posts: calls.posts,
    synced: amount.textContent, toggles: calls.toggles,
    checked: Object.fromEntries(Object.entries(els).map(([q, e]) => [q, e.checked === true])),
  }));
})();
"""


def _run_dialog(fn: str, opts: dict, *, checked: dict, charge="1", confirm=True) -> dict:
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    js = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()
    start = js.index(f"function {fn}(")
    source = js[start : js.index(f"window.{fn} =", start)]
    payload = {
        "source": source,
        "call": f"{fn}({json.dumps(opts)});",
        "checked": checked,
        "charge": charge,
        "confirm": confirm,
    }
    result = subprocess.run(
        ["node", "-e", _HARNESS], input=json.dumps(payload), capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_restore_dialog_lists_the_greeter_ticked_and_posts_it(_no_la):
    plan, a, g = _wholly_cancelled()
    opts = {"url": "/r/", **services.restore_options(_fresh(plan.lead), _admin())[a.pk]}

    out = _run_dialog("restoreTrip", opts, checked={"restore-greeter": [str(g.pk)]})

    assert f'name="restore-greeter" value="{g.pk}" checked' in out["html"]
    assert "Greeter · Ana Diaz" in out["html"] and "$100.00 refunded" in out["html"]
    assert "$400.00 was refunded when this trip and its greeter were cancelled" in out["message"]
    assert out["synced"] == "$400.00"
    assert out["posts"] == [[["charge", "1"], ["greeters", str(g.pk)]]]


def test_unticking_the_greeter_takes_its_refund_off_the_amount(_no_la):
    plan, a, g = _wholly_cancelled()
    lead = _fresh(plan.lead)
    opts = {"url": "/r/", **services.restore_options(lead, _admin())[a.pk]}

    out = _run_dialog("restoreTrip", opts, checked={"restore-greeter": []}, charge="0")

    # The dialog's figure for no greeter is the server's.
    assert out["synced"] == f"${services.restore_quote(lead, a).amount:,.2f}" == "$300.00"
    assert out["posts"] == [[["charge", "0"]]]


def test_the_restore_dialog_lists_a_recognised_greeter_unticked_and_disabled(_no_la):
    plan, a, g = _recognised_then_cancelled()
    opts = {"url": "/r/", **services.restore_options(_fresh(plan.lead), _admin())[a.pk]}

    # A disabled box is never ticked, so the page finds none ticked.
    out = _run_dialog("restoreTrip", opts, checked={"restore-greeter": []})

    assert f'name="restore-greeter" value="{g.pk}" disabled' in out["html"]
    assert f'name="restore-greeter" value="{g.pk}" checked' not in out["html"]
    assert BOOKED_ALREADY in out["html"]
    # Its refund is not offered back: the figure and the sentence are the trip's alone.
    assert "$300.00 was refunded when this trip was cancelled." in out["message"]
    assert out["synced"] == "$300.00"
    assert out["posts"] == [[["charge", "1"]]]


def test_the_cancel_dialog_locks_the_greeters_in_once_the_last_trip_is_ticked():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    rows = services.cancel_options(plan.lead, _agent())
    opts = {"url": "/c/", "quote": "APC-1", "trips": rows}

    shown = _run_dialog(
        "cancelRefund",
        {**opts, "preselect": a.pk},
        checked={"cancel-trip": [str(a.pk)]},
        confirm=False,
    )
    assert "Greeters on this order are cancelled with its last trip." in shown["html"]
    assert f'data-cancel-greeter="{g.pk}"' in shown["html"]
    assert 'type="checkbox" checked disabled' in shown["html"]
    assert 'data-cancel-greeters class="grid gap-2 "' in shown["html"]  # shown
    assert shown["toggles"] == [["hidden", False]]

    hidden = _run_dialog("cancelRefund", opts, checked={"cancel-trip": []}, confirm=False)
    assert 'data-cancel-greeters class="grid gap-2 hidden"' in hidden["html"]
    assert hidden["toggles"] == [["hidden", True]]


# --- fix round 1 (Task 9 review) ---------------------------------------------------------------


def test_the_last_trip_never_refunds_a_greeter_cancelled_on_its_own_a_moment_before():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    stale = Greeter.objects.get(pk=g.pk)
    shares = services.cancel_shares(plan.lead)
    with _refunds():
        first = services.cancel_order_greeter(
            plan.lead, g, user=_admin(), refund=True, reason="first"
        )
    assert first > 0

    # cancel_trips read the greeter, and its share, as live before the other cancel landed.
    with (
        _refunds() as refund,
        patch("apps.payments.services._live_greeters", return_value=[stale]),
        patch("apps.payments.services.cancel_shares", return_value=shares),
    ):
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="second")

    g.refresh_from_db()
    assert g.cancel_reason == "first" and g.cancel_refund == first
    greeter_refunds = plan.charges.filter(
        kind=Charge.Kind.REFUND, note="Greeter Ana Diaz cancelled"
    )
    assert greeter_refunds.count() == 1
    assert refund.call_count == 1  # the trip's own refund only


def test_the_last_trip_cancels_the_greeters_it_checked_not_a_fresh_read():
    plan = _plan("1000.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)
    real = services._live_greeters
    calls = []

    def first_reads_only(lead):
        calls.append(lead)
        # cancel_trips' own read and cancel_shares' see the greeter; a later re-read would not.
        return real(lead) if len(calls) <= 2 else []

    with _refunds(), patch("apps.payments.services._live_greeters", side_effect=first_reads_only):
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")

    g.refresh_from_db()
    assert g.cancelled_at is not None and g.revenue_status == Reservation.RevenueStatus.REVERSED


def test_a_greeter_cancel_that_fails_rolls_the_trip_back_too():
    plan = _plan("0.00")
    _no_show(plan.lead)
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, "100.00", days=4)

    with (
        patch("apps.reservations.greeters.cancel_greeter", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="x")

    a.refresh_from_db(), g.refresh_from_db()
    assert a.trip_status != Reservation.TripStatus.CANCELLED and a.cancelled_at is None
    assert g.cancelled_at is None


@pytest.mark.parametrize("wholly", [True, False], ids=["goes-wholly", "stays-booked"])
def test_the_cancel_dialog_only_says_the_order_goes_when_it_does(wholly):
    plan = _plan("1000.00")
    if not wholly:
        _no_show(plan.lead)
    _trip(plan.lead, "300.00", days=3)
    _greeter(plan.lead, "100.00", days=4)
    lead = Lead.objects.get(pk=plan.lead.pk)
    opts = {
        "url": "/c/",
        "quote": "APC-1",
        "trips": services.cancel_options(lead, _agent()),
        "goes_wholly": services._goes_wholly(lead),
    }
    out = _run_dialog("cancelRefund", opts, checked={"cancel-trip": []}, confirm=False)
    if wholly:
        assert "Cancelling every trip cancels the order and its greeter." in out["message"]
    else:
        assert "cancels the order" not in out["message"]
        assert (
            "Cancelling every trip cancels its greeter too; the order stays booked."
            in (out["message"])
        )


def test_both_cancel_dialogs_are_told_whether_the_order_goes(client):
    plan = _plan("1000.00")
    _no_show(plan.lead)
    trip = _trip(plan.lead, "300.00", days=3)
    client.force_login(_admin())
    html = client.get(reverse("order_detail", args=[plan.lead.pk])).content.decode()
    assert "goes_wholly: false" in html
    from apps.dispatch.views import _cancel_flow

    assert _cancel_flow(_admin(), trip)["goes_wholly"] is False


def test_the_charge_choice_goes_when_unticking_leaves_nothing_to_charge():
    opts = {
        "url": "/r/",
        "reference": "APC-1-1",
        "amount": "100.00",
        "can_charge": True,
        "card": "Visa ending 4242",
        "note": "",
        "rebooks": False,
        "trip_amount": "0.00",
        "trip_owes": "0.00",
        "greeters": [
            {"pk": 7, "reference": "Greeter", "when": "x", "refund": "100.00", "total": "100.00"}
        ],
    }
    ticked = _run_dialog("restoreTrip", opts, checked={"restore-greeter": ["7"]}, confirm=False)
    assert "data-restore-choices" in ticked["html"] and "Charge the Visa" in ticked["html"]
    assert ticked["toggles"] == [["hidden", False]]

    unticked = _run_dialog("restoreTrip", opts, checked={"restore-greeter": []}, confirm=False)
    assert unticked["synced"] == "$0.00"
    assert unticked["toggles"] == [["hidden", True]]
    assert unticked["checked"]['input[name="restore-charge"][value="0"]'] is True
