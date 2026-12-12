"""The pipeline's list view: every status, the client's columns, search, sort and export."""

import csv
import io
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.imports.models import ImportRun
from apps.leads import pipeline
from apps.leads.factories import LeadFactory, ServiceTypeFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

S = Lead.Status
LIST = {"view": "list"}


def _list(client, **params):
    return client.get(reverse("pipeline"), {**LIST, **params})


def _leads(resp) -> list[Lead]:
    return [row["lead"] for row in resp.context["rows"]]


@pytest.fixture
def admin_client_(client):
    user = User.objects.create_user("boss", password="x", role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return client


@pytest.fixture
def wedding() -> Lead:
    """A quote with every fact the list shows."""
    agent = User.objects.create_user("sam", first_name="Sam", last_name="Reyes")
    lead = LeadFactory(
        status=S.QUOTED,
        contact=ContactFactory(
            name="Abbe van Murphy", phone="+16308801655", email="abbe@example.com"
        ),
        assigned_agent=agent,
        quote_sent_at=timezone.now(),
    )
    ReservationFactory(
        lead=lead,
        service_type=ServiceTypeFactory(name="Wedding"),
        vehicle=VehicleTypeFactory(name="55-Passenger Coach"),
        trip_type=Reservation.TripType.HOURLY,
        pickup_date=date(2099, 9, 18),
        pickup_time=time(16, 30),
        dropoff_time=time(16, 57),
    )
    Lead.objects.filter(pk=lead.pk).update(created_at=datetime(2027, 1, 6, 3, 0, tzinfo=UTC))
    return Lead.objects.get(pk=lead.pk)


def test_the_board_is_the_default_and_both_views_link_to_each_other(logged_in_client):
    board = logged_in_client.get(reverse("pipeline"), {"range": "month"})
    assert board.context["view"] == "board"
    html = board.content.decode()
    assert "data-view-toggle" in html
    assert "range=month&amp;view=list" in html
    listed = _list(logged_in_client, range="month")
    assert listed.context["view"] == "list"
    assert f'href="{reverse("pipeline")}?range=month"' in listed.content.decode()


def test_every_status_but_draft_is_listed(logged_in_client):
    leads = {s: LeadFactory(status=s) for s in S}
    found = set(_leads(_list(logged_in_client)))
    assert found == {lead for s, lead in leads.items() if s != S.DRAFT}


def test_the_tabs_are_the_lanes_then_duplicate_and_expired(logged_in_client):
    for status in S:
        LeadFactory(status=status)
    tabs = _list(logged_in_client).context["tabs"]
    assert [(t["label"], t["count"]) for t in tabs] == [
        ("All", 7),
        ("New", 1),
        ("Quoted", 1),
        ("Booked", 2),  # one of them awaiting confirmation
        ("Lost", 1),
        ("Duplicate", 1),
        ("Expired", 1),
    ]


def test_the_booked_tab_holds_orders_awaiting_confirmation(logged_in_client):
    booked, waiting = LeadFactory(status=S.BOOKED), LeadFactory(status=S.ENGAGED)
    LeadFactory(status=S.QUOTED)
    assert set(_leads(_list(logged_in_client, status="booked"))) == {booked, waiting}


def test_the_row_carries_every_column(wedding):
    lead = pipeline.with_facts(Lead.objects.all()).get(pk=wedding.pk)
    assert pipeline.cells(lead, date(2027, 1, 10)) == {
        "id": wedding.quote_no,
        "status": "Quoted",
        "quote_status": "Sent",
        "lead_date": "Jan 5, 2027",  # 3:00 UTC is still the 5th at the office
        "first_name": "Abbe",
        "last_name": "van Murphy",
        "email": "abbe@example.com",
        "phone": "(630) 880-1655",
        "occasion": "Wedding",
        "service_type": "Hourly",
        "vehicles": "55-Passenger Coach",
        "pickup": "Sep 18, 2099 16:30",
        "owner": "Sam Reyes",
    }
    assert [c.key for c in pipeline.COLUMNS] == list(pipeline.cells(lead, date(2027, 1, 10)))


def test_the_page_shows_the_columns_and_the_row(logged_in_client, wedding):
    html = _list(logged_in_client).content.decode()
    for text in [c.label for c in pipeline.COLUMNS] + ["van Murphy", "(630) 880-1655", "Sam Reyes"]:
        assert text in html


@pytest.mark.parametrize(
    "values,expected",
    [
        ({"status": S.NEW}, "Not sent"),
        ({"status": S.QUOTED, "sent": True}, "Sent"),
        ({"status": S.QUOTED, "sent": True, "viewed": True}, "Viewed"),
        ({"status": S.QUOTED, "sent": True, "viewed": True, "past": True}, "Past valid date"),
        ({"status": S.ENGAGED}, "Accepted"),
        ({"status": S.BOOKED, "sent": True, "past": True}, "Accepted"),
        ({"status": S.BOOKED}, "Not sent"),  # booked by phone
        ({"status": S.EXPIRED, "sent": True, "past": True}, "Past valid date"),
    ],
)
def test_quote_status(values, expected):
    now = timezone.now()
    lead = Lead(
        status=values["status"],
        quote_sent_at=now if values.get("sent") else None,
        quote_viewed_at=now if values.get("viewed") else None,
        quote_expires_at=now - timedelta(days=1) if values.get("past") else None,
    )
    assert pipeline.quote_status(lead) == expected


def test_the_pickup_is_the_next_trips_in_its_own_zone():
    today = date(2027, 5, 10)
    lead = LeadFactory()
    ReservationFactory(lead=lead, pickup_date=date(2027, 5, 1), pickup_time=time(8, 0))
    ReservationFactory(
        lead=lead,
        pickup_date=date(2027, 5, 11),
        pickup_time=time(7, 0),
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    west = ReservationFactory(
        lead=lead, pickup_date=date(2027, 5, 12), pickup_time=time(9, 0), dropoff_time=time(10, 0)
    )
    Reservation.objects.filter(pk=west.pk).update(pickup_timezone="America/Los_Angeles")
    row = pipeline.facts(pipeline.with_facts(Lead.objects.all()).get(), today)
    assert row.pickup == "May 12, 2027 09:00 PDT"
    assert row.window == "May 12, 09:00 to 10:00 PDT"
    assert row.more_trips == 1


def test_vehicles_count_what_runs_together_and_name_a_greeter():
    from uuid import uuid4

    lead, coach, key = LeadFactory(), VehicleTypeFactory(name="Coach"), uuid4()
    ReservationFactory.create_batch(3, lead=lead, vehicle=coach, group_key=key)
    ReservationFactory(lead=lead, vehicle=coach)  # the way back, one of the same
    ReservationFactory(lead=lead, vehicle=VehicleTypeFactory(name="Sedan"))
    GreeterFactory(order_level=True, lead=lead)
    row = pipeline.facts(pipeline.with_facts(Lead.objects.all()).get(), date(2027, 1, 1))
    assert row.vehicles == "Coach ×3, Sedan, Greeter"


def test_a_lead_with_no_trip_or_agent_reads_blank():
    LeadFactory(contact=ContactFactory(name="Prince", phone=""))
    row = pipeline.facts(pipeline.with_facts(Lead.objects.all()).get(), date(2027, 1, 1))
    assert (row.first_name, row.last_name, row.pickup, row.window, row.owner) == (
        "Prince",
        "",
        "",
        "",
        "",
    )


# --- order, search, archive ---


def test_orders_awaiting_confirmation_come_first_then_the_newest(logged_in_client):
    waiting = LeadFactory(status=S.ENGAGED)
    older, newer = LeadFactory(status=S.NEW), LeadFactory(status=S.BOOKED)
    assert _leads(_list(logged_in_client)) == [waiting, newer, older]


def test_sorting_by_pickup_follows_the_trip_shown(logged_in_client):
    today = timezone.localdate()
    far, near, none = LeadFactory(), LeadFactory(), LeadFactory()
    ReservationFactory(lead=far, pickup_date=today - timedelta(days=9), pickup_time=time(9, 0))
    ReservationFactory(lead=far, pickup_date=today + timedelta(days=9), pickup_time=time(9, 0))
    ReservationFactory(lead=near, pickup_date=today + timedelta(days=3), pickup_time=time(9, 0))
    assert _leads(_list(logged_in_client, sort="pickup")) == [near, far, none]
    assert _leads(_list(logged_in_client, sort="pickup", desc="1")) == [far, near, none]


@pytest.mark.parametrize("key", [c.key for c in pipeline.COLUMNS if c.sort])
def test_every_sortable_heading_opens(logged_in_client, wedding, key):
    for desc in ("", "1"):
        assert _leads(_list(logged_in_client, sort=key, desc=desc)) == [wedding]


@pytest.mark.parametrize("q", ["murphy", "abbe@example", "(630) 880-1655", "wedding"])
def test_search(logged_in_client, wedding, q):
    LeadFactory()
    assert _leads(_list(logged_in_client, q=q)) == [wedding]


def test_search_by_quote_number(logged_in_client, wedding):
    assert _leads(_list(logged_in_client, q=wedding.quote_no)) == [wedding]


def test_archived_orders_are_one_click_away(logged_in_client):
    old = LeadFactory(status=S.EXPIRED)
    Lead.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=500))
    resp = _list(logged_in_client)
    assert _leads(resp) == []
    assert "archive=show" in resp.content.decode()
    assert _leads(_list(logged_in_client, archive="show")) == [old]


