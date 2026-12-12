"""Pipeline kanban: grouping, column values, payment chips, render."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.leads import views
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


def test_columns_group_and_sum(logged_in_client):
    quoted = LeadFactory(status=Lead.Status.QUOTED)
    ReservationFactory(lead=quoted, rate=Decimal("500"))
    LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.get(reverse("pipeline"))
    columns = {c["status"]: c for c in resp.context["columns"]}
    # Duplicate and Expired have no lane (client, 2026-12-12): the list view shows them.
    assert [c["status"] for c in resp.context["columns"]] == ["new", "quoted", "booked", "lost"]
    assert len(columns["quoted"]["leads"]) == 1
    assert columns["quoted"]["value"] == Decimal("500")
    assert len(columns["new"]["leads"]) == 1


def test_payment_chip_states(logged_in_client):
    booked = LeadFactory(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=booked, deposit_status="paid", balance_status="failed")
    resp = logged_in_client.get(reverse("pipeline"))
    assert "Balance failed" in resp.content.decode()


def test_page_renders_cards_and_open_value(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.get(reverse("pipeline"))
    html = resp.content.decode()
    assert "Pipeline" in html
    assert lead.contact.name in html
    assert "Open pipeline" in html


def test_payment_chip_property_states():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    assert lead.payment_chip == ""

    PaymentPlanFactory(lead=lead, deposit_status="paid", balance_status="na")
    lead = Lead.objects.get(pk=lead.pk)
    assert lead.payment_chip == "Deposit paid"

    plan = lead.payment
    plan.balance_status = "paid"
    plan.save(update_fields=["balance_status", "updated_at"])
    lead = Lead.objects.get(pk=lead.pk)
    assert lead.payment_chip == "Paid in full"

    plan.balance_status = "failed"
    plan.save(update_fields=["balance_status", "updated_at"])
    lead = Lead.objects.get(pk=lead.pk)
    assert lead.payment_chip == "Balance failed"


def test_payment_chip_reads_on_account_for_an_invoiced_order():
    """APC-105: an order billed to an account shows that, never a card plan's status."""
    from apps.billing.factories import AccountGroupFactory
    from apps.payments.models import PaymentPlan

    lead = LeadFactory()
    PaymentPlanFactory(lead=lead, deposit_status=PaymentPlan.DepositStatus.PAID)
    lead.billing_group = AccountGroupFactory(account__contact=lead.contact)
    assert lead.payment_chip == "On account"


# --- archive, date filter, column cap (2026-12-11) ---


def _came_in(lead: Lead, day: date) -> Lead:
    """Move `lead` to noon on the business's local `day`."""
    when = datetime.combine(day, time(12, 0), tzinfo=timezone.get_default_timezone())
    Lead.objects.filter(pk=lead.pk).update(created_at=when)
    return lead


def _columns(resp) -> dict:
    return {c["status"]: c for c in resp.context["columns"]}


def test_an_archived_order_is_off_the_board_and_under_the_lists_archived_tab(logged_in_client):
    today = timezone.localdate()
    old = _came_in(LeadFactory(status=Lead.Status.BOOKED), today - timedelta(days=500))
    recent = LeadFactory(status=Lead.Status.BOOKED)
    board = logged_in_client.get(reverse("pipeline"))
    assert _columns(board)["booked"]["leads"] == [recent]
    assert _columns(board)["booked"]["count"] == 1
    archive = logged_in_client.get(reverse("lead_list"), {"status": "archived"})
    assert list(archive.context["leads"]) == [old]


def test_the_archive_line_counts_the_archived_orders_and_links_to_them(logged_in_client):
    today = timezone.localdate()
    for _ in range(2):
        _came_in(LeadFactory(status=Lead.Status.LOST), today - timedelta(days=500))
    _came_in(LeadFactory(status=Lead.Status.NEW), today - timedelta(days=500))  # never archived
    resp = logged_in_client.get(reverse("pipeline"))
    assert resp.context["archived_count"] == 2
    html = resp.content.decode()
    assert "2 older orders are in the archive" in html
    assert f'href="{reverse("lead_list")}?status=archived"' in html


def test_one_archived_order_reads_in_the_singular(logged_in_client):
    _came_in(LeadFactory(status=Lead.Status.LOST), timezone.localdate() - timedelta(days=500))
    html = logged_in_client.get(reverse("pipeline")).content.decode()
    assert "1 older order is in the archive" in html


