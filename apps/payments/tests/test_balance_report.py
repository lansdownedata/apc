"""Unpaid balances report (spec 2026-12-02 §8.1): booked card orders whose deposit is paid
and whose balance is still open, one status each, first rule that applies wins."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.billing.factories import AccountGroupFactory
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger, reports, services
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reports import registry
from apps.reports.ranges import DateRange, resolve
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
# 2:14 PM EST on Dec 2: still Dec 2 in the business zone.
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
N60 = resolve({"preset": "n60"}, "n60", TODAY)

Bal = PaymentPlan.BalanceStatus


def _order(
    pickup: date,
    *,
    total: str = "2400.00",
    collected: str | None = None,
    balance: str = Bal.SCHEDULED,
    card: bool = True,
    deposit: str = PaymentPlan.DepositStatus.PAID,
    status: str = Lead.Status.BOOKED,
    contact=None,
    clock: time = time(7, 30),
) -> Lead:
    """A booked card order with one trip, its deposit (half, unless `collected`) in the
    ledger, and a plan in the given balance state."""
    lead = LeadFactory(status=status, contact=contact or ContactFactory())
    TransferReservationFactory(
        lead=lead,
        rate=Decimal(total),
        pickup_date=pickup,
        pickup_time=clock,
        pickup_timezone="America/New_York",
    )
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal(total),
        deposit_status=deposit,
        balance_status=balance,
        stripe_payment_method_id="pm_1" if card else "",
        card_brand="visa" if card else "",
        card_last4="4417" if card else "",
    )
    # Booked long before the report's day: the balance date floors at the deposit day.
    with patch("django.utils.timezone.now", return_value=NOW - timedelta(days=120)):
        ChargeFactory(plan=plan, kind=Charge.Kind.DEPOSIT, status=Charge.Status.SUCCEEDED)
    paid = Decimal(collected) if collected is not None else Decimal(total) / 2
    if paid:
        ledger.post_capture(
            lead=lead,
            amount=paid,
            kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
            idempotency_key=f"test-deposit-{lead.pk}",
        )
    return lead


def _failed_charge(lead: Lead, reason: str = "Your card was declined.") -> Charge:
    return ChargeFactory(
        plan=lead.payment,
        kind=Charge.Kind.BALANCE,
        status=Charge.Status.FAILED,
        amount=Decimal("1200.00"),
        failure_reason=reason,
        attempted_at=datetime(2026, 11, 9, 11, 0, tzinfo=UTC),
    )


def _status(lead: Lead) -> tuple[str, str, bool]:
    plan = PaymentPlan.objects.get(lead=lead)
    return reports.balance_status(plan, TODAY)


# --- status, one per rule ---


def test_new_card_after_the_failed_attempt_is_not_retried():
    lead = _order(TODAY + timedelta(days=7), balance=Bal.FAILED)
    charge = _failed_charge(lead)
    plan = lead.payment
    plan.card_changed_at = charge.attempted_at + timedelta(minutes=5)
    plan.save(update_fields=["card_changed_at"])
    assert _status(lead) == ("New card, not retried", "danger", True)


def test_new_card_compares_with_when_the_charge_was_tried_not_last_saved():
    """`updated_at` moves on unrelated re-saves; the try is `attempted_at`."""
    lead = _order(TODAY + timedelta(days=7), balance=Bal.FAILED)
    charge = _failed_charge(lead)
    plan = lead.payment
    plan.card_changed_at = charge.attempted_at + timedelta(days=1)
    plan.save(update_fields=["card_changed_at"])
    charge.note = "re-saved later"
    charge.save(update_fields=["note", "updated_at"])
    assert charge.updated_at > plan.card_changed_at
    assert _status(lead) == ("New card, not retried", "danger", True)


def test_new_card_falls_back_to_updated_at_without_an_attempt_time():
    lead = _order(TODAY + timedelta(days=7), balance=Bal.FAILED)
    charge = _failed_charge(lead)
    charge.attempted_at = None
    charge.save(update_fields=["attempted_at", "updated_at"])
    plan = lead.payment
    plan.card_changed_at = charge.updated_at - timedelta(minutes=5)
    plan.save(update_fields=["card_changed_at"])
    assert _status(lead) == ("Declined", "danger", True)
    plan.card_changed_at = charge.updated_at + timedelta(minutes=5)
    plan.save(update_fields=["card_changed_at"])
    assert _status(lead) == ("New card, not retried", "danger", True)


def test_failed_balance_is_declined():
    lead = _order(TODAY + timedelta(days=7), balance=Bal.FAILED)
    charge = _failed_charge(lead)
    plan = lead.payment
    plan.card_changed_at = charge.attempted_at - timedelta(days=1)  # changed before the try
    plan.save(update_fields=["card_changed_at"])
    assert _status(lead) == ("Declined", "danger", True)


def test_failed_with_no_failed_charge_row_is_declined():
    lead = _order(TODAY + timedelta(days=7), balance=Bal.FAILED)
    plan = lead.payment
    plan.card_changed_at = NOW
    plan.save(update_fields=["card_changed_at"])
    assert _status(lead) == ("Declined", "danger", True)


def test_scheduled_with_a_card_past_its_due_date_was_missed():
    lead = _order(TODAY + timedelta(days=29))  # due yesterday
    assert _status(lead) == ("Charge missed", "danger", True)


def test_no_card_and_due_is_no_card_on_file():
    lead = _order(TODAY + timedelta(days=30), card=False)  # due today
    assert _status(lead) == ("No card on file", "danger", True)


def test_no_card_not_yet_due_is_amber():
    lead = _order(date(2027, 1, 6), card=False)  # due Dec 7
    assert _status(lead) == ("No card yet, due Dec 7", "warn", False)


def test_card_due_today_is_charging_today():
    lead = _order(TODAY + timedelta(days=30))
    assert _status(lead) == ("Charging today", "quiet", False)


def test_due_date_skips_a_cancelled_trip_like_the_charge_run():
    """The due date is the charge run's own: the earliest pickup of a trip that isn't
    cancelled. Nov 20 (cancelled) does not pull it forward from Jan 15's Dec 16."""
    lead = _order(date(2027, 1, 15))
    TransferReservationFactory(
        lead=lead,
        rate=Decimal("0"),
        pickup_date=date(2026, 11, 20),
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    assert _status(lead) == ("Charges Dec 16", "quiet", False)
    [row] = reports.balance_rows(N60, NOW)
    assert row.pickup_date == date(2027, 1, 15)
    assert row.cells["due_date"] == "Dec 16, 2026"


def test_card_due_later_charges_on_its_date():
    lead = _order(date(2027, 1, 15))  # due Dec 16
    assert _status(lead) == ("Charges Dec 16", "quiet", False)


# --- which orders are rows ---


def _keys(rows) -> list[str]:
    return [r.id for r in rows]


def test_lists_open_card_balances_only():
    shown = _order(TODAY + timedelta(days=10))
    account = _order(TODAY + timedelta(days=10))
    account.billing_group = AccountGroupFactory(account__contact=account.contact)
    account.save(update_fields=["billing_group"])
    affiliate = _order(
        TODAY + timedelta(days=10),
        contact=ContactFactory(company=CompanyFactory(is_affiliate_account=True)),
    )
    _order(TODAY + timedelta(days=10), deposit=PaymentPlan.DepositStatus.REQUESTED)
    _order(TODAY + timedelta(days=10), status=Lead.Status.LOST)
    _order(TODAY + timedelta(days=10), balance=Bal.PAID)
    _order(TODAY + timedelta(days=10), collected="2400.00")  # nothing left to owe
    assert affiliate.pk and account.pk
    assert _keys(reports.balance_rows(N60, NOW)) == [str(shown.pk)]


def test_an_order_whose_trips_are_all_cancelled_is_left_out():
    lead = _order(TODAY + timedelta(days=10))
    lead.reservations.update(trip_status=Reservation.TripStatus.CANCELLED)
    assert reports.balance_rows(N60, NOW) == []


def test_late_cancel_and_no_show_trips_still_count():
    lead = _order(TODAY + timedelta(days=10))
    lead.reservations.update(trip_status=Reservation.TripStatus.NO_SHOW)
    assert _keys(reports.balance_rows(N60, NOW)) == [str(lead.pk)]


def test_the_earliest_live_trip_places_the_order():
    """Review Focus 2: trips Nov 20 (cancelled) and Dec 20 (live), range n30: the order
    counts by Dec 20."""
    lead = _order(date(2026, 12, 20))
    TransferReservationFactory(
        lead=lead,
        rate=Decimal("0"),
        pickup_date=date(2026, 11, 20),
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    rows = reports.balance_rows(resolve({"preset": "n30"}, "n60", TODAY), NOW)
    assert _keys(rows) == [str(lead.pk)]
    assert rows[0].pickup_date == date(2026, 12, 20)
    assert rows[0].overdue is False


def test_an_order_counts_by_its_earliest_trip_not_a_later_one():
    lead = _order(date(2026, 12, 5))
    TransferReservationFactory(lead=lead, rate=Decimal("0"), pickup_date=date(2027, 1, 20))
    custom = DateRange(date(2026, 12, 10), date(2027, 1, 31), "custom", False)
    assert reports.balance_rows(custom, NOW) == []


def test_a_preset_keeps_overdue_rows_and_marks_them():
    lead = _order(TODAY - timedelta(days=2), balance=Bal.FAILED)
    rows = reports.balance_rows(N60, NOW)
    assert _keys(rows) == [str(lead.pk)]
    assert rows[0].overdue is True


def test_a_custom_range_is_strict_about_overdue_rows():
    _order(TODAY - timedelta(days=2), balance=Bal.FAILED)
    custom = DateRange(TODAY, TODAY + timedelta(days=60), "custom", False)
    assert reports.balance_rows(custom, NOW) == []


def test_today_is_the_business_date_not_utc():
    """1 AM UTC on Dec 3 is still Dec 2 in New York: a Dec 2 pickup is not overdue."""
    lead = _order(TODAY, balance=Bal.FAILED)
    late = datetime(2026, 12, 3, 1, 0, tzinfo=UTC)
    rows = reports.balance_rows(N60, late)
    assert _keys(rows) == [str(lead.pk)]
    assert rows[0].overdue is False


# --- the row ---


def test_row_cells_detail_tags_and_link():
    contact = ContactFactory(
        name="Erin Hartwell",
        email="erin@hartwellgroup.example",
        phone="+17035550131",
        company=CompanyFactory(name="Hartwell Group"),
    )
    lead = _order(date(2026, 12, 9), balance=Bal.FAILED, contact=contact)
    _failed_charge(lead)
    plan = lead.payment
    plan.fail_reason = "Your card was declined."
    plan.save(update_fields=["fail_reason"])

    [row] = reports.balance_rows(N60, NOW)
    assert row.cells == {
        "order": f"{lead.quote_no} · Hartwell Group",
        "pickup": "Dec 9, 07:30 EST",
        "owed": "$1,200.00 of $2,400.00",
        "status": "Declined",
        "contact": "Erin Hartwell",
        "email": "erin@hartwellgroup.example",
        "phone": "(703) 555-0131",
        "card": "Visa ••4417",
        "tried_at": "Nov 9, 06:00 EST",
        "reason": "Your card was declined.",
        "due_date": "Nov 9, 2026",
        "order_total": "$2,400.00",
        "collected": "$1,200.00",
        "amount": "$1,200",
        "pickup_day": "Dec 9",
    }
    assert (row.status, row.tone, row.problem) == ("Declined", "danger", True)
    assert row.tags == frozenset({"problem"})
    assert row.url == reverse("order_detail", args=[lead.pk])
    assert row.sort["owed"] == Decimal("1200.00")
    assert row.sort["order"] == lead.pk


def test_pickup_reads_in_the_trips_own_zone():
    lead = _order(date(2026, 12, 9), clock=time(21, 0))
    lead.reservations.update(pickup_timezone="America/Los_Angeles")
    [row] = reports.balance_rows(N60, NOW)
    assert row.cells["pickup"] == "Dec 9, 21:00 PST"


def test_a_scheduled_row_is_ok_and_has_no_failure_detail():
    lead = _order(date(2027, 1, 15), contact=ContactFactory(name="Marcus Lee"))
    [row] = reports.balance_rows(N60, NOW)
    assert row.tags == frozenset({"ok"}) and row.problem is False
    assert row.cells["order"] == f"{lead.quote_no} · Marcus Lee"
    assert row.cells["tried_at"] == "" and row.cells["reason"] == ""


def test_reason_comes_from_the_failed_balance_charge():
    """The payment_failed webhook writes `plan.fail_reason` for trip and final charges
    too, so the balance's own row is the one to read."""
    lead = _order(date(2026, 12, 9), balance=Bal.FAILED)
    _failed_charge(lead, reason="Your card was declined.")
    plan = lead.payment
    plan.fail_reason = "Trip charge: insufficient funds."
    plan.save(update_fields=["fail_reason"])
    [row] = reports.balance_rows(N60, NOW)
    assert row.cells["reason"] == "Your card was declined."


def test_reason_falls_back_to_the_plan_without_a_failed_charge_row():
    lead = _order(date(2026, 12, 9), balance=Bal.FAILED)
    plan = lead.payment
    plan.fail_reason = "Card expired."
    plan.save(update_fields=["fail_reason"])
    [row] = reports.balance_rows(N60, NOW)
    assert row.cells["reason"] == "Card expired."


@pytest.mark.parametrize(("brand", "expected"), [("visa", "Visa"), ("", "Saved card")])
def test_a_saved_card_without_last_four_is_still_saved(brand, expected):
    lead = _order(date(2027, 1, 15))
    plan = lead.payment
    plan.card_brand, plan.card_last4 = brand, ""
    plan.save(update_fields=["card_brand", "card_last4"])
    [row] = reports.balance_rows(N60, NOW)
    assert row.cells["card"] == expected


def test_card_less_row_says_so():
    _order(date(2026, 12, 18), card=False)
    [row] = reports.balance_rows(N60, NOW)
    assert row.cells["card"] == "None saved"


def test_rows_come_overdue_first_then_problems_then_pickup():
    later_ok = _order(date(2027, 1, 15))
    soon_ok = _order(date(2027, 1, 6))
    problem = _order(date(2026, 12, 20), balance=Bal.FAILED)
    overdue = _order(TODAY - timedelta(days=1), balance=Bal.FAILED)
    rows = reports.balance_rows(N60, NOW)
    assert _keys(rows) == [str(overdue.pk), str(problem.pk), str(soon_ok.pk), str(later_ok.pk)]


# --- the card ---


def _mockup_orders() -> dict[str, Lead]:
    hartwell = _order(
        date(2026, 12, 9),
        total="2400.00",
        balance=Bal.FAILED,
        contact=ContactFactory(company=CompanyFactory(name="Hartwell Group")),
    )
    whitfield = _order(
        date(2026, 12, 18),
        total="4290.00",
        card=False,
        contact=ContactFactory(name="Dana Whitfield"),
    )
    lee = _order(date(2027, 1, 6), total="1720.00", contact=ContactFactory(name="Marcus Lee"))
    riverside = _order(
        date(2027, 1, 15),
        total="4410.00",
        contact=ContactFactory(company=CompanyFactory(name="Riverside Church")),
    )
    return {"hartwell": hartwell, "whitfield": whitfield, "lee": lee, "riverside": riverside}


def test_card_figures_match_the_mockup():
    orders = _mockup_orders()
    rows = reports.balance_rows(N60, NOW)
    card = reports.balance_card(rows, N60, NOW)
    assert (card.big, card.big_label) == ("$6,410", "owed on 4 card orders")
    assert (card.stat_value, card.stat_text) == ("$3,345", "needs action, on 2 orders")
    assert card.tone == "danger"
    assert card.next == f"{orders['hartwell'].quote_no} · Hartwell Group · Dec 9 · Declined"
    assert card.visual["kind"] == "days" and len(card.visual["days"]) == 7
    assert [r.id for r in card.rows] == [
        str(orders["hartwell"].pk),
        str(orders["whitfield"].pk),
        str(orders["lee"].pk),
    ]


def test_card_with_nothing_owed_is_ok_and_empty():
    card = reports.balance_card([], N60, NOW)
    assert (card.big, card.big_label) == ("$0", "owed on 0 card orders")
    assert (card.stat_value, card.stat_text) == ("$0", "needs action, on 0 orders")
    assert (card.tone, card.next, card.rows) == ("ok", "", [])


def test_card_counts_one_order_in_the_singular():
    _order(date(2027, 1, 15))
    rows = reports.balance_rows(N60, NOW)
    card = reports.balance_card(rows, N60, NOW)
    assert card.big_label == "owed on 1 card order"
    assert card.tone == "ok"
    assert card.next == f"{rows[0].cells['order']} · Jan 15 · {rows[0].status}"


def test_card_rounds_cents_to_whole_dollars():
    _order(date(2027, 1, 15), total="1000.99", collected="0")
    card = reports.balance_card(reports.balance_rows(N60, NOW), N60, NOW)
    assert card.big == "$1,001"


# --- batch money and query count ---


def test_remaining_balances_match_the_per_order_rule():
    owing = _order(date(2027, 1, 15))
    paid_up = _order(date(2027, 1, 15), collected="2400.00")
    nothing_paid = _order(date(2027, 1, 15), collected="0")
    refunded = _order(date(2027, 1, 15))
    ledger.post_refund(lead=refunded, amount=Decimal("200.00"), idempotency_key="test-refund")
    leads = list(
        Lead.objects.filter(pk__in=[owing.pk, paid_up.pk, nothing_paid.pk, refunded.pk])
        .prefetch_related("reservations")
        .order_by("pk")
    )
    batch = services.remaining_balances(leads)
    assert batch == {lead.pk: services.remaining_balance(lead) for lead in leads}
    assert ledger.collected_by_lead([lead.pk for lead in leads]) == {
        lead.pk: ledger.order_balances(lead)["collected"] for lead in leads
    }


def _mixed_orders(n: int) -> None:
    for i in range(n):
        lead = _order(
            TODAY + timedelta(days=5 + i),
            balance=Bal.FAILED if i % 2 else Bal.SCHEDULED,
            contact=ContactFactory(company=CompanyFactory()),
        )
        if i % 2:
            _failed_charge(lead)


def test_query_count_does_not_grow_with_orders(django_assert_num_queries):
    _mixed_orders(2)
    with CaptureQueriesContext(connection) as two:
        assert len(reports.balance_rows(N60, NOW)) == 2
    _mixed_orders(4)
    with django_assert_num_queries(len(two.captured_queries)):
        assert len(reports.balance_rows(N60, NOW)) == 6


# --- a greeter added after the balance was paid (final review I2) ---


def _greeter_after_balance(pickup: date, amount: str = "120") -> Lead:
    """A paid-in-full order whose balance is PAID, then an order greeter added: staff were
    prompted with the pay link and chose Not now, so nothing was collected for it."""
    from apps.reservations import greeters

    lead = _order(pickup, balance=Bal.PAID, collected="2400.00")
    greeters.add_order_greeter(
        lead, {"pricing": "fixed", "amount": amount, "firstName": "Ana"}, user=None
    )
    return lead


def test_a_paid_balance_owing_for_a_later_greeter_is_listed_with_the_greeters_amount():
    lead = _greeter_after_balance(date(2026, 12, 9))

    [row] = reports.balance_rows(N60, NOW)

    assert row.id == str(lead.pk)
    assert row.sort["owed"] == Decimal("120.00")
    assert row.cells["owed"] == "$120.00 of $2,520.00"
    assert row.cells["status"] == row.status == "Greeter unpaid · send pay link"
    assert (row.tone, row.problem) == ("danger", True)
    assert row.tags == frozenset({"problem"})


def test_a_greeter_paid_by_the_pay_link_leaves_the_report():
    lead = _greeter_after_balance(date(2026, 12, 9))
    ChargeFactory(
        plan=lead.payment,
        kind=Charge.Kind.BALANCE,
        status=Charge.Status.SUCCEEDED,
        amount=Decimal("120.00"),
    )
    ledger.post_capture(
        lead=lead,
        amount=Decimal("120.00"),
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="greeter-link",
    )

    assert reports.balance_rows(N60, NOW) == []


def test_a_reversed_greeter_on_a_paid_balance_is_not_listed():
    from apps.reservations import greeters

    lead = _greeter_after_balance(date(2026, 12, 9))
    greeters.cancel_greeter(lead.greeters.get(), user=None, refund=Decimal("0"), whole=False)

    assert reports.balance_rows(N60, NOW) == []


def test_a_paid_balance_owing_only_trip_money_is_not_listed():
    """Processing collects a trip's raise or overtime: the report does not chase it."""
    lead = _order(date(2026, 12, 9), balance=Bal.PAID, collected="2400.00")
    lead.reservations.update(rate=Decimal("2600.00"))

    assert services.remaining_balance(Lead.objects.get(pk=lead.pk)) == Decimal("200.00")
    assert reports.balance_rows(N60, NOW) == []


def test_greeter_rows_cost_no_query_per_order(django_assert_num_queries):
    for i in range(2):
        _greeter_after_balance(TODAY + timedelta(days=5 + i))
    with CaptureQueriesContext(connection) as two:
        assert len(reports.balance_rows(N60, NOW)) == 2
    for i in range(4):
        _greeter_after_balance(TODAY + timedelta(days=8 + i))
    with django_assert_num_queries(len(two.captured_queries)):
        assert len(reports.balance_rows(N60, NOW)) == 6


# --- registration ---


def test_registered_as_unpaid_balances():
    report = registry.get("unpaid-balances")
    assert report is not None
    assert (report.title, report.group, report.default_preset) == (
        "Unpaid balances",
        "Money",
        "n60",
    )
    assert report.question == "How much is owed before dispatch, and what needs chasing?"
    assert report.filters == (("problem", "Needs action"), ("ok", "Scheduled"))
    assert [c.key for c in report.columns if c.visible] == ["order", "pickup", "owed", "status"]
    assert [c.key for c in report.columns if not c.visible] == [
        "contact",
        "email",
        "phone",
        "card",
        "tried_at",
        "reason",
        "due_date",
        "order_total",
        "collected",
    ]
    assert report.rows is reports.balance_rows and report.card is reports.balance_card
    assert "—" not in report.description
