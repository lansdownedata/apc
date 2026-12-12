"""Greeters in the sales reports (spec 2026-12-11, Other flows: Reports): an order-level
greeter is its own sale, dated on its own day; a trip-level greeter is inside its trip's sale,
never a second one."""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.models import AffiliatePayable
from apps.reports import revenue
from apps.reports.ranges import resolve
from apps.reports.sales import one_pass, sale_lines
from apps.reports.tests.test_sales import booked_trip
from apps.reservations.factories import GreeterFactory
from apps.reservations.models import Greeter, Reservation
from apps.vendors import reports as vendor_reports
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

JAN1 = date(2026, 1, 1)
DEC31 = date(2026, 12, 31)
TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
YTD = resolve({"preset": "ytd"}, "ytd", TODAY)
REVERSED = Reservation.RevenueStatus.REVERSED
P = AffiliatePayable.Status


def order_greeter(trip: Reservation, *, day: date | None = None, booked: bool = True, **kw):
    """An order-level greeter on `trip`'s order, frozen at booking like `book_lead` does."""
    greeter = GreeterFactory(
        order_level=True,
        lead=trip.lead,
        service_date=day or trip.pickup_date,
        start_time=time(14, 0),
        timezone="America/Los_Angeles",
        **kw,
    )
    if booked:
        greeter.booked_total = greeter.total
        greeter.save(update_fields=["booked_total"])
    return greeter


def _lines():
    return sale_lines(JAN1, DEC31)


def test_an_order_greeter_is_its_own_sale_on_its_own_day():
    trip = booked_trip(date(2026, 6, 10))
    greeter = order_greeter(trip, day=date(2026, 6, 12), amount=150)
    trip_line, greeter_line = _lines()
    assert (trip_line.trip_id, trip_line.greeter_id, trip_line.amount) == (
        trip.pk,
        None,
        Decimal("200.00"),
    )
    assert (greeter_line.trip_id, greeter_line.greeter_id) == (None, greeter.pk)
    assert (greeter_line.day, greeter_line.amount) == (date(2026, 6, 12), Decimal("150.00"))
    assert (greeter_line.lead_id, greeter_line.customer_key) == (
        trip.lead_id,
        trip_line.customer_key,
    )


def test_a_trip_greeter_stays_inside_its_trip_and_is_never_counted_twice():
    trip = booked_trip(date(2026, 6, 10))
    GreeterFactory(reservation=trip, amount=75)
    trip.refresh_from_db()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    (line,) = _lines()
    assert line.trip_id == trip.pk
    assert line.amount == Decimal("275.00")


def test_a_refunded_greeter_is_no_sale():
    trip = booked_trip()
    order_greeter(trip, revenue_status=REVERSED, cancelled_at=NOW)
    assert [line.trip_id for line in _lines()] == [trip.pk]


def test_a_late_cancelled_greeter_whose_money_was_kept_shows_it():
    trip = booked_trip()
    greeter = order_greeter(trip, amount=120, cancelled_at=NOW)
    assert {line.greeter_id: line.amount for line in _lines() if line.greeter_id} == {
        greeter.pk: Decimal("120.00")
    }


def test_a_greeter_added_after_booking_is_sold_like_a_trip_added_then():
    """A booked order's greeter added later was never frozen (its booked total is 0)."""
    trip = booked_trip()
    greeter = order_greeter(trip, booked=False, amount=90)
    assert [line.greeter_id for line in _lines() if line.greeter_id] == [greeter.pk]


@pytest.mark.parametrize("status", [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED])
def test_a_greeter_on_an_order_that_never_booked_is_no_sale(status):
    trip = booked_trip(status=status, booked=False)
    order_greeter(trip, booked=False)
    assert _lines() == []


def test_a_cancelled_booked_order_counts_its_kept_greeters_as_its_trips_count():
    """The trips' rule: a Lost order that booked counts what it kept, a greeter added after
    booking (booked total 0) too, as a trip added then does."""
    lead = LeadFactory(status=Lead.Status.LOST)
    trip = booked_trip(lead=lead)
    booked = order_greeter(trip, amount=60)
    added_later = order_greeter(trip, booked=False, amount=70)
    order_greeter(trip, amount=80, revenue_status=REVERSED, cancelled_at=NOW)
    assert [line.greeter_id for line in _lines() if line.greeter_id] == [
        booked.pk,
        added_later.pk,
    ]


def test_a_lost_order_that_never_booked_sells_no_greeter():
    lead = LeadFactory(status=Lead.Status.LOST)
    trip = booked_trip(lead=lead, booked=False)
    order_greeter(trip, booked=False)
    assert _lines() == []


