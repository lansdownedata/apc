"""Missing PO report (spec 2026-12-02 §8.3): booked orders on a PO-required group with no
PO, split into trips already done (money stuck) and upcoming ones."""

from datetime import UTC, date, datetime, timedelta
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
