"""The archive rule: a closed order whose last activity is more than a year old leaves the
pipeline and waits in the Leads list's Archived tab. One rule, on the Lead queryset."""

from datetime import date, datetime, time, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.leads import views
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead, archive_cutoff
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 11)
A_YEAR_AGO = date(2025, 12, 11)


def _lead(status=Lead.Status.LOST, came_in: date = TODAY, at: time = time(12, 0)) -> Lead:
    """A lead that came in on the business's local `came_in` date."""
    lead = LeadFactory(status=status)
    when = datetime.combine(came_in, at, tzinfo=timezone.get_default_timezone())
    Lead.objects.filter(pk=lead.pk).update(created_at=when)
    return lead


def _archived(lead: Lead) -> bool:
    archived = Lead.objects.archived(today=TODAY).filter(pk=lead.pk).exists()
    current = Lead.objects.not_archived(today=TODAY).filter(pk=lead.pk).exists()
    assert archived != current, "archived() and not_archived() must split every lead"
    return archived


def test_the_statuses_that_archive_live_in_one_constant():
    assert set(Lead.ARCHIVE_STATUSES) == {
        Lead.Status.BOOKED,
        Lead.Status.LOST,
        Lead.Status.DUPLICATE,
        Lead.Status.EXPIRED,
    }


def test_the_cutoff_is_one_year_before_today():
    assert archive_cutoff(TODAY) == A_YEAR_AGO
    # No Feb 29 a year before a leap day: the day before stands in.
    assert archive_cutoff(date(2028, 2, 29)) == date(2027, 2, 28)


@pytest.mark.parametrize("status", [Lead.Status.LOST, Lead.Status.BOOKED])
def test_a_closed_order_older_than_a_year_is_archived(status):
    assert _archived(_lead(status, came_in=A_YEAR_AGO - timedelta(days=1)))


@pytest.mark.parametrize("status", [Lead.Status.LOST, Lead.Status.BOOKED])
def test_exactly_one_year_old_is_not_archived(status):
    assert not _archived(_lead(status, came_in=A_YEAR_AGO))


def test_the_boundary_is_the_local_date_not_the_utc_one():
    # 23:30 local on the last archived day is already the next day in UTC.
    assert _archived(_lead(came_in=A_YEAR_AGO - timedelta(days=1), at=time(23, 30)))
    assert not _archived(_lead(came_in=A_YEAR_AGO, at=time(0, 5)))


@pytest.mark.parametrize(
    "status",
    [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED, Lead.Status.DRAFT],
)
def test_an_open_lead_is_never_archived(status):
    assert not _archived(_lead(status, came_in=date(2020, 1, 1)))


def test_an_old_order_with_a_recent_trip_is_not_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=date(2024, 1, 5))
    ReservationFactory(lead=lead, pickup_date=A_YEAR_AGO)
    assert not _archived(lead)


def test_an_old_order_whose_last_trip_is_over_a_year_ago_is_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=date(2024, 1, 5))
    ReservationFactory(lead=lead, pickup_date=A_YEAR_AGO - timedelta(days=1))
    assert _archived(lead)


def test_a_trip_with_no_date_is_ignored():
    lead = _lead(Lead.Status.LOST, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=None)
    assert _archived(lead)


def test_a_recent_order_with_an_old_trip_is_not_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=TODAY - timedelta(days=30))
    ReservationFactory(lead=lead, pickup_date=date(2022, 6, 1))
    assert not _archived(lead)


def test_today_defaults_to_the_business_date():
    old = _lead(came_in=timezone.localdate() - timedelta(days=800))
    new = _lead(came_in=timezone.localdate())
    assert list(Lead.objects.archived()) == [old]
    assert list(Lead.objects.not_archived()) == [new]


def test_came_in_filters_by_the_local_date_both_ends_inclusive():
    before = _lead(came_in=date(2026, 5, 31), at=time(23, 30))
    first = _lead(came_in=date(2026, 6, 1), at=time(0, 5))
    last = _lead(came_in=date(2026, 6, 30), at=time(23, 30))
    after = _lead(came_in=date(2026, 7, 1), at=time(0, 5))
    june = set(Lead.objects.came_in(date(2026, 6, 1), date(2026, 6, 30)))
    assert june == {first, last}
    assert set(Lead.objects.came_in(date(2026, 6, 1), None)) == {first, last, after}
    assert set(Lead.objects.came_in(None, date(2026, 6, 30))) == {before, first, last}
    assert Lead.objects.came_in(None, None).count() == 4


# --- the Leads list's Archived tab ---


