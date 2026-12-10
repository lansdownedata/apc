"""Affiliate revenue vs paid out (spec 2026-12-09, report 4): per farm-out affiliate, what
the customers were charged for its trips against what we paid it and still owe."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import AffiliatePayable, Charge
from apps.reports import registry
from apps.reports.query import ReportQuery
from apps.reports.ranges import resolve
from apps.reports.tests.test_sales import booked_trip
from apps.reservations.models import Reservation
from apps.vendors import reports
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
YTD = resolve({"preset": "ytd"}, "ytd", TODAY)
P = AffiliatePayable.Status
S = Reservation.TripStatus


def farmed(vendor, *, rate="500.00", payout="300.00", day=date(2026, 5, 1), **payable):
    """A sold trip covered by `vendor`; `payable` fields make its payable."""
    trip = booked_trip(day, rate=rate)
    assignment = AssignmentFactory(
        reservation=trip, vendor=vendor, status=Assignment.Status.CONFIRMED, payout=payout
    )
    if payable:
        AffiliatePayable.objects.create(assignment=assignment, **payable)
    return trip


def _by_name(rows):
    return {r.cells["name"]: r for r in rows}


def test_registered_with_an_owed_only_filter():
    report = registry.get("affiliate-revenue")
    assert report.title == "Affiliate revenue vs paid out"
    assert report.default_preset == "ytd"
    assert report.filters == (("problem", "Owed only"),)
    assert [c.label for c in report.columns if c.visible] == [
        "Affiliate",
        "Trips",
        "Customer charged",
        "Paid out",
        "Still owed",
    ]
    assert {"margin", "margin_pct"} <= {c.key for c in report.columns if not c.visible}
    assert not report.allowed(UserFactory(role=User.Role.AGENT))


def test_paid_and_owed_split_across_payable_stages():
    v = VendorFactory(name="Capital Coaches")
    farmed(v, expected_amount=Decimal("300"), status=P.DRAFT)  # no invoice: expected
    farmed(v, expected_amount=Decimal("300"), invoice_amount=Decimal("320"), status=P.DRAFT)
    farmed(v, expected_amount=Decimal("300"), invoice_amount=Decimal("310"), status=P.APPROVED)
    farmed(v, expected_amount=Decimal("300"), invoice_amount=Decimal("305"), status=P.PAID)
    farmed(v, expected_amount=Decimal("300"), status=P.PAID)  # paid with no invoice amount
    farmed(v, payout="250.00")  # not in review yet: no payable, owes the payout
    (row,) = reports.affiliate_rows(YTD, NOW)
    assert row.cells["affiliate"].startswith("Capital Coaches")
    assert row.cells["trips"] == "6"
    assert row.cells["charged"] == "$3,000.00"
    assert row.cells["paid"] == "$605.00"
    assert row.cells["owed"] == "$1,180.00"
    assert row.cells["margin"] == "$1,215.00"
    assert row.cells["margin_pct"] == "40.5%"
    assert row.problem and "problem" in row.tags
    assert row.status == "$1,180 still owed"
    assert row.url == reverse("vendor_detail", args=[v.pk])


def test_paid_in_full_is_not_a_problem():
    v = VendorFactory(name="Done Limo")
    farmed(v, expected_amount=Decimal("300"), status=P.PAID)
    (row,) = reports.affiliate_rows(YTD, NOW)
    assert not row.problem and row.tags == frozenset({"ok"})
    assert row.status == "Paid in full"


def test_only_confirmed_farm_outs_on_sold_trips_in_range_count():
    v = VendorFactory(name="Capital Coaches")
    farmed(v)
    offered = booked_trip(date(2026, 5, 2))
    AssignmentFactory(reservation=offered, vendor=v, status=Assignment.Status.OFFERED)
    in_house = booked_trip(date(2026, 5, 3))
    AssignmentFactory(reservation=in_house, in_house=True)
    farmed(v, day=date(2025, 5, 1))  # last year: outside
    unsold = booked_trip(date(2026, 5, 4), booked=False)
    AssignmentFactory(reservation=unsold, vendor=v, status=Assignment.Status.CONFIRMED)
    (row,) = reports.affiliate_rows(YTD, NOW)
    assert row.cells["trips"] == "1"


def test_rows_sort_by_charged_and_owed_only_filters():
    big, small = VendorFactory(name="Big Fleet"), VendorFactory(name="Small Fleet")
    farmed(small, rate="200.00", expected_amount=Decimal("100"), status=P.PAID)
    farmed(big, rate="900.00")
    rows = reports.affiliate_rows(YTD, NOW)
    assert [r.cells["name"] for r in rows] == ["Big Fleet", "Small Fleet"]
    report = registry.get("affiliate-revenue")
    owed = ReportQuery.from_params(report, {"show": "problem"}, TODAY).apply(rows)
    assert [r.cells["name"] for r in owed] == ["Big Fleet"]


def test_card_charged_against_paid():
    big, small = VendorFactory(name="Big Fleet"), VendorFactory(name="Small Fleet")
    farmed(big, rate="900.00", payout="600.00")
    farmed(small, rate="200.00", expected_amount=Decimal("100"), status=P.PAID)
    card = reports.affiliate_card(reports.affiliate_rows(YTD, NOW), YTD, NOW)
    assert (card.big, card.big_label) == ("$1,100", "charged on affiliate trips")
    assert (card.stat_value, card.stat_text, card.tone) == (
        "$100",
        "paid out, $600 still owed",
        "warn",
    )
    assert card.next == "Big Fleet · $600 still owed"
    assert [i["label"] for i in card.visual["items"]] == ["Big Fleet", "Small Fleet"]
    assert card.visual["items"][1]["note"] == "paid $100"


def test_card_empty():
    card = reports.affiliate_card([], YTD, NOW)
    assert (card.big, card.stat_value, card.stat_text, card.tone, card.next) == (
        "$0",
        "$0",
        "paid out, nothing owed",
        "ok",
        "",
    )


def test_query_ceiling(django_assert_max_num_queries):
    for _ in range(8):
        farmed(VendorFactory(), expected_amount=Decimal("300"), status=P.APPROVED)
    with django_assert_max_num_queries(6):
        assert len(reports.affiliate_rows(YTD, NOW)) == 8


def test_page_renders(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    resp = client.get(reverse("report_detail", args=["affiliate-revenue"]))
    assert resp.status_code == 200
    assert "Owed only" in resp.content.decode()


def test_a_paid_affiliate_on_a_trip_that_kept_nothing_still_shows():
    """A late cancel the customer got back in full still cost us the affiliate's fee."""
    v = VendorFactory(name="Acme Limo")
    trip = booked_trip(date(2026, 5, 1), trip_status=S.LATE_CANCEL)
    a = AssignmentFactory(
        reservation=trip, vendor=v, status=Assignment.Status.CONFIRMED, payout="100.00"
    )
    AffiliatePayable.objects.create(assignment=a, expected_amount=Decimal("100.00"), status=P.PAID)
    (row,) = reports.affiliate_rows(YTD, NOW)
    assert (row.cells["trips"], row.cells["charged"], row.cells["paid"]) == (
        "1",
        "$0.00",
        "$100.00",
    )
    assert row.cells["margin"] == "−$100.00"
    assert row.cells["margin_pct"] == ""


