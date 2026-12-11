"""The Leads list, the pipeline and the open-pipeline figure must not cost a query per
order: after the LimoAnywhere history backfill there are thousands of them."""

import itertools
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.leads.factories import LeadFactory, ServiceTypeFactory
from apps.leads.models import Lead
from apps.leads.views import LEADS_PAGE_SIZE
from apps.reservations.factories import ReservationFactory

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


def test_open_pipeline_value_is_one_query_for_the_orders_and_one_for_their_trips(
    django_assert_max_num_queries,
):
    for status in (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.BOOKED):
        for _ in range(4):
            _order(status=status)
    with django_assert_max_num_queries(2):
        value = Lead.objects.open_pipeline_value()
    assert value == Decimal("800.00")
