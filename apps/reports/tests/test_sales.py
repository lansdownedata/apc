"""The sales selector (spec 2026-12-09, Design): booked trips, each the figure staff see on
the order, bucketed by the trip's own local pickup date."""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.customers.receipts import customer_total
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge
from apps.reports.sales import change, change_text, sale_lines
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation, TripReview

pytestmark = pytest.mark.django_db

S = Reservation.TripStatus
JAN1 = date(2026, 1, 1)
DEC31 = date(2026, 12, 31)


def booked_trip(
    day: date = date(2026, 6, 10),
    *,
    status: str = Lead.Status.BOOKED,
    rate: str = "200.00",
    lead: Lead | None = None,
    contact=None,
    trip_status: str = S.DONE,
    booked: bool = True,
    clock: time = time(9, 0),
    zone: str = "America/New_York",
) -> Reservation:
    """A trip on an order in `status`; `booked` freezes its booked total like booking does."""
    lead = lead or LeadFactory(status=status, contact=contact or ContactFactory())
    trip = ReservationFactory(
        lead=lead,
        rate=Decimal(rate),
        hours=1,
        min_hours=0,
        pickup_date=day,
        pickup_time=clock,
        pickup_timezone=zone,
        trip_status=trip_status,
    )
    if booked:
        trip.booked_total = trip.line_total
        trip.save(update_fields=["booked_total"])
    return trip


def _amounts(start: date = JAN1, end: date = DEC31) -> dict[int, Decimal]:
    return {line.trip_id: line.amount for line in sale_lines(start, end)}


def test_a_booked_trip_counts_its_total_on_its_pickup_date():
    trip = booked_trip()
    (line,) = sale_lines(JAN1, DEC31)
    assert (line.trip_id, line.lead_id, line.day, line.amount) == (
        trip.pk,
        trip.lead_id,
        date(2026, 6, 10),
        Decimal("200.00"),
    )


@pytest.mark.parametrize(
    "status", [Lead.Status.DRAFT, Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED]
)
def test_orders_that_never_booked_do_not_count(status):
    booked_trip(status=status, booked=False)
    assert sale_lines(JAN1, DEC31) == []


def test_a_draft_never_counts_even_with_a_booked_total():
    booked_trip(status=Lead.Status.DRAFT)
    assert sale_lines(JAN1, DEC31) == []


def test_a_lost_order_that_never_booked_does_not_count():
    booked_trip(status=Lead.Status.LOST, booked=False)
    assert sale_lines(JAN1, DEC31) == []


def test_a_finished_trip_on_an_order_cancelled_later_still_counts():
    """A booked order is lost only by cancelling it; the trip that ran was still sold."""
    done = booked_trip(status=Lead.Status.LOST, trip_status=S.DONE)
    assert _amounts() == {done.pk: Decimal("200.00")}


def test_a_reversed_trip_does_not_count():
    trip = booked_trip()
    trip.revenue_status = Reservation.RevenueStatus.REVERSED
    trip.save(update_fields=["revenue_status"])
    assert sale_lines(JAN1, DEC31) == []


def test_a_cancellation_that_kept_money_counts_what_the_order_shows():
    """Cancelled by a status change (drawer, GNet, driver link) with a trip charge kept:
    the order page shows that money, so the reports do too."""
    trip = booked_trip(trip_status=S.CANCELLED)
    PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
    ChargeFactory(
        plan=trip.lead.payment,
        kind=Charge.Kind.TRIP,
        reservation=trip,
        status=Charge.Status.SUCCEEDED,
        amount=Decimal("60.00"),
    )
    assert _amounts() == {trip.pk: Decimal("60.00")}
    assert customer_total(trip) == Decimal("60.00")


def test_a_cancellation_that_kept_nothing_counts_nothing():
    trip = booked_trip(trip_status=S.CANCELLED)
    PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
    ChargeFactory(plan=trip.lead.payment, status=Charge.Status.SUCCEEDED, amount=Decimal("100.00"))
    assert sale_lines(JAN1, DEC31) == []


def test_an_unprocessed_late_cancel_counts_what_was_kept():
    trip = booked_trip(trip_status=S.LATE_CANCEL)
    PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
    ChargeFactory(plan=trip.lead.payment, status=Charge.Status.SUCCEEDED, amount=Decimal("100.00"))
    assert _amounts() == {trip.pk: Decimal("100.00")}


def test_a_late_cancel_with_nothing_kept_is_not_a_sale():
    booked_trip(trip_status=S.LATE_CANCEL)
    assert sale_lines(JAN1, DEC31) == []


def test_a_processed_late_cancel_counts_its_settled_price():
    trip = booked_trip(trip_status=S.LATE_CANCEL, rate="80.00")
    TripReview.objects.create(reservation=trip, processed_at=datetime(2026, 6, 11, tzinfo=UTC))
    assert _amounts() == {trip.pk: Decimal("80.00")}


def test_a_no_show_counts_its_price():
    trip = booked_trip(trip_status=S.NO_SHOW)
    assert _amounts() == {trip.pk: Decimal("200.00")}


