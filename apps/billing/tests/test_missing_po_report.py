"""Missing PO report (spec 2026-12-02 §8.3): booked orders on a PO-required group with no
PO, split into trips already done (money stuck) and upcoming ones."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.billing import reports
from apps.billing.factories import AccountGroupFactory, BillingAccountFactory, InvoiceLineFactory
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reports import registry
from apps.reports.ranges import resolve
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation, TripReview

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
RANGE = resolve({"preset": "p30n60"}, "p30n60", TODAY)
Status = Reservation.TripStatus


def _group(**kw):
    kw.setdefault("po_required", True)
    return AccountGroupFactory(**kw)


def _order(*trips, group=None, po="", status=Lead.Status.BOOKED, **lead_kw):
    """`trips` = (days from today, rate, trip_status) triples."""
    lead = LeadFactory(
        status=status,
        billing_group=group or _group(),
        po_number=po,
        contact=ContactFactory(),
        **lead_kw,
    )
    made = []
    for days, rate, trip_status in trips:
        made.append(
            TransferReservationFactory(
                lead=lead,
                rate=Decimal(rate),
                pickup_date=TODAY + timedelta(days=days),
                trip_status=trip_status,
            )
        )
    lead.made = made
    return lead


def _rows():
    return reports.missing_po_rows(RANGE, NOW)


def test_no_show_counts_as_done_and_is_a_problem():
    lead = _order((-3, "500", Status.NO_SHOW))
    (row,) = _rows()
    assert row.id == str(lead.pk)
    assert row.status == "Done, can't invoice"
    assert row.problem and row.tone == "danger" and row.overdue
    assert row.tags == frozenset({"problem"})
    assert row.sort["amount"] == Decimal("500.00")


def test_processed_review_counts_as_done_for_any_status():
    lead = _order((-1, "300", Status.ASSIGNED))
    TripReview.objects.create(reservation=lead.made[0], processed_at=NOW)
    (row,) = _rows()
    assert row.status == "Done, can't invoice"


def test_unprocessed_review_does_not_count_as_done():
    lead = _order((5, "300", Status.ASSIGNED))
    TripReview.objects.create(reservation=lead.made[0])
    (row,) = _rows()
    assert row.status == "Upcoming" and not row.problem and row.tone == "quiet"
    assert row.tags == frozenset({"ok"})


def test_cancelled_trip_is_ignored_everywhere():
    lead = _order((-4, "900", Status.CANCELLED), (6, "250", Status.ASSIGNED))
    (row,) = _rows()
    assert row.status == "Upcoming"
    assert row.pickup_date == TODAY + timedelta(days=6)
    assert row.sort["amount"] == Decimal("250.00")
    assert row.cells["trips"] == "1 trip: 0 done, 1 upcoming"
    assert row.cells["order_total"] == "$250.00"
    assert row.id == str(lead.pk)


def test_all_cancelled_order_is_not_listed():
    _order((3, "900", Status.CANCELLED))
    assert _rows() == []


def test_excluded_orders():
    _order((5, "100", Status.ASSIGNED), po="PO-1")
    _order((5, "100", Status.ASSIGNED), group=_group(po_required=False))
    _order((5, "100", Status.ASSIGNED), status=Lead.Status.QUOTED)
    _order((5, "100", Status.ASSIGNED), status=Lead.Status.LOST)
    LeadFactory(status=Lead.Status.BOOKED, billing_group=None)
    assert _rows() == []


def test_range_uses_earliest_live_trip():
    _order((-400, "100", Status.CANCELLED), (10, "100", Status.ASSIGNED))
    _order((200, "100", Status.ASSIGNED))
    assert len(_rows()) == 1


def test_done_amount_is_only_trips_not_on_an_invoice():
    lead = _order((-9, "700", Status.DONE), (-8, "300", Status.DONE), (4, "999", Status.ASSIGNED))
    InvoiceLineFactory(reservation=lead.made[0])
    (row,) = _rows()
    assert row.sort["amount"] == Decimal("300.00")
    assert row.cells["order"].endswith("· $300.00")
    assert row.cells["trips"] == "3 trips: 2 done, 1 upcoming"


def test_done_amount_matches_the_invoice_line_gratuity_included_reversed_dropped():
    lead = _order((-9, "500", Status.DONE), (-8, "300", Status.DONE))
    tipped, reversed_trip = lead.made
    tipped.gratuity_pct = Decimal("20")
    tipped.save()
    reversed_trip.revenue_status = Reservation.RevenueStatus.REVERSED
    reversed_trip.save()
    (row,) = _rows()
    assert tipped.line_total == Decimal("600.00")
    assert row.sort["amount"] == Decimal("600.00")
    assert row.cells["order"].endswith("· $600.00")


def test_fully_invoiced_done_order_still_lists_at_zero():
    lead = _order((-9, "700", Status.DONE))
    InvoiceLineFactory(reservation=lead.made[0])
    (row,) = _rows()
    assert row.status == "Done, can't invoice"
    assert row.sort["amount"] == Decimal("0")


def test_upcoming_amount_is_the_order_total():
    _order((5, "400", Status.ASSIGNED), (6, "600", Status.ASSIGNED))
    (row,) = _rows()
    assert row.sort["amount"] == Decimal("1000.00")


def test_cells_and_detail():
    account = BillingAccountFactory(name="Ridgeline", terms="net_45")
    group = _group(account=account, name="Accounts Payable", invoice_email="ap@ridge.test")
    lead = _order((5, "400", Status.ASSIGNED), group=group)
    (row,) = _rows()
    assert row.cells["order"].startswith(f"{lead.quote_no} · ")
    assert row.cells["order"].endswith("$400.00")
    assert row.cells["group"] == "Ridgeline · Accounts Payable · Net 45"
    assert row.cells["invoice_email"] == "ap@ridge.test"
    assert row.cells["contact"] == lead.contact.name
    assert row.cells["email"] == (lead.contact.email or "")
    assert row.url == reverse("order_detail", args=[lead.pk])


def test_group_cell_drops_empty_parts():
    account = BillingAccountFactory(name="Ridgeline", terms="net_30")
    _order((5, "100", Status.ASSIGNED), group=_group(account=account, name=""))
    assert _rows()[0].cells["group"] == "Ridgeline · Net 30"


def test_card_with_no_rows_has_no_next():
    assert reports.missing_po_card([], RANGE, NOW).next == ""


def test_group_terms_override_the_account():
    account = BillingAccountFactory(name="A", terms="net_30")
    group = _group(account=account, name="G", terms="due_on_receipt")
    _order((5, "100", Status.ASSIGNED), group=group)
    assert _rows()[0].cells["group"] == "A · G · Due on receipt"


def test_default_order_overdue_then_problems_then_pickup():
    upcoming_soon = _order((2, "100", Status.ASSIGNED))
    done_later = _order((-1, "100", Status.DONE))
    done_earlier = _order((-5, "100", Status.DONE))
    ids = [r.id for r in _rows()]
    assert ids == [str(done_earlier.pk), str(done_later.pk), str(upcoming_soon.pk)]


def test_query_count_does_not_grow_with_orders():
    def make(n):
        for i in range(n):
            lead = _order((-2 - i, "100", Status.DONE), (4 + i, "100", Status.ASSIGNED))
            TripReview.objects.create(reservation=lead.made[1], processed_at=None)

    make(2)
    with CaptureQueriesContext(connection) as few:
        assert len(_rows()) == 2
    make(4)
    with CaptureQueriesContext(connection) as many:
        assert len(_rows()) == 6
    assert len(many.captured_queries) == len(few.captured_queries)


# --- card ---


def test_card_split_matches_the_mockup():
    _order((-10, "2000", Status.DONE), (-9, "1480", Status.DONE))
    _order((10, "3000", Status.ASSIGNED))
    _order((12, "2770", Status.ASSIGNED))
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    assert card.big == "$3,480"
    assert card.big_label == "can't be invoiced"
    assert card.visual == {
        "kind": "split",
        "a": {"label": "Trips done", "amount": Decimal("3480.00"), "orders": 1},
        "b": {"label": "Upcoming", "amount": Decimal("5770.00"), "orders": 2},
    }
    assert card.tone == "danger"


def test_card_stat_days_since_the_oldest_finished_trip():
    _order((-12, "100", Status.DONE), (-30, "100", Status.DONE))
    _order((-5, "100", Status.DONE))
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    assert card.stat_value == "30 days"
    assert card.stat_text == "since the oldest finished trip, still no PO"


def test_card_stat_singular_day():
    _order((-1, "100", Status.DONE))
    assert reports.missing_po_card(_rows(), RANGE, NOW).stat_value == "1 day"


def test_card_next_is_the_first_row_in_default_order():
    _order((3, "100", Status.ASSIGNED))
    lead = _order((-2, "100", Status.DONE))
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    customer = lead.contact.company.name if lead.contact.company else lead.contact.name
    assert card.next == f"{lead.quote_no} · {customer} · Nov 30 · Done, can't invoice"


def test_card_next_names_an_upcoming_order_when_nothing_is_done():
    lead = _order((3, "100", Status.ASSIGNED))
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    customer = lead.contact.company.name if lead.contact.company else lead.contact.name
    assert card.next == f"{lead.quote_no} · {customer} · Dec 5 · Upcoming"


def test_card_stat_when_done_trips_have_no_pickup_date():
    lead = _order((5, "100", Status.ASSIGNED), (6, "100", Status.DONE))
    Reservation.objects.filter(pk=lead.made[1].pk).update(pickup_date=None)
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    assert card.stat_value == "1"
    assert card.stat_text == "finished order still without a PO"
    assert card.tone == "danger"
    _order((-3, "100", Status.DONE))
    two = [r for r in _rows() if r.problem]
    assert len(two) == 2


def test_card_with_nothing_done():
    _order((3, "100", Status.ASSIGNED))
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    assert card.big == "$0"
    assert card.stat_value == "None"
    assert card.stat_text == "of the finished trips are waiting on a PO"
    assert card.tone == "ok"
    assert card.visual["a"]["orders"] == 0
    assert card.visual["b"]["orders"] == 1


def test_card_rows_are_top_three():
    for i in range(5):
        _order((-1 - i, "100", Status.DONE))
    assert len(reports.missing_po_card(_rows(), RANGE, NOW).rows) == 3


def test_registered():
    report = registry.get("missing-po")
    assert report.title == "Missing PO"
    assert report.group == "Billing"
    assert report.question == "Which account orders can't be invoiced yet?"
    assert report.default_preset == "p30n60"
    assert report.filters == (("problem", "Trips done"), ("ok", "Upcoming"))
    assert sum(c.visible for c in report.columns) == 4
    assert "—" not in report.description


# --- order-level greeters (spec 2026-12-11): each its own row, never inside a trip ---


def _greeter(lead, days, *, amount=150, **kw):
    from apps.reservations.factories import GreeterFactory

    return GreeterFactory(
        order_level=True,
        lead=lead,
        amount=amount,
        service_date=TODAY + timedelta(days=days),
        start_time=time(14, 0),
        timezone="America/Los_Angeles",
        **kw,
    )


def _by_id(rows):
    return {r.id: r for r in rows}


def test_an_order_greeter_is_its_own_row_beside_the_order():
    lead = _order((5, "400", Status.ASSIGNED))
    greeter = _greeter(lead, 6)
    rows = _by_id(_rows())
    order, own = rows[str(lead.pk)], rows[f"greeter-{greeter.pk}"]
    # The trip row keeps to the trips; the order total is the whole order on both.
    assert order.sort["amount"] == Decimal("400.00")
    assert order.cells["order_total"] == own.cells["order_total"] == "$550.00"
    assert own.cells["order"] == f"{lead.quote_no} · {lead.contact.name} · $150.00"
    assert own.cells["trips"] == "Greeter · Ana Diaz"
    assert own.cells["pickup"] == "Dec 8, 14:00 PST"
    assert own.cells["group"] == order.cells["group"]
    assert own.cells["invoice_email"] == order.cells["invoice_email"]
    assert (own.status, own.problem, own.tags) == ("Upcoming", False, frozenset({"ok"}))
    assert own.sort["amount"] == Decimal("150.00")
    assert own.pickup_date == TODAY + timedelta(days=6)
    assert own.url == reverse("order_detail", args=[lead.pk])


def test_a_greeter_whose_day_has_passed_is_money_stuck():
    lead = _order((-3, "400", Status.DONE))
    greeter = _greeter(lead, -2, first_name="", last_name="")
    own = _by_id(_rows())[f"greeter-{greeter.pk}"]
    assert (own.status, own.problem, own.overdue) == ("Done, can't invoice", True, True)
    assert own.sort["amount"] == Decimal("150.00")
    assert own.sort["done_first"] == TODAY - timedelta(days=2)
    assert own.cells["trips"] == "Greeter"


def test_an_invoiced_greeter_lists_at_zero_like_an_invoiced_trip():
    lead = _order((-3, "400", Status.DONE))
    greeter = _greeter(lead, -2)
    InvoiceLineFactory(reservation=None, greeter=greeter)
    own = _by_id(_rows())[f"greeter-{greeter.pk}"]
    assert own.problem and own.sort["amount"] == Decimal("0.00")


def test_a_kept_late_cancel_is_done_and_a_refunded_greeter_is_gone():
    lead = _order((5, "400", Status.ASSIGNED))
    kept = _greeter(lead, 3, cancelled_at=NOW)
    _greeter(lead, 4, cancelled_at=NOW, revenue_status=Reservation.RevenueStatus.REVERSED)
    rows = _by_id(_rows())
    assert set(rows) == {str(lead.pk), f"greeter-{kept.pk}"}
    own = rows[f"greeter-{kept.pk}"]
    assert own.problem and own.sort["amount"] == Decimal("150.00")
    assert own.cells["trips"] == "Greeter"  # a cancelled greeter is never named
    assert rows[str(lead.pk)].cells["order_total"] == "$550.00"


def test_a_trip_greeter_stays_inside_its_trip_row():
    from apps.reservations.factories import GreeterFactory

    lead = _order((5, "400", Status.ASSIGNED))
    GreeterFactory(reservation=lead.made[0], amount=60)
    (row,) = _rows()
    assert row.id == str(lead.pk)
    assert row.sort["amount"] == Decimal("460.00")


def test_a_greeter_row_follows_its_own_date_into_the_range():
    lead = _order((70, "400", Status.ASSIGNED))  # after the range
    inside = _greeter(lead, 5)
    _greeter(lead, 71)  # after it too
    assert [r.id for r in _rows()] == [f"greeter-{inside.pk}"]


def test_a_greeter_on_an_order_with_a_po_or_no_po_rule_is_not_listed():
    _greeter(_order((5, "400", Status.ASSIGNED), po="PO-1"), 6)
    _greeter(_order((5, "400", Status.ASSIGNED), group=_group(po_required=False)), 6)
    assert _rows() == []


def test_the_card_counts_orders_not_rows():
    lead = _order((-3, "400", Status.DONE))
    _greeter(lead, -2)
    card = reports.missing_po_card(_rows(), RANGE, NOW)
    assert card.visual["a"] == {"label": "Trips done", "amount": Decimal("550.00"), "orders": 1}
    assert card.big == "$550"


def test_greeters_keep_the_query_count_flat():
    def make(n):
        for i in range(n):
            lead = _order((-2 - i, "100", Status.DONE), (4 + i, "100", Status.ASSIGNED))
            _greeter(lead, 3 + i)
            InvoiceLineFactory(reservation=None, greeter=_greeter(lead, -1))

    make(2)
    with CaptureQueriesContext(connection) as few:
        assert len(_rows()) == 6
    make(4)
    with CaptureQueriesContext(connection) as many:
        assert len(_rows()) == 18
    assert len(many.captured_queries) == len(few.captured_queries)


def test_the_export_lists_the_greeter_row(client):
    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User

    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    lead = _order((5, "400", Status.ASSIGNED))
    _greeter(lead, 6)
    export = client.get(
        reverse("report_export", args=["missing-po"]), {"format": "csv", "preset": "p30n60"}
    )
    body = export.content.decode("utf-8-sig")
    assert "Greeter · Ana Diaz" in body
    assert f"{lead.quote_no} · {lead.contact.name} · $150.00" in body


def test_a_greeter_row_reads_the_business_calendar_like_its_order_row():
    """1 AM Dec 3 in New York is still Dec 2 in Los Angeles: an order row already counts a
    Dec 2 trip as past, so a Dec 2 greeter is past too, whatever its own zone says."""
    late = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    lead = _order((5, "400", Status.ASSIGNED))
    greeter = _greeter(lead, 0)
    rows = reports.missing_po_rows(resolve({"preset": "p30n60"}, "p30n60", TODAY), late)
    own = _by_id(rows)[f"greeter-{greeter.pk}"]
    assert (own.status, own.problem, own.overdue) == ("Done, can't invoice", True, True)