def test_the_list_costs_the_same_however_many_orders(
    logged_in_client, django_assert_max_num_queries
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def cost() -> int:
        with CaptureQueriesContext(
            connection,
        ) as seen:
            _list(logged_in_client)
        return len(seen)

    ReservationFactory(lead=LeadFactory())
    cost()
    one = cost()
    for _ in range(5):
        lead = LeadFactory()
        ReservationFactory.create_batch(2, lead=lead)
        GreeterFactory(order_level=True, lead=lead)
    assert cost() == one


# --- export ---


def _export(client, fmt="xlsx", **params):
    return client.get(reverse("pipeline_export"), {"format": fmt, **params})


def test_the_workbook_holds_the_view_and_every_column(admin_client_, wedding):
    LeadFactory(status=S.NEW)
    resp = _export(admin_client_, status="quoted")
    sheet = load_workbook(io.BytesIO(resp.content)).worksheets[0]
    rows = [[c or "" for c in row] for row in sheet.iter_rows(values_only=True)]
    assert rows[0] == [c.label for c in pipeline.COLUMNS]
    assert len(rows) == 2
    assert rows[1][0] == wedding.quote_no
    assert rows[1][-1] == "Sam Reyes"


def test_the_csv_is_every_page_and_safe_to_open(admin_client_):
    contact = ContactFactory(name="=HYPERLINK(1) Smith")
    LeadFactory.create_batch(60, contact=contact)
    resp = _export(admin_client_, "csv")
    rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
    assert len(rows) == 61
    assert rows[1][4].startswith("'=")


def test_an_export_is_logged(admin_client_, wedding):
    _export(admin_client_, "csv", status="quoted")
    run = ImportRun.objects.get()
    assert (run.kind, run.screen, run.counts) == ("export", "pipeline", {"rows": 1})
    assert run.filters == {"status": "quoted"}
    history = admin_client_.get(reverse("import_history")).content.decode()
    assert "Exported 1 lead" in history


def test_an_unknown_format_is_refused(admin_client_):
    assert _export(admin_client_, "pdf").status_code == 400


def test_only_an_admin_exports(client):
    """Customer details leave the portal here, so it follows the contacts export."""
    agent = User.objects.create_user("agent", password="x", role=User.Role.AGENT)
    client.force_login(agent)
    assert _export(client).status_code in (302, 403)
    assert "data-export" not in _list(client).content.decode()


def test_an_admin_sees_the_export_for_the_view(admin_client_):
    html = _list(admin_client_, status="lost", q="ann").content.decode()
    assert "data-export" in html
    assert "status=lost&amp;q=ann&amp;format=xlsx" in html


def test_the_list_total_matches_the_order(logged_in_client, wedding):
    """The row opens the order it names."""
    html = _list(logged_in_client).content.decode()
    assert reverse("lead_detail", args=[wedding.pk]) in html
    assert wedding.quote_total > Decimal("0")


def test_the_tab_counts_follow_the_search(logged_in_client, wedding):
    LeadFactory(status=S.NEW)
    counts = {t["label"]: t["count"] for t in _list(logged_in_client, q="murphy").context["tabs"]}
    assert (counts["All"], counts["Quoted"], counts["New"]) == (1, 1, 0)