def test_no_archive_line_when_nothing_is_archived(logged_in_client):
    LeadFactory(status=Lead.Status.LOST)
    html = logged_in_client.get(reverse("pipeline")).content.decode()
    assert "in the archive" not in html


def test_a_date_range_narrows_every_column_and_the_totals(logged_in_client):
    today = timezone.localdate()
    inside, outside = today - timedelta(days=10), today - timedelta(days=60)
    kept = {}
    for status in (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.BOOKED, Lead.Status.LOST):
        kept[status] = _came_in(LeadFactory(status=status), inside)
        ReservationFactory(lead=kept[status], rate=Decimal("100"))
        ReservationFactory(lead=_came_in(LeadFactory(status=status), outside), rate=Decimal("900"))
    resp = logged_in_client.get(
        reverse("pipeline"),
        {"from": (today - timedelta(days=20)).isoformat(), "to": today.isoformat()},
    )
    columns = _columns(resp)
    for status, lead in kept.items():
        assert columns[status]["leads"] == [lead]
        assert columns[status]["count"] == 1
        assert columns[status]["value"] == Decimal("100.00")
    assert resp.context["open_value"] == Decimal("200.00")
    unfiltered = logged_in_client.get(reverse("pipeline"))
    assert unfiltered.context["open_value"] == Decimal("2000.00")


def test_the_quick_filters(logged_in_client):
    today = timezone.localdate()
    days = {
        "today": today,
        "29 days ago": today - timedelta(days=29),
        "30 days ago": today - timedelta(days=30),
        "last year": date(today.year - 1, 12, 31),
    }
    leads = {name: _came_in(LeadFactory(status=Lead.Status.NEW), day) for name, day in days.items()}

    def new(params) -> set:
        shown = _columns(logged_in_client.get(reverse("pipeline"), params))["new"]["leads"]
        return {name for name, lead in leads.items() if lead in shown}

    assert new({}) == set(days)
    assert new({"range": "30d"}) == {
        name for name, day in days.items() if day >= today - timedelta(days=29)
    }
    assert new({"range": "year"}) == {n for n, day in days.items() if day.year == today.year}
    assert new({"range": "month"}) == {
        n for n, day in days.items() if (day.year, day.month) == (today.year, today.month)
    }


def test_the_active_chip_is_marked_and_clear_shows_only_when_filtered(logged_in_client):
    plain = logged_in_client.get(reverse("pipeline"))
    chips = {c["key"]: c for c in plain.context["came_in_chips"]}
    assert [c["label"] for c in plain.context["came_in_chips"]] == [
        "All",
        "This month",
        "Last 30 days",
        "This year",
    ]
    assert chips["all"]["active"] and not chips["month"]["active"]
    assert "data-clear-filter" not in plain.content.decode()

    filtered = logged_in_client.get(reverse("pipeline"), {"range": "month"})
    chips = {c["key"]: c for c in filtered.context["came_in_chips"]}
    assert chips["month"]["active"] and not chips["all"]["active"]
    html = filtered.content.decode()
    assert "data-clear-filter" in html
    assert 'data-range-chip="month" aria-current="page"' in html

    custom = logged_in_client.get(reverse("pipeline"), {"from": "2026-01-01"})
    assert not any(c["active"] for c in custom.context["came_in_chips"])
    assert 'value="2026-01-01"' in custom.content.decode()


@pytest.mark.parametrize(
    "params",
    [
        {"from": "not-a-date"},
        {"to": "2026-13-45"},
        {"from": "2026-06-10", "to": "2026-06-01"},
        {"range": "decade"},
        {"from": "", "to": ""},
        {"from": "0000-00-00", "to": "99999-01-01"},
    ],
)
def test_unusable_dates_are_ignored(logged_in_client, params):
    lead = LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.get(reverse("pipeline"), params)
    assert resp.status_code == 200
    assert _columns(resp)["new"]["leads"] == [lead]
    assert not resp.context["came_in"].active


def test_an_empty_column_says_so_under_a_filter(logged_in_client):
    plain = logged_in_client.get(reverse("pipeline")).content.decode()
    assert "Drop quotes here" in plain
    filtered = logged_in_client.get(reverse("pipeline"), {"range": "month"}).content.decode()
    assert "Nothing came in during these dates" in filtered


