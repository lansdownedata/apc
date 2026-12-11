"""Unpaid deposits report (spec 2026-12-02 §8.2): booked orders with no deposit paid, filtered
by the date range instead of the daily email's fixed cutoff."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import reports
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import PaymentPlan
from apps.reports import registry
from apps.reports.ranges import resolve
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
N30 = resolve({"preset": "n30"}, "n30", TODAY)


def _order(
    days_out: int,
    *,
    total: str = "400.00",
    plan: bool = True,
    link: bool = False,
    quoted: bool = False,
    deposit: str = PaymentPlan.DepositStatus.UNSENT,
    **lead_kw,
) -> Lead:
    lead = LeadFactory(
        status=Lead.Status.BOOKED,
        contact=lead_kw.pop("contact", None) or ContactFactory(),
        quote_sent_at=NOW if quoted else None,
        **lead_kw,
    )
    TransferReservationFactory(
        lead=lead, rate=Decimal(total), pickup_date=TODAY + timedelta(days=days_out)
    )
    if plan:
        PaymentPlanFactory(
            lead=lead,
            quote_total=Decimal(total),
            deposit_status=deposit,
            pay_link_sent_at=NOW if link else None,
        )
    return lead


def _cancel(lead: Lead) -> None:
    for trip in lead.reservations.all():
        trip.trip_status = Reservation.TripStatus.CANCELLED
        trip.save(update_fields=["trip_status"])


def test_range_replaces_the_fixed_cutoff():
    far = _order(45)
    assert [r.id for r in reports.deposit_rows(N30, NOW)] == []
    wide = resolve({"start": "2026-12-01", "end": "2027-02-01"}, "n30", TODAY)
    assert [r.id for r in reports.deposit_rows(wide, NOW)] == [str(far.pk)]


def test_without_a_range_the_daily_email_rows_are_unchanged():
    inside = _order(settings_window())
    _order(settings_window() + 1)
    assert [r["lead"].pk for r in reports.unpaid_deposit_rows(today=TODAY)] == [inside.pk]


def settings_window() -> int:
    from django.conf import settings

    return settings.BALANCE_CHARGE_DAYS_BEFORE


def test_overdue_order_appears_under_a_preset_but_not_a_custom_range():
    late = _order(-1)
    rows = reports.deposit_rows(N30, NOW)
    assert [r.id for r in rows] == [str(late.pk)]
    assert rows[0].overdue is True
    custom = resolve({"start": "2026-12-02", "end": "2026-12-20"}, "n30", TODAY)
    assert reports.deposit_rows(custom, NOW) == []


def test_paid_and_fully_cancelled_orders_are_left_out():
    _order(10, deposit=PaymentPlan.DepositStatus.PAID)
    cancelled = _order(10)
    _cancel(cancelled)
    assert reports.deposit_rows(N30, NOW) == []


def test_range_uses_the_earliest_live_trip():
    lead = _order(2)
    _cancel(lead)
    TransferReservationFactory(lead=lead, rate=Decimal("400"), pickup_date=TODAY + timedelta(40))
    assert reports.deposit_rows(N30, NOW) == []
    row = reports.deposit_rows(
        resolve({"start": "2026-12-01", "end": "2027-02-01"}, "n30", TODAY), NOW
    )[0]
    assert row.pickup_date == TODAY + timedelta(40)


def test_a_direct_booking_with_neither_timestamp_has_no_link():
    lead = _order(20, plan=False)
    row = reports.deposit_rows(N30, NOW)[0]
    assert row.id == str(lead.pk)
    assert row.status == "No link yet"
    assert row.problem is True and row.tone == "warn"
    assert row.cells["link_sent"] == ""


def test_quote_sent_or_pay_link_sent_counts_as_link_sent():
    _order(20, quoted=True, plan=False)
    _order(21, link=True)
    rows = reports.deposit_rows(N30, NOW)
    assert [r.status for r in rows] == ["Link sent", "Link sent"]
    assert not any(r.problem for r in rows)
    assert {r.tone for r in rows} == {"quiet"}


def test_pickup_under_14_days_is_a_problem_even_with_a_link():
    _order(13, link=True)
    _order(14, link=True)
    soon, later = reports.deposit_rows(N30, NOW)
    assert (soon.problem, soon.tone) == (True, "danger")
    assert (later.problem, later.tone) == (False, "quiet")


def test_days_out_wording():
    for d in (-3, 0, 1, 12):
        _order(d, link=True)
    cells = [r.cells["days_out"] for r in reports.deposit_rows(N30, NOW)]
    assert cells == ["3 days ago", "Today", "1 day", "12 days"]


def test_deposit_due_uses_the_plan_rule_and_the_live_total():
    _order(20, total="2400.00")
    _order(21, total="1000.00", plan=False)
    first, second = reports.deposit_rows(N30, NOW)
    assert first.cells["deposit_due"] == "$1,200.00 of $2,400.00"
    assert second.cells["deposit_due"] == "$500.00 of $1,000.00"


def test_default_order_is_overdue_then_problems_then_pickup():
    ok_soon = _order(15, link=True)
    problem_late = _order(25)
    overdue = _order(-2, link=True)
    urgent = _order(5, link=True)
    ids = [r.id for r in reports.deposit_rows(N30, NOW)]
    assert ids == [str(x.pk) for x in (overdue, urgent, problem_late, ok_soon)]


def test_detail_cells():
    lead = _order(20, link=True, quoted=True, total="400.00")
    cells = reports.deposit_rows(N30, NOW)[0].cells
    assert cells["email"] == lead.contact.email
    assert cells["order_total"] == "$400.00"
    assert cells["collected"] == "$0.00"
    assert cells["link_sent"] == "Dec 2, 2026"
    assert cells["quote_sent"] == "Dec 2, 2026"


def test_card_figures_and_buckets():
    _order(3, total="1000.00")  # no link, under 14: $500
    _order(-1, total="640.00", link=True)  # overdue: $320
    _order(16, total="800.00", link=True)  # 14 to 21: $400
    _order(25, total="600.00")  # over 21 days, no link: $300
    rows = reports.deposit_rows(N30, NOW)
    card = reports.deposit_card(rows, N30, NOW)
    assert card.big == "$1,520"
    assert card.big_label == "outstanding on 4 booked orders"
    assert (card.stat_value, card.stat_text) == ("2", "haven't been sent a pay link")
    assert card.tone == "warn"
    assert card.visual == {
        "kind": "buckets",
        "buckets": [
            {"label": "Overdue or under 14 days", "value": "$820", "tone": "danger"},
            {"label": "14 to 21 days", "value": "$400", "tone": "warn"},
            {"label": "Over 21 days", "value": "$300", "tone": "quiet"},
        ],
    }
    assert card.rows == rows[:3]
    assert card.next.startswith(f"{rows[0].cells['order']} · ")
    assert card.next.endswith("No link yet") or card.next.endswith("Link sent")


def test_card_singular_and_empty():
    _order(20, link=True)
    card = reports.deposit_card(reports.deposit_rows(N30, NOW), N30, NOW)
    assert card.big_label == "outstanding on 1 booked order"
    assert (card.stat_value, card.stat_text) == ("0", "haven't been sent a pay link")
    assert card.tone == "ok"
    _order(22)
    card = reports.deposit_card(reports.deposit_rows(N30, NOW), N30, NOW)
    assert (card.stat_value, card.stat_text) == ("1", "hasn't been sent a pay link")
    empty = reports.deposit_card([], N30, NOW)
    assert (empty.big, empty.next, empty.tone) == ("$0", "", "ok")


def test_query_count_does_not_grow_with_orders(django_assert_num_queries):
    for i in range(2):
        _order(5 + i, link=bool(i % 2), plan=bool(i % 2))
    with CaptureQueriesContext(connection) as two:
        assert len(reports.deposit_rows(N30, NOW)) == 2
    for i in range(4):
        _order(8 + i, link=bool(i % 2), plan=bool(i % 2))
    with django_assert_num_queries(len(two.captured_queries)):
        assert len(reports.deposit_rows(N30, NOW)) == 6


def test_registered_as_unpaid_deposits():
    report = registry.get("unpaid-deposits")
    assert report is not None
    assert (report.title, report.group, report.default_preset) == (
        "Unpaid deposits",
        "Money",
        "n30",
    )
    assert report.question == "Who still owes a deposit, and have they been asked?"
    assert report.filters == ()
    assert [c.key for c in report.columns if c.visible] == [
        "order",
        "pickup",
        "deposit_due",
        "days_out",
    ]
    assert [c.key for c in report.columns if not c.visible] == [
        "email",
        "phone",
        "link_sent",
        "quote_sent",
        "order_total",
        "collected",
    ]
    assert report.rows is reports.deposit_rows and report.card is reports.deposit_card
    assert "—" not in report.description