def test_a_draft_order_greeter_never_counts():
    trip = booked_trip(status=Lead.Status.DRAFT)
    order_greeter(trip)
    assert [line for line in _lines() if line.greeter_id] == []


def test_a_free_or_undated_greeter_is_no_sale():
    trip = booked_trip()
    order_greeter(trip, amount=0)
    Greeter.objects.filter(pk=order_greeter(trip).pk).update(service_date=None)
    assert [line for line in _lines() if line.greeter_id] == []


def test_the_range_reads_the_greeter_date_not_its_trip_date():
    trip = booked_trip(date(2026, 12, 31))
    greeter = order_greeter(trip, day=date(2027, 1, 1))
    assert [line.greeter_id for line in sale_lines(JAN1, DEC31) if line.greeter_id] == []
    lines = sale_lines(date(2027, 1, 1), date(2027, 1, 31))
    assert [line.greeter_id for line in lines] == [greeter.pk]


def test_one_pass_slices_greeters_in_date_order(django_assert_num_queries):
    a = booked_trip(date(2026, 3, 1))
    g = order_greeter(a, day=date(2026, 3, 2))
    b = booked_trip(date(2026, 3, 5))
    with one_pass():
        # The trips, then the order greeters: one read each for every range.
        with django_assert_num_queries(2):
            lines = sale_lines(JAN1, DEC31)
        assert [(x.trip_id, x.greeter_id) for x in lines] == [
            (a.pk, None),
            (None, g.pk),
            (b.pk, None),
        ]
        with django_assert_num_queries(0):
            (only,) = sale_lines(date(2026, 3, 2), date(2026, 3, 2))
    assert only.greeter_id == g.pk


# --- the three sales reports ---


def _customer(name: str):
    return ContactFactory(company=CompanyFactory(name=name))


def test_sales_to_date_counts_greeter_money_but_not_as_a_trip():
    trip = booked_trip(date(2026, 3, 1), contact=_customer("Acme Events"), rate="300.00")
    order_greeter(trip, amount=100)
    (row,) = revenue.sales_rows(YTD, NOW)
    assert row.cells["customer"] == "Acme Events"
    assert row.cells["trips"] == "1"
    assert row.cells["revenue"] == "$400.00"
    # Per trip is the trips' own money: the greeter's is not spread over them.
    assert row.cells["per_trip"] == "$300.00"
    card = revenue.sales_card([row], YTD, NOW)
    assert card.big == "$400"
    assert card.big_label == "revenue from 1 trip"
    assert card.stat_value == "$300"


def test_greeter_money_alone_is_not_called_no_trips():
    trip = booked_trip(date(2025, 12, 31))
    order_greeter(trip, day=date(2026, 1, 1), amount=100)
    card = revenue.sales_card(revenue.sales_rows(YTD, NOW), YTD, NOW)
    assert card.visual["empty"] == "Nothing sold in these dates."
    assert card.stat_value == "$0"


def test_a_customer_with_only_a_greeter_in_the_dates_has_no_per_trip_figure():
    trip = booked_trip(date(2025, 12, 31), contact=_customer("Acme Events"))
    order_greeter(trip, day=date(2026, 1, 1), amount=100)
    (row,) = revenue.sales_rows(YTD, NOW)
    assert (row.cells["trips"], row.cells["revenue"], row.cells["per_trip"]) == (
        "0",
        "$100.00",
        "",
    )


def test_sales_by_month_and_year_count_greeter_money_not_trips():
    trip = booked_trip(date(2026, 3, 30), rate="300.00")
    order_greeter(trip, day=date(2026, 4, 2), amount=100)
    months = {r.sort["month"]: r for r in revenue.month_rows(YTD, NOW)}
    assert (months[3].cells["sales"], months[3].cells["trips"]) == ("$300.00", "1")
    assert (months[4].cells["sales"], months[4].cells["trips"]) == ("$100.00", "0")
    years = {r.sort["year"]: r for r in revenue.year_rows(YTD, NOW)}
    assert (years[2026].cells["sales"], years[2026].cells["trips"]) == ("$400.00", "1")
    assert years[2026].cells["per_trip"] == "$300.00"


