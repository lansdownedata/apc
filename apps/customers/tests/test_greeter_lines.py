"""Greeters in the customer portal (spec 2026-12-11, "Other flows" and "Telling the
customer"). A trip's greeter is a line in its trip's charges; an order's greeter is listed
under the trip's charges as "Also on this booking", never inside the trip's total. The
person (name and mobile) shows on a booked order only."""

import html
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.customers import home, receipts, selectors
from apps.customers.trip_detail import trip_detail
from apps.leads import services as lead_services
from apps.leads.models import Lead
from apps.payments.factories import ChargeFactory
from apps.payments.models import Charge, PaymentPlan
from apps.reservations.factories import GreeterFactory
from apps.reservations.models import Reservation, TripReview

pytestmark = pytest.mark.django_db

S = Reservation.TripStatus
LA = "America/Los_Angeles"


def _day(days: int) -> date:
    return timezone.localdate() + timedelta(days=days)


def _trip(account, make_trip, status=Lead.Status.QUOTED, **kw) -> Reservation:
    kw.setdefault("pickup_date", _day(30))
    kw.setdefault("pickup_time", time(9, 0))
    kw.setdefault("pickup_timezone", "America/New_York")
    return make_trip(
        account,
        lead__status=status,
        lead__quote_expires_at=timezone.now() + timedelta(days=10),
        rate=Decimal("200"),
        hours=Decimal("2"),
        min_hours=0,
        **kw,
    )


def _order_greeter(lead, **kw):
    kw.setdefault("amount", Decimal("150"))
    kw.setdefault("service_date", date(2027, 6, 5))
    kw.setdefault("start_time", time(14, 0))
    kw.setdefault("timezone", LA)
    kw.setdefault("mobile", "+12025550142")
    return GreeterFactory(order_level=True, lead=lead, **kw)


def _trip_greeter(trip, **kw):
    kw.setdefault("amount", Decimal("90"))
    greeter = GreeterFactory(
        reservation=trip,
        lead=trip.lead,
        first_name="Tomas",
        last_name="Reyes",
        mobile="+13105550199",
        **kw,
    )
    trip.refresh_extras_total()
    return greeter


def _detail(account, trip: Reservation) -> dict:
    return trip_detail(account, selectors.trip_or_404(account, trip.pk))


def _body(client, trip: Reservation) -> str:
    response = client.get(reverse("customers:trip", args=[trip.pk]))
    assert response.status_code == 200
    return html.unescape(response.content.decode())


# --- the trip page ----------------------------------------------------------------------


def test_a_trips_greeter_is_a_charges_line_and_the_lines_add_up_to_the_total(account, make_trip):
    trip = _trip(account, make_trip)
    _trip_greeter(trip)

    detail = _detail(account, trip)

    assert [line["label"] for line in detail["price_lines"]] == ["Base fare", "Greeter"]
    assert sum(line["amount"] for line in detail["price_lines"]) == detail["total"]
    assert detail["total"] == Decimal("490.00")


def test_a_trips_greeters_person_shows_on_a_booked_order_only(account, client_as, make_trip):
    quoted = _trip(account, make_trip)
    _trip_greeter(quoted)
    booked = _trip(account, make_trip, status=Lead.Status.BOOKED)
    _trip_greeter(booked)

    [_, unbooked_line] = _detail(account, quoted)["price_lines"]
    [_, booked_line] = _detail(account, booked)["price_lines"]

    assert unbooked_line["person"] is None
    assert booked_line["person"] == {
        "name": "Tomas Reyes",
        "cell": {"tel": "+13105550199", "display": "(310) 555-0199"},
    }
    client = client_as(account)
    assert "Tomas Reyes" not in _body(client, quoted)
    body = _body(client, booked)
    assert "Tomas Reyes" in body and "(310) 555-0199" in body


def test_an_order_greeter_is_listed_under_the_trips_charges_not_inside_its_total(
    account, client_as, make_trip
):
    trip = _trip(account, make_trip)
    _order_greeter(trip.lead)

    detail = _detail(account, trip)

    assert detail["total"] == trip.line_total == Decimal("400.00")
    [greeter] = detail["order_greeters"]
    assert greeter["label"] == "Greeter"
    assert greeter["when"] == "Sat, Jun 5 · 2:00 PM PDT"
    assert greeter["amount"] == Decimal("150.00")
    assert greeter["person"] is None, "an unbooked quote never shows the person"
    assert greeter["cancelled"] is False
    body = _body(client_as(account), trip)
    assert "Also on this booking" in body
    assert "Sat, Jun 5 · 2:00 PM PDT" in body and "$150.00" in body
    assert "Ana Diaz" not in body and "(202) 555-0142" not in body