def _old(status=Lead.Status.BOOKED, days: int = 500) -> Lead:
    return _lead(status, came_in=timezone.localdate() - timedelta(days=days))


def _tabs(resp) -> dict:
    return {tab["value"]: tab for tab in resp.context["status_tabs"]}


def test_the_archived_tab_lists_exactly_the_archived_orders_newest_first(logged_in_client):
    older, newer = _old(days=900), _old(Lead.Status.LOST, days=500)
    _old(Lead.Status.NEW)  # an open lead never archives
    LeadFactory(status=Lead.Status.BOOKED)
    resp = logged_in_client.get(reverse("lead_list"), {"status": "archived"})
    assert list(resp.context["leads"]) == [newer, older]
    assert _tabs(resp)["archived"]["active"]
    assert _tabs(resp)["archived"]["count"] == 2
    assert 'data-status-tab="archived" aria-current="page"' in resp.content.decode()


def test_the_archived_tab_shows_only_while_something_is_archived(logged_in_client):
    LeadFactory(status=Lead.Status.BOOKED)
    assert "archived" not in _tabs(logged_in_client.get(reverse("lead_list")))
    _old()
    assert "archived" in _tabs(logged_in_client.get(reverse("lead_list")))


def test_an_empty_archive_says_so(logged_in_client):
    resp = logged_in_client.get(reverse("lead_list"), {"status": "archived"})
    assert list(resp.context["leads"]) == []
    assert "Nothing is archived." in resp.content.decode()


def test_the_list_itself_still_shows_archived_orders(logged_in_client):
    """The list is the whole record: an old order stays findable under All and its status."""
    old, recent = _old(), LeadFactory(status=Lead.Status.BOOKED)
    for params in ({}, {"status": "booked"}):
        resp = logged_in_client.get(reverse("lead_list"), params)
        assert set(resp.context["leads"]) == {old, recent}
    assert "data-narrowed" not in resp.content.decode()


def test_the_archived_tab_pages_like_the_rest(logged_in_client, monkeypatch):
    monkeypatch.setattr(views, "LEADS_PAGE_SIZE", 2)
    for _ in range(3):
        _old()
    resp = logged_in_client.get(reverse("lead_list"), {"status": "archived"})
    assert len(resp.context["leads"]) == 2
    assert "status=archived" in resp.context["next_link"]


def test_a_pipeline_columns_link_opens_that_column_in_the_list(logged_in_client):
    """`archive=hide` and the board's date filter make the list match the column."""
    today = timezone.localdate()
    _old()
    month_old = _lead(Lead.Status.BOOKED, came_in=today - timedelta(days=40))
    recent = _lead(Lead.Status.BOOKED, came_in=today)
    url = reverse("lead_list")
    resp = logged_in_client.get(url, {"status": "booked", "archive": "hide"})
    assert set(resp.context["leads"]) == {month_old, recent}
    resp = logged_in_client.get(url, {"status": "booked", "archive": "hide", "range": "30d"})
    assert list(resp.context["leads"]) == [recent]
    html = resp.content.decode()
    assert "data-narrowed" in html and "Last 30 days" in html
    assert resp.context["narrowed_clear_url"] == url + "?status=booked"
    # The tabs and the search form keep the narrowing; Clear drops it.
    assert "range=30d" in _tabs(resp)["lost"]["url"]
    assert '<input type="hidden" name="range" value="30d">' in html
    assert '<input type="hidden" name="archive" value="hide">' in html


def test_the_list_ignores_unusable_dates(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.get(reverse("lead_list"), {"from": "soon", "to": "2026-99-99"})
    assert resp.status_code == 200
    assert list(resp.context["leads"]) == [lead]


def test_engaged_order_has_its_own_tab_between_quoted_and_booked(logged_in_client):
    engaged = LeadFactory(status=Lead.Status.ENGAGED)
    LeadFactory(status=Lead.Status.BOOKED)
    LeadFactory(status=Lead.Status.DRAFT)
    resp = logged_in_client.get(reverse("lead_list"))
    tabs = [(t["value"], t["label"]) for t in resp.context["status_tabs"]]
    assert tabs.index(("engaged", "Awaiting confirmation")) == tabs.index(("quoted", "Quoted")) + 1
    assert tabs.index(("booked", "Booked")) == tabs.index(("engaged", "Awaiting confirmation")) + 1
    assert _tabs(resp)["engaged"]["count"] == 1
    filtered = logged_in_client.get(reverse("lead_list"), {"status": "engaged"})
    assert list(filtered.context["leads"]) == [engaged]