def test_a_plain_cancellation_owes_the_affiliate_nothing():
    """A cancelled trip still holding a confirmed farm-out (and kept money) is charged
    what was kept, but nothing is owed: processing never makes a payable for it."""
    v = VendorFactory(name="Acme Limo")
    trip = booked_trip(date(2026, 5, 1), trip_status=S.CANCELLED)
    PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
    ChargeFactory(
        plan=trip.lead.payment,
        kind=Charge.Kind.TRIP,
        reservation=trip,
        status=Charge.Status.SUCCEEDED,
        amount=Decimal("60.00"),
    )
    AssignmentFactory(
        reservation=trip, vendor=v, status=Assignment.Status.CONFIRMED, payout="100.00"
    )
    (row,) = reports.affiliate_rows(YTD, NOW)
    assert (row.cells["charged"], row.cells["paid"], row.cells["owed"]) == (
        "$60.00",
        "$0.00",
        "$0.00",
    )


def test_affiliate_names_sort_without_regard_to_case():
    farmed(VendorFactory(name="zeta Cars"), rate="100.00")
    farmed(VendorFactory(name="Alpha Limo"), rate="100.00")
    farmed(VendorFactory(name="beta Coaches"), rate="100.00")
    rows = reports.affiliate_rows(YTD, NOW)
    assert [r.cells["name"] for r in rows] == ["Alpha Limo", "beta Coaches", "zeta Cars"]
    report = registry.get("affiliate-revenue")
    by_name = ReportQuery.from_params(report, {"sort": "affiliate", "desc": "1"}, TODAY)
    assert [r.cells["name"] for r in by_name.apply(rows)] == [
        "zeta Cars",
        "beta Coaches",
        "Alpha Limo",
    ]