def test_post_trip_overtime_counts():
    trip = booked_trip()
    trip.overtime_hours = Decimal("1")
    trip.save(update_fields=["overtime_hours"])
    trip.refresh_from_db()
    assert trip.line_total > trip.booked_total
    assert _amounts() == {trip.pk: trip.line_total}


def test_a_trip_added_after_booking_counts_its_price():
    """Booking freezes 0.00 on a trip added later; what it sells for is its total."""
    trip = booked_trip()
    trip.booked_total = Decimal("0.00")
    trip.save(update_fields=["booked_total"])
    assert _amounts() == {trip.pk: Decimal("200.00")}


def test_late_evening_dec_31_stays_in_its_own_year():
    """11:30 PM on Dec 31 in Los Angeles is Jan 1 in UTC; the trip belongs to Dec 31."""
    trip = booked_trip(date(2025, 12, 31), clock=time(23, 30), zone="America/Los_Angeles")
    assert [line.trip_id for line in sale_lines(date(2025, 12, 31), date(2025, 12, 31))] == [
        trip.pk
    ]
    assert sale_lines(date(2026, 1, 1), date(2026, 1, 1)) == []


def test_range_is_inclusive_and_undated_trips_never_count():
    inside = booked_trip(date(2026, 3, 1))
    booked_trip(date(2026, 3, 2))
    booked_trip(None)
    assert list(_amounts(date(2026, 2, 1), date(2026, 3, 1))) == [inside.pk]


def test_customer_is_the_company_else_the_contact():
    company = CompanyFactory(name="Acme Events")
    a = booked_trip(contact=ContactFactory(company=company))
    b = booked_trip(contact=ContactFactory(company=company))
    solo = ContactFactory(company=None, name="Dana Reyes")
    c = booked_trip(contact=solo)
    lines = {line.trip_id: line for line in sale_lines(JAN1, DEC31)}
    assert lines[a.pk].customer_key == lines[b.pk].customer_key == f"company-{company.pk}"
    assert lines[a.pk].customer == "Acme Events"
    assert lines[a.pk].customer_url == reverse("company_detail", args=[company.pk])
    assert lines[c.pk].customer_key == f"contact-{solo.pk}"
    assert lines[c.pk].customer == solo.name
    assert lines[c.pk].customer_url == reverse("contact_detail", args=[solo.pk])


def test_query_count_does_not_grow_with_trips(django_assert_max_num_queries):
    def make(n: int) -> None:
        for _ in range(n):
            trip = booked_trip(trip_status=S.LATE_CANCEL)
            PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
            ChargeFactory(
                plan=trip.lead.payment, status=Charge.Status.SUCCEEDED, amount=Decimal("50.00")
            )
            booked_trip(contact=ContactFactory(company=CompanyFactory()))

    make(3)
    # The sales, then the kept money (`kept_amounts`: five reads, the orders' own greeters
    # among them), then the order-level greeters sold, however many trips.
    with django_assert_max_num_queries(7):
        assert len(sale_lines(JAN1, DEC31)) == 6
    make(9)
    with django_assert_max_num_queries(7):
        assert len(sale_lines(JAN1, DEC31)) == 24


def test_change_is_a_percent_and_none_without_a_prior():
    assert change(Decimal("150"), Decimal("100")) == Decimal("50.0")
    assert change(Decimal("92"), Decimal("100")) == Decimal("-8.0")
    assert change(Decimal("1"), Decimal("3")) == Decimal("-66.7")
    assert change(Decimal("100"), Decimal("0")) is None
    assert change(Decimal("0"), Decimal("0")) is None


def test_change_text():
    assert change_text(Decimal("150"), Decimal("100")) == "+50%"
    assert change_text(Decimal("112.5"), Decimal("100")) == "+12.5%"
    assert change_text(Decimal("92"), Decimal("100")) == "−8%"
    assert change_text(Decimal("100"), Decimal("100")) == "0%"
    assert change_text(Decimal("100"), Decimal("0")) == "New"
    assert change_text(Decimal("0"), Decimal("0")) == ""


def test_one_pass_reads_the_sales_once_for_every_range(django_assert_num_queries):
    from apps.reports.sales import one_pass

    a = booked_trip(date(2024, 3, 1))
    b = booked_trip(date(2026, 3, 1))
    c = booked_trip(date(2026, 12, 31))
    with one_pass():
        # The trips, then the order-level greeters.
        with django_assert_num_queries(2):
            assert [x.trip_id for x in sale_lines(JAN1, DEC31)] == [b.pk, c.pk]
        with django_assert_num_queries(0):
            assert [x.trip_id for x in sale_lines(date(2024, 1, 1), date(2024, 12, 31))] == [a.pk]
            assert [x.trip_id for x in sale_lines(date(2026, 12, 31), date(2026, 12, 31))] == [c.pk]
            assert sale_lines(date(2025, 1, 1), date(2025, 12, 31)) == []
    with django_assert_num_queries(2):
        sale_lines(JAN1, DEC31)  # outside the pass, each call reads again
