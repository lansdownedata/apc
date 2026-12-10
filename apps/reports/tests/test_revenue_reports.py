"""The sales reports (spec 2026-12-09): Sales to date, Sales by month, Sales by year. Each is
a registered report giving a dashboard card and a full page."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.reports import registry, revenue
from apps.reports.ranges import resolve
from apps.reports.tests.test_sales import booked_trip

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
# 2:14 PM EST on Dec 2.
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
YTD = resolve({"preset": "ytd"}, "ytd", TODAY)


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