def test_a_long_column_shows_the_newest_cards_and_links_to_the_rest(logged_in_client, monkeypatch):
    monkeypatch.setattr(views, "PIPELINE_COLUMN_CARDS", 3)
    today = timezone.localdate()
    leads = []
    for age in range(5):
        lead = _came_in(LeadFactory(status=Lead.Status.QUOTED), today - timedelta(days=age))
        ReservationFactory(lead=lead, rate=Decimal("100"))
        leads.append(lead)
    short = LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.get(reverse("pipeline"), {"range": "30d"})
    columns = _columns(resp)
    assert columns["quoted"]["leads"] == leads[:3]
    assert columns["quoted"]["count"] == 5
    assert columns["quoted"]["value"] == Decimal("500.00")
    assert columns["quoted"]["more_url"] == (
        reverse("pipeline") + "?range=30d&status=quoted&view=list"
    )
    assert columns["new"]["leads"] == [short]
    assert columns["new"]["more_url"] == ""
    html = resp.content.decode()
    assert "Show all 5 in the list" in html
    assert html.count("Show all") == 1


def test_a_refunded_trip_leaves_the_column_value(logged_in_client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(lead=lead, rate=Decimal("100"))
    ReservationFactory(
        lead=lead, rate=Decimal("400"), revenue_status=Reservation.RevenueStatus.REVERSED
    )
    resp = logged_in_client.get(reverse("pipeline"))
    assert _columns(resp)["booked"]["value"] == Decimal("100.00") == lead.quote_total


# --- awaiting confirmation, and the card (client, 2026-12-12) ---


def _held(hours: int, rate: str = "500") -> Lead:
    """An order whose deposit is on hold for another `hours`."""
    from apps.payments.models import Charge, PaymentPlan

    lead = LeadFactory(status=Lead.Status.ENGAGED)
    ReservationFactory(lead=lead, rate=Decimal(rate))
    plan = PaymentPlanFactory(lead=lead, deposit_status=PaymentPlan.DepositStatus.AUTHORIZED)
    Charge.objects.create(
        plan=plan,
        kind=Charge.Kind.DEPOSIT,
        status=Charge.Status.AUTHORIZED,
        amount=Decimal("250"),
        idempotency_key=f"hold-{lead.pk}",
        capture_expires_at=timezone.now() + timedelta(hours=hours),
    )
    return lead


def test_orders_awaiting_confirmation_lead_the_booked_lane_soonest_deadline_first(
    logged_in_client,
):
    soon, later = _held(5), _held(100)
    booked = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(lead=booked, rate=Decimal("300"))
    resp = logged_in_client.get(reverse("pipeline"))
    lane = _columns(resp)["booked"]
    assert lane["leads"] == [soon, later, booked]
    assert lane["count"] == 3
    # Money that is only on hold is never in the Booked figure.
    assert lane["value"] == Decimal("300")
    assert lane["awaiting_value"] == Decimal("1000")
    html = resp.content.decode()
    assert html.count("data-confirm-by") == 2
    assert "Confirm by" in html


def test_a_lane_with_nothing_to_confirm_says_nothing_about_it(logged_in_client):
    LeadFactory(status=Lead.Status.BOOKED)
    html = logged_in_client.get(reverse("pipeline")).content.decode()
    assert "data-awaiting-value" not in html
    assert "data-confirm-by" not in html


@pytest.mark.parametrize("status", [Lead.Status.DUPLICATE, Lead.Status.EXPIRED])
def test_a_status_with_no_lane_is_off_the_board(logged_in_client, status):
    lead = LeadFactory(status=status)
    html = logged_in_client.get(reverse("pipeline")).content.decode()
    assert f'data-card="{lead.pk}"' not in html


def test_a_card_shows_the_contact_the_trip_and_the_number(logged_in_client):
    from apps.contacts.factories import ContactFactory
    from apps.leads.factories import VehicleTypeFactory

    lead = LeadFactory(
        contact=ContactFactory(name="Abbe Murphy", phone="+16308801655", email="abbe@example.com")
    )
    ReservationFactory(
        lead=lead,
        vehicle=VehicleTypeFactory(name="55-Passenger Coach"),
        pickup_date=date(2099, 9, 18),
        pickup_time=time(16, 30),
        dropoff_time=time(16, 57),
    )
    html = logged_in_client.get(reverse("pipeline")).content.decode()
    card = html[html.index(f'data-card="{lead.pk}"') :]
    for text in (
        "Abbe Murphy",
        "(630) 880-1655",
        "abbe@example.com",
        "Sep 18, 2099, 16:30 to 16:57",
        "55-Passenger Coach",
        lead.quote_no,
        "New",
    ):
        assert text in card
