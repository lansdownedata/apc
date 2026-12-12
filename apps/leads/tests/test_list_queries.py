"""The Leads list, the pipeline and the open-pipeline figure must not cost a query per
order: after the LimoAnywhere history backfill there are thousands of them."""

import itertools
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.leads import came_in, views
from apps.leads.factories import LeadFactory, ServiceTypeFactory
from apps.leads.models import Lead
from apps.leads.views import LEADS_PAGE_SIZE
from apps.reservations.factories import GreeterFactory, ReservationFactory

pytestmark = pytest.mark.django_db


_names = itertools.count()


def _order(status=Lead.Status.QUOTED, rate=Decimal("100.00")) -> Lead:
    # Numbered names: a page's worth of Faker company names can collide on the unique index.
    company = CompanyFactory(name=f"Company {next(_names)}")
    lead = LeadFactory(status=status, contact=ContactFactory(company=company))
    ReservationFactory(
        lead=lead, rate=rate, hours=1, min_hours=0, service_type=ServiceTypeFactory()
    )
    return lead


def _queries(client, url: str) -> int:
    with CaptureQueriesContext(connection) as ctx:
        assert client.get(url).status_code == 200
    return len(ctx)


@pytest.mark.parametrize("name", ["lead_list", "pipeline"])
def test_the_page_costs_the_same_for_three_orders_as_for_twelve(logged_in_client, name):
    for _ in range(3):
        _order()
    url = reverse(name)
    _queries(logged_in_client, url)  # warm the per-process caches (config singletons)
    few = _queries(logged_in_client, url)
    for _ in range(9):
        _order()
    assert _queries(logged_in_client, url) == few


def test_the_leads_list_shows_one_page_of_orders(logged_in_client):
    for _ in range(LEADS_PAGE_SIZE + 3):
        _order()
    first = logged_in_client.get(reverse("lead_list"))
    assert len(first.context["leads"]) == LEADS_PAGE_SIZE
    assert first.context["page_obj"].paginator.count == LEADS_PAGE_SIZE + 3
    second = logged_in_client.get(reverse("lead_list"), {"page": 2})
    assert len(second.context["leads"]) == 3


def test_the_page_links_keep_the_filters(logged_in_client):
    for _ in range(LEADS_PAGE_SIZE + 1):
        _order()
    resp = logged_in_client.get(reverse("lead_list"), {"status": "quoted"})
    assert resp.context["page_obj"].has_next()
    link = resp.context["next_link"]
    assert "status=quoted" in link and "page=2" in link
    assert link.replace("&", "&amp;") in resp.content.decode()
    back = logged_in_client.get(reverse("lead_list"), {"status": "quoted", "page": 2})
    assert "status=quoted" in back.context["previous_link"]


def test_a_status_tab_starts_again_at_page_one(logged_in_client):
    for _ in range(LEADS_PAGE_SIZE + 1):
        _order()
    resp = logged_in_client.get(reverse("lead_list"), {"page": 2})
    assert all("page=" not in tab["url"] for tab in resp.context["status_tabs"])


def test_open_pipeline_value_is_one_query_each_for_the_orders_their_trips_and_greeters(
    django_assert_max_num_queries,
):
    for status in (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.BOOKED):
        for _ in range(4):
            _order(status=status)
    with django_assert_max_num_queries(3):
        value = Lead.objects.open_pipeline_value()
    assert value == Decimal("800.00")


def _backdate(lead: Lead, days: int) -> Lead:
    Lead.objects.filter(pk=lead.pk).update(created_at=timezone.now() - timedelta(days=days))
    return lead


def _fill_the_board() -> None:
    for status in (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.BOOKED, Lead.Status.LOST):
        for _ in range(6):  # past the column cap the tests set
            _order(status=status)
        _backdate(_order(status=status), days=500)  # archived when closed


@pytest.mark.parametrize(("params", "quoted_count"), [({}, 21), ({"range": "30d"}, 18)])
def test_the_pipeline_board_is_seven_queries_however_full(
    django_assert_num_queries, monkeypatch, params, quoted_count
):
    """The counts, the trips and greeters behind the values, the cards, the cards' trips and
    greeters, the archive."""
    monkeypatch.setattr(views, "PIPELINE_COLUMN_CARDS", 4)
    for _ in range(3):
        _fill_the_board()
        with django_assert_num_queries(7):
            board = views._pipeline_board(came_in.resolve(params, timezone.localdate()))
    quoted = next(c for c in board["columns"] if c["status"] == "quoted")
    assert (len(quoted["leads"]), quoted["count"]) == (4, quoted_count)
    assert quoted["value"] == Decimal("100.00") * quoted_count
    assert board["archived_count"] == 6


def test_the_pipeline_page_costs_the_same_however_full_its_columns_are(
    logged_in_client, monkeypatch
):
    monkeypatch.setattr(views, "PIPELINE_COLUMN_CARDS", 4)
    _fill_the_board()
    url = reverse("pipeline")
    _queries(logged_in_client, url)  # warm the per-process caches (config singletons)
    few = _queries(logged_in_client, url)
    _fill_the_board()
    assert _queries(logged_in_client, url) == few
    assert _queries(logged_in_client, url + "?range=30d") == few


def test_the_archived_tab_costs_the_same_for_three_orders_as_for_twelve(logged_in_client):
    for _ in range(3):
        _backdate(_order(status=Lead.Status.BOOKED), days=500)
    url = reverse("lead_list") + "?status=archived"
    _queries(logged_in_client, url)
    few = _queries(logged_in_client, url)
    for _ in range(9):
        _backdate(_order(status=Lead.Status.BOOKED), days=500)
    assert _queries(logged_in_client, url) == few


@pytest.mark.parametrize("name", ["lead_list", "pipeline", "orders_list", "dashboard"])
def test_order_level_greeters_cost_no_query_per_order(logged_in_client, name):
    """The same three orders cost the same with and without a greeter on each: the lists
    prefetch the order-level greeters instead of asking per row."""
    orders = [_order(status=Lead.Status.BOOKED) for _ in range(3)]
    url = reverse(name)
    _queries(logged_in_client, url)  # warm the per-process caches (config singletons)
    without = _queries(logged_in_client, url)
    for lead in orders:
        GreeterFactory(order_level=True, lead=lead, amount=Decimal("40"))
    assert _queries(logged_in_client, url) == without
    for _ in range(3):  # and more orders carrying greeters still cost nothing more
        GreeterFactory(order_level=True, lead=_order(status=Lead.Status.BOOKED), amount=1)
    assert _queries(logged_in_client, url) == without


def test_the_pipeline_columns_and_open_value_include_order_greeters():
    quoted = _order(status=Lead.Status.QUOTED)
    GreeterFactory(order_level=True, lead=quoted, amount=Decimal("40"))
    GreeterFactory(order_level=True, lead=quoted, amount=Decimal("500"), revenue_status="reversed")
    board = views._pipeline_board(came_in.resolve({}, timezone.localdate()))
    column = next(c for c in board["columns"] if c["status"] == "quoted")
    assert column["value"] == Decimal("140.00")
    assert board["open_value"] == Decimal("140.00")
    assert Lead.objects.open_pipeline_value() == Decimal("140.00")