def test_the_export_carries_the_greeter_money(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    today = timezone.localdate()
    trip = booked_trip(today, contact=_customer("Acme Events"), rate="250.00")
    order_greeter(trip, amount=50)
    export = client.get(
        reverse("report_export", args=["sales-to-date"]), {"format": "csv", "preset": "ytd"}
    )
    lines = export.content.decode("utf-8-sig").splitlines()
    assert lines[1] == "Acme Events,1,$300.00,100%,$250.00"


# --- Affiliate revenue vs paid out ---


def _greeter_by(vendor, *, pay="40.00", amount=150, payable: dict | None = None, **kw):
    trip = booked_trip(date(2026, 5, 1))
    greeter = order_greeter(trip, amount=amount, vendor=vendor, pay_amount=Decimal(pay), **kw)
    if payable is not None:
        AffiliatePayable.objects.create(greeter=greeter, **payable)
    return greeter


def test_an_order_greeter_counts_for_the_vendor_it_is_paid_to():
    v = VendorFactory(name="Meet & Greet Co")
    _greeter_by(v, payable={"expected_amount": Decimal("40.00"), "status": P.PAID})
    _greeter_by(
        v,
        payable={
            "expected_amount": Decimal("40.00"),
            "invoice_amount": Decimal("45.00"),
            "status": P.APPROVED,
        },
    )
    _greeter_by(v, pay="35.00")  # its day is not done: no payable, owes its pay
    (row,) = vendor_reports.affiliate_rows(YTD, NOW)
    assert row.cells["name"] == "Meet & Greet Co"
    assert row.cells["trips"] == "0"
    assert row.cells["charged"] == "$450.00"
    assert row.cells["paid"] == "$40.00"
    assert row.cells["owed"] == "$80.00"
    assert row.cells["margin"] == "$330.00"
    assert row.pickup_date == date(2026, 5, 1)


def test_a_refunded_or_unpaid_greeter_is_left_out_of_the_affiliate_report():
    v = VendorFactory()
    _greeter_by(v, revenue_status=REVERSED, cancelled_at=NOW)
    trip = booked_trip(date(2026, 5, 1))
    order_greeter(trip)  # nobody is paid for it
    assert vendor_reports.affiliate_rows(YTD, NOW) == []


def _farmed_with_greeter(vendor, *, pay="40.00", payable: dict | None = None, payout="300.00"):
    """A sold trip covered by `vendor` (no payable yet) whose own greeter is paid `pay`."""
    from apps.dispatch.factories import AssignmentFactory
    from apps.dispatch.models import Assignment

    trip = booked_trip(date(2026, 5, 1), rate="500.00")
    greeter = GreeterFactory(reservation=trip, amount=75, pay_amount=Decimal(pay))
    trip.refresh_from_db()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    assignment = AssignmentFactory(
        reservation=trip, vendor=vendor, status=Assignment.Status.CONFIRMED, payout=payout
    )
    if payable is not None:
        AffiliatePayable.objects.create(
            greeter=greeter, **{"expected_amount": Decimal(pay), **payable}
        )
    return Assignment.objects.select_related("reservation").get(pk=assignment.pk)


def test_a_trip_greeters_paid_bill_is_part_of_the_trips_cost():
    v = VendorFactory(name="Capital Coaches")
    _farmed_with_greeter(v, payable={"invoice_amount": Decimal("45.00"), "status": P.PAID})
    (row,) = vendor_reports.affiliate_rows(YTD, NOW)
    assert row.cells["trips"] == "1"
    assert row.cells["charged"] == "$575.00"
    assert row.cells["paid"] == "$45.00"
    assert row.cells["owed"] == "$300.00"
    assert row.cells["margin"] == "$230.00"


def test_an_unbilled_trip_greeter_owes_its_pay_on_the_covering_affiliates_row():
    v = VendorFactory(name="Capital Coaches")
    _farmed_with_greeter(v, pay="40.00")
    (row,) = vendor_reports.affiliate_rows(YTD, NOW)
    assert (row.cells["paid"], row.cells["owed"]) == ("$0.00", "$340.00")


def test_the_margin_is_the_assignments_margin():
    v = VendorFactory()
    a = _farmed_with_greeter(v, pay="40.00")
    b = _farmed_with_greeter(v, pay="25.00", payout="280.00")
    (row,) = vendor_reports.affiliate_rows(YTD, NOW)
    expected = a.margin + b.margin
    assert expected == Decimal("505.00")  # (575 − 300 − 40) + (575 − 280 − 25)
    assert row.cells["margin"] == f"${expected:,.2f}"


def test_trip_greeters_cost_no_query_per_trip(django_assert_max_num_queries):
    for _ in range(6):
        _farmed_with_greeter(VendorFactory(), payable={"status": P.APPROVED})
    with django_assert_max_num_queries(5):
        assert len(vendor_reports.affiliate_rows(YTD, NOW)) == 6


def test_the_sales_and_affiliate_descriptions_name_greeters():
    from apps.reports import registry

    for key in ("sales-to-date", "sales-by-month", "sales-by-year"):
        assert "greeter" in registry.get(key).description
    affiliate = registry.get("affiliate-revenue").description
    assert "for the trip, its greeter included" in affiliate
