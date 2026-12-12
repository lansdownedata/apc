"""The sales reports (spec 2026-12-09): Sales to date, Sales by month, Sales by year. Each is
a registered report giving a dashboard card and a full page."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import AffiliatePayable, Charge
from apps.reports import dashboard, registry, revenue
from apps.reports.ranges import resolve, year_range
from apps.reports.tests.test_sales import booked_trip
from apps.reservations.models import Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
# 2:14 PM EST on Dec 2.
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
YTD = resolve({"preset": "ytd"}, "ytd", TODAY)
S = Reservation.TripStatus
P = AffiliatePayable.Status
# The whole Reports dashboard, eight cards, however many trips: the four operational
# cards' own queries plus one read of the sales and one of the affiliate payables, the
# order-level greeters sold (once for the sales cards, once for the affiliates' pay), and
# the Billing badge's greeter read.
DASHBOARD_CEILING = 29


@pytest.fixture
def admin(client):
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return user


def _customer(name: str):
    return ContactFactory(company=CompanyFactory(name=name))


# --- Sales to date ---


def test_sales_to_date_is_registered_for_admins_only():
    report = registry.get("sales-to-date")
    assert report.title == "Sales to date"
    assert report.default_preset == "ytd"
    assert [c.key for c in report.columns if c.visible] == ["customer", "trips", "revenue", "share"]
    assert not report.allowed(UserFactory(role=User.Role.AGENT))


def test_sales_rows_are_customers_by_revenue_with_their_share():
    acme, dana = _customer("Acme Events"), ContactFactory(company=None, name="Dana Reyes")
    booked_trip(date(2026, 3, 1), contact=acme, rate="300.00")
    booked_trip(date(2026, 4, 1), contact=acme, rate="300.00")
    booked_trip(date(2026, 5, 1), contact=dana, rate="400.00")
    booked_trip(date(2025, 5, 1), contact=dana, rate="999.00")  # last year: outside
    rows = revenue.sales_rows(YTD, NOW)
    assert [r.cells["customer"] for r in rows] == ["Acme Events", "Dana Reyes"]
    first = rows[0]
    assert (first.cells["trips"], first.cells["revenue"], first.cells["share"]) == (
        "2",
        "$600.00",
        "60%",
    )
    assert first.cells["per_trip"] == "$300.00"
    assert first.sort["revenue"] == Decimal("600.00")
    assert first.url == reverse("company_detail", args=[acme.company_id])
    assert rows[1].cells["share"] == "40%"


def test_sales_card_leads_with_revenue_then_per_trip_and_the_year_before():
    acme = _customer("Acme Events")
    booked_trip(date(2026, 3, 1), contact=acme, rate="300.00")
    booked_trip(date(2026, 11, 30), contact=acme, rate="100.00")
    booked_trip(date(2025, 3, 1), contact=acme, rate="200.00")  # same span last year
    booked_trip(date(2025, 12, 20), contact=acme, rate="900.00")  # after Dec 2 last year
    card = revenue.sales_card(revenue.sales_rows(YTD, NOW), YTD, NOW)
    assert (card.big, card.big_label) == ("$400", "revenue from 2 trips")
    assert (card.stat_value, card.stat_text) == ("$200", "per trip")
    assert (card.trend, card.trend_label, card.trend_tone) == (
        "+100%",
        "vs same dates last year",
        "ok",
    )
    assert card.visual["kind"] == "ranked"
    assert card.visual["items"][0]["label"] == "Acme Events"
    assert card.visual["items"][0]["note"] == "2 trips · 100%"
    assert card.rows == []


def test_sales_card_with_nothing_last_year_reads_new():
    booked_trip(date(2026, 3, 1))
    card = revenue.sales_card(revenue.sales_rows(YTD, NOW), YTD, NOW)
    assert card.trend == "New"


def test_sales_card_empty():
    card = revenue.sales_card([], YTD, NOW)
    assert (card.big, card.big_label, card.stat_value, card.trend) == (
        "$0",
        "revenue from 0 trips",
        "$0",
        "",
    )
    assert card.visual["items"] == []


def test_all_time_has_no_trend():
    booked_trip(date(2026, 3, 1))
    everything = resolve({"preset": "all"}, "ytd", TODAY)
    card = revenue.sales_card(revenue.sales_rows(everything, NOW), everything, NOW)
    assert card.trend == ""


def test_sales_rows_query_ceiling(django_assert_max_num_queries):
    for n in range(10):
        booked_trip(date(2026, 3, 1 + n), contact=_customer(f"Customer {n}"))
    with django_assert_max_num_queries(5):
        assert len(revenue.sales_rows(YTD, NOW)) == 10


def test_sales_page_and_export(client, admin):
    today = timezone.localdate()
    booked_trip(today, contact=_customer("Acme Events"), rate="250.00")
    resp = client.get(reverse("report_detail", args=["sales-to-date"]))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Acme Events" in body and "$250.00" in body
    assert "Problems first" not in body
    export = client.get(
        reverse("report_export", args=["sales-to-date"]), {"format": "csv", "preset": "ytd"}
    )
    lines = export.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "Customer,Trips,Revenue,Share,Revenue per trip"
    assert lines[1] == "Acme Events,1,$250.00,100%,$250.00"


# --- Sales by month ---


def test_sales_by_month_is_a_year_report():
    report = registry.get("sales-by-month")
    assert (report.dates, report.default_preset) == ("year", "ytd")
    assert [c.label for c in report.columns if c.visible] == [
        "Month",
        "Sales",
        "Year before",
        "Change",
    ]


def test_month_rows_put_each_trip_in_its_local_month_beside_the_year_before():
    booked_trip(date(2026, 1, 31), rate="300.00")
    booked_trip(date(2026, 3, 5), rate="100.00")
    booked_trip(date(2026, 3, 6), rate="50.00")
    booked_trip(date(2025, 3, 9), rate="100.00")
    booked_trip(date(2024, 3, 9), rate="777.00")  # two years back: not on this page
    rows = revenue.month_rows(year_range(2026), NOW)
    assert [r.cells["month"] for r in rows][:3] == ["January 2026", "February 2026", "March 2026"]
    assert len(rows) == 12
    march = rows[2]
    assert (march.cells["sales"], march.cells["prior"], march.cells["change"]) == (
        "$150.00",
        "$100.00",
        "+50%",
    )
    assert (march.cells["trips"], march.cells["prior_trips"]) == ("2", "1")
    assert rows[0].cells["change"] == "New"
    assert rows[1].cells["change"] == ""
    assert rows[2].url == (
        reverse("report_detail", args=["sales-to-date"]) + "?start=2026-03-01&end=2026-03-31"
    )


def test_month_rows_follow_the_range_year():
    booked_trip(date(2025, 7, 4), rate="120.00")
    rows = revenue.month_rows(year_range(2025), NOW)
    assert rows[6].cells["month"] == "July 2025"
    assert rows[6].cells["sales"] == "$120.00"


def test_a_year_with_no_trips_is_empty():
    assert revenue.month_rows(year_range(2019), NOW) == []
    card = revenue.month_card([], year_range(2019), NOW)
    assert card.big == "$0"
    assert len(card.visual["groups"]) == 12


def test_month_card_this_month_so_far_against_the_same_days_last_year():
    booked_trip(date(2026, 12, 1), rate="300.00")
    booked_trip(date(2026, 12, 20), rate="500.00")  # booked, still to come
    booked_trip(date(2025, 12, 1), rate="200.00")
    booked_trip(date(2025, 12, 5), rate="999.00")  # after Dec 2 last year
    booked_trip(date(2026, 6, 1), rate="1000.00")
    rng = resolve({"preset": "ytd"}, "ytd", TODAY)
    card = revenue.month_card(revenue.month_rows(rng, NOW), rng, NOW)
    assert (card.big, card.big_label) == ("$300", "sales so far in December")
    assert (card.trend, card.trend_label, card.trend_tone) == (
        "+50%",
        "vs same days last year",
        "ok",
    )
    assert (card.stat_value, card.stat_text) == ("$1,800", "on the books for 2026")
    assert card.visual["series"] == ("2026", "2025")
    december = card.visual["groups"][11]
    assert (december["label"], december["a"], december["b"]) == (
        "Dec",
        Decimal("800.00"),
        Decimal("1199.00"),
    )


def test_month_card_for_a_past_year_compares_whole_years():
    booked_trip(date(2024, 5, 1), rate="100.00")
    booked_trip(date(2023, 5, 1), rate="200.00")
    rng = year_range(2024)
    card = revenue.month_card(revenue.month_rows(rng, NOW), rng, NOW)
    assert (card.big, card.big_label, card.trend, card.trend_label, card.trend_tone) == (
        "$100",
        "sales in 2024",
        "−50%",
        "vs 2023",
        "danger",
    )


def test_month_rows_query_ceiling(django_assert_max_num_queries):
    for n in range(12):
        booked_trip(date(2026, n + 1, 3))
        booked_trip(date(2025, n + 1, 3))
    with django_assert_max_num_queries(5):
        assert len(revenue.month_rows(year_range(2026), NOW)) == 12


def test_month_page_steps_years(client, admin):
    resp = client.get(reverse("report_detail", args=["sales-by-month"]), {"year": "2019"})
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "Nothing here." in body
    assert 'aria-label="Previous year, 2018"' in body
    assert '<table class="sr-only">' in body


# --- Sales by year ---

ALL = resolve({"preset": "all"}, "all", TODAY)


def test_sales_by_year_reads_no_dates():
    report = registry.get("sales-by-year")
    assert (report.dates, report.default_preset) == ("none", "all")
    assert [c.label for c in report.columns if c.visible] == ["Year", "Sales", "Trips", "Change"]


def test_year_rows_newest_first_with_gap_years_and_change():
    booked_trip(date(2023, 6, 1), rate="100.00")
    booked_trip(date(2025, 6, 1), rate="200.00")
    booked_trip(date(2026, 2, 1), rate="300.00")
    booked_trip(date(2026, 12, 31), rate="100.00")
    rows = revenue.year_rows(ALL, NOW)
    assert [r.cells["year"] for r in rows] == ["2026", "2025", "2024", "2023"]
    assert [r.cells["sales"] for r in rows] == ["$400.00", "$200.00", "$0.00", "$100.00"]
    assert [r.cells["change"] for r in rows] == ["+100%", "New", "−100%", "New"]
    assert rows[0].cells["trips"] == "2"
    assert rows[0].url == (
        reverse("report_detail", args=["sales-to-date"]) + "?start=2026-01-01&end=2026-12-31"
    )


def test_year_rows_run_to_a_future_year_already_booked():
    booked_trip(date(2027, 3, 1))
    assert [r.cells["year"] for r in revenue.year_rows(ALL, NOW)] == ["2027", "2026"]


def test_a_stray_far_future_year_adds_one_row_not_a_run_of_zeros():
    """A mistyped 2099 pickup shows as its own year, never 2027 to 2098 at $0."""
    booked_trip(date(2025, 3, 1))
    booked_trip(date(2099, 3, 1))
    assert [r.cells["year"] for r in revenue.year_rows(ALL, NOW)] == ["2099", "2026", "2025"]


def test_year_rows_empty():
    assert revenue.year_rows(ALL, NOW) == []
    card = revenue.year_card([], ALL, NOW)
    assert (card.big, card.trend) == ("$0", "")
    assert card.visual["bars"] == [{"label": "2026", "value": Decimal("0.00"), "current": True}]


def test_year_card_this_year_to_date_against_last_year_to_the_same_day():
    booked_trip(date(2026, 3, 1), rate="300.00")
    booked_trip(date(2026, 12, 20), rate="500.00")  # booked, still to come
    booked_trip(date(2025, 3, 1), rate="400.00")
    booked_trip(date(2025, 12, 20), rate="999.00")  # after Dec 2 last year
    card = revenue.year_card(revenue.year_rows(ALL, NOW), ALL, NOW)
    assert (card.big, card.big_label) == ("$300", "sales so far this year")
    assert (card.trend, card.trend_label, card.trend_tone) == (
        "−25%",
        "vs same day last year",
        "danger",
    )
    assert (card.stat_value, card.stat_text) == ("$800", "on the books for 2026")
    assert [(b["label"], b["value"], b["current"]) for b in card.visual["bars"]] == [
        ("2025", Decimal("1399.00"), False),
        ("2026", Decimal("800.00"), True),
    ]


def test_year_card_shows_the_last_eight_years():
    for year in range(2015, 2027):
        booked_trip(date(year, 5, 1))
    card = revenue.year_card(revenue.year_rows(ALL, NOW), ALL, NOW)
    assert [b["label"] for b in card.visual["bars"]] == [str(y) for y in range(2019, 2027)]


def test_year_rows_query_ceiling(django_assert_max_num_queries):
    for year in range(2018, 2027):
        booked_trip(date(year, 5, 1))
        booked_trip(date(year, 6, 1))
    with django_assert_max_num_queries(5):
        assert len(revenue.year_rows(ALL, NOW)) == 9


def test_year_page_has_no_date_control(client, admin):
    booked_trip(timezone.localdate(), rate="250.00")
    resp = client.get(reverse("report_detail", args=["sales-by-year"]))
    body = resp.content.decode()
    assert resp.status_code == 200
    assert 'data-picker="range"' not in body and "Previous year" not in body
    assert "$250.00" in body


def test_percent_uses_the_true_minus_sign_like_change_text():
    assert revenue.percent(Decimal("-12.5")) == "−12.5%"
    assert revenue.percent(Decimal("40.0")) == "40%"


def test_month_card_is_labelled_with_its_year(client, admin):
    body = client.get(reverse("reports_dashboard")).content.decode()
    year = timezone.localdate().year
    label = 'class="text-[12.5px] font-medium text-muted num">'
    assert f'<span data-part="year" {label}{year}</span>' in body
    assert "Year to date</span>" not in body


# --- scale: one read of the sales per page (review of APC-145) ---


def _history(trips: int = 300) -> None:
    """`trips` sold trips over five years for twelve customers: every seventh a late
    cancel that kept part of its deposit, every third farmed out, half of those paid."""
    customers = [_customer(f"Customer {n}") for n in range(6)] + [
        ContactFactory(company=None) for _ in range(6)
    ]
    vendors = [VendorFactory() for _ in range(4)]
    for i in range(trips):
        late = i % 7 == 0
        day = date(2022 + i % 5, 1 + i % 12, 1 + i % 28)
        trip = booked_trip(
            day, contact=customers[i % 12], trip_status=S.LATE_CANCEL if late else S.DONE
        )
        if late:
            PaymentPlanFactory(lead=trip.lead, quote_total=Decimal("200.00"))
            ChargeFactory(
                plan=trip.lead.payment, status=Charge.Status.SUCCEEDED, amount=Decimal("80")
            )
        if i % 3 == 0:
            a = AssignmentFactory(
                reservation=trip,
                vendor=vendors[i % 4],
                status=Assignment.Status.CONFIRMED,
                payout="120.00",
            )
            if i % 2:
                AffiliatePayable.objects.create(
                    assignment=a, expected_amount=Decimal("120.00"), status=P.PAID
                )


def _dashboard_queries(client) -> int:
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get(reverse("reports_dashboard"))
    assert resp.status_code == 200
    return len(ctx.captured_queries)


def test_full_dashboard_query_ceiling_over_five_years_of_history(client, admin):
    client.get(reverse("reports_dashboard"))  # creates the dispatch alert settings row
    empty = _dashboard_queries(client)
    _history()
    full = _dashboard_queries(client)
    assert full <= DASHBOARD_CEILING
    # The kept-money lookups (the allocation reads the orders' own greeters too), once,
    # however many trips, and the open-pipeline figure's order greeters, once.
    assert full - empty <= 8


def test_one_read_gives_the_same_cards_as_reading_per_card(client, admin):
    _history(60)
    now = timezone.now()
    cards = {c["report"].key: c["card"] for c in dashboard.cards_for(admin, now)}
    for key in ("sales-to-date", "sales-by-month", "sales-by-year", "affiliate-revenue"):
        report = registry.get(key)
        rng = resolve({}, report.default_preset, timezone.localdate(now), report.presets)
        alone = report.card(report.rows(rng, now), rng, now)
        assert (cards[key].big, cards[key].stat_value, cards[key].trend) == (
            alone.big,
            alone.stat_value,
            alone.trend,
        )
        assert cards[key].visual == alone.visual