def test_a_booked_orders_greeter_shows_its_name_and_mobile(account, client_as, make_trip):
    trip = _trip(account, make_trip, status=Lead.Status.BOOKED)
    _order_greeter(trip.lead)

    [greeter] = _detail(account, trip)["order_greeters"]

    assert greeter["person"] == {
        "name": "Ana Diaz",
        "cell": {"tel": "+12025550142", "display": "(202) 555-0142"},
    }
    body = _body(client_as(account), trip)
    assert "Ana Diaz" in body and "tel:+12025550142" in body


def test_an_unassigned_booked_greeter_shows_no_person(account, make_trip):
    trip = _trip(account, make_trip, status=Lead.Status.BOOKED)
    _order_greeter(trip.lead, first_name="", last_name="", mobile="")

    [greeter] = _detail(account, trip)["order_greeters"]

    assert greeter["person"] is None


def test_refunded_and_free_order_greeters_are_left_off_a_kept_one_says_cancelled(
    account, client_as, make_trip
):
    trip = _trip(account, make_trip)
    _order_greeter(
        trip.lead,
        amount=Decimal("80"),
        cancelled_at=timezone.now(),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _order_greeter(trip.lead, amount=Decimal("0"))
    _order_greeter(trip.lead, amount=Decimal("60"), cancelled_at=timezone.now())

    shown = _detail(account, trip)["order_greeters"]

    assert [(g["amount"], g["cancelled"]) for g in shown] == [(Decimal("60.00"), True)]
    body = _body(client_as(account), trip)
    assert "$80.00" not in body and "Cancelled" in body


def test_an_unpriced_trip_lists_no_order_greeters(account, make_trip):
    trip = _trip(account, make_trip, status=Lead.Status.NEW)
    _order_greeter(trip.lead)

    detail = _detail(account, trip)

    assert detail["total"] is None and detail["order_greeters"] == []


def test_a_cancelled_greeters_person_is_never_shown_even_on_a_booked_order(
    account, client_as, make_trip
):
    trip = _trip(account, make_trip, status=Lead.Status.BOOKED)
    _order_greeter(trip.lead, cancelled_at=timezone.now())

    [greeter] = _detail(account, trip)["order_greeters"]

    assert greeter["cancelled"] is True and greeter["person"] is None
    body = _body(client_as(account), trip)
    assert "Ana Diaz" not in body and "(202) 555-0142" not in body


# --- the receipt ------------------------------------------------------------------------


def test_a_receipt_itemises_its_trips_greeter_and_still_adds_up(account, make_trip):
    trip = _trip(account, make_trip, pickup_date=date(2026, 11, 18), status=Lead.Status.QUOTED)
    _trip_greeter(trip)
    _order_greeter(trip.lead)
    lead_services.book_lead(trip.lead)
    trip.refresh_from_db()
    plan = PaymentPlan.objects.get(lead_id=trip.lead_id)
    ChargeFactory(
        plan=plan,
        amount=trip.lead.quote_total,
        kind=Charge.Kind.DEPOSIT,
        status=Charge.Status.SUCCEEDED,
        captured_at=datetime(2026, 10, 28, 15, 0, tzinfo=UTC),
        card_brand="visa",
        card_last4="4242",
    )
    Reservation.objects.filter(pk=trip.pk).update(trip_status=S.DONE)
    TripReview.objects.create(reservation=trip, processed_at=timezone.now())

    ctx = receipts.receipt_context(selectors.trip_or_404(account, trip.pk))

    assert ctx["lines"] == [
        ("Base fare", Decimal("400.00")),
        ("Greeter", Decimal("90.00")),
    ], "the order's greeter is not this trip's money"
    assert sum(amount for _, amount in ctx["lines"]) == ctx["total"] == Decimal("490.00")
    assert "Tomas" not in str(ctx) and "Ana" not in str(ctx)


# --- home -------------------------------------------------------------------------------


def test_a_quote_waiting_on_home_says_its_greeters_are_in_the_amount(account, make_trip):
    trip = _trip(account, make_trip)
    _order_greeter(trip.lead)

    [row] = home.home(account)["waiting"]

    assert row["amount"] == Decimal("550.00")
    assert row["note"] == "1 trip and 1 greeter on this quote"
