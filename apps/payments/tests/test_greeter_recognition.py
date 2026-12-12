"""Recognising an order-level greeter's revenue on its date, and refunding one already
recognised (spec 2026-12-11, "Revenue recognition")."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import stripe
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.core.choices import Account
from apps.leads.models import Lead
from apps.payments import ledger, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry
from apps.payments.tasks import recognize_due_revenue
from apps.reservations.factories import GreeterFactory, TransferReservationFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db

NY = "America/New_York"
REFUND = "apps.payments.services.stripe.Refund.create"
ZERO = Decimal("0.00")


def _plan(collected="400.00", status=Lead.Status.BOOKED):
    plan = PaymentPlanFactory(quote_total=Decimal("2000.00"))
    plan.lead.reservations.all().delete()
    plan.lead.status = status
    plan.lead.save(update_fields=["status", "updated_at"])
    if Decimal(collected) > 0:
        plan.charges.create(
            kind=Charge.Kind.BALANCE,
            amount=Decimal(collected),
            status=Charge.Status.SUCCEEDED,
            stripe_payment_intent_id=f"pi_bal_{plan.pk}",
            idempotency_key=f"seed-bal-{plan.pk}",
        )
        ledger.post_capture(
            lead=plan.lead,
            amount=Decimal(collected),
            kind=JournalEntry.Kind.BALANCE_CAPTURED,
            idempotency_key=f"cap-bal-{plan.pk}",
        )
    return plan


def _today(zone=NY) -> date:
    return timezone.localdate(timezone=ZoneInfo(zone))


def _trip(lead, rate="300.00", days=3):
    when = timezone.now().astimezone(ZoneInfo(NY)) + timedelta(days=days)
    return TransferReservationFactory(
        lead=lead,
        rate=Decimal(rate),
        pickup_date=when.date(),
        pickup_time=when.time().replace(microsecond=0),
        pickup_timezone=NY,
    )


def _greeter(lead, amount="100.00", day_offset=-1, zone=NY, **over):
    """An order-level greeter `day_offset` days from today in its own zone, no start time."""
    return GreeterFactory(
        order_level=True,
        lead=lead,
        amount=Decimal(amount),
        service_date=_today(zone) + timedelta(days=day_offset),
        **{"timezone": zone, **over},
    )


def _admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}_{id(kw)}"))


def _lines(entry) -> dict:
    return {line.account: (line.debit, line.credit) for line in entry.lines.all()}


def _recognitions(greeter):
    return JournalEntry.objects.filter(greeter=greeter, kind=JournalEntry.Kind.REVENUE_RECOGNIZED)


# --- the nightly job ----------------------------------------------------------------------


def test_a_greeter_is_recognised_the_day_after_its_service_date():
    plan = _plan("400.00")
    _trip(plan.lead)
    today = _greeter(plan.lead, day_offset=0)
    past = _greeter(plan.lead, day_offset=-1)

    assert recognize_due_revenue() == 1

    today.refresh_from_db(), past.refresh_from_db()
    assert today.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert not _recognitions(today).exists()
    assert past.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert past.recognized_at is not None
    assert past.recognized_amount == Decimal("100.00")
    entry = _recognitions(past).get()
    assert entry.idempotency_key == f"recognize-greeter-{past.pk}"
    assert entry.memo == f"Recognize greeter on {plan.lead.quote_no}"
    assert entry.lead_id == plan.lead.pk and entry.reservation_id is None
    # Deferred first, as a trip draws.
    assert _lines(entry) == {
        Account.RECOGNIZED_REVENUE: (ZERO, Decimal("100.00")),
        Account.CUSTOMER_DEPOSITS: (Decimal("100.00"), ZERO),
    }


def test_recognition_is_idempotent():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)

    assert recognize_due_revenue() == 1
    assert recognize_due_revenue() == 0
    g.refresh_from_db()
    first = _recognitions(g).get()
    # Called directly again, it hands back the one entry and posts nothing.
    assert ledger.recognize_greeter(g) == first
    assert _recognitions(g).count() == 1
    assert ledger.order_balances(plan.lead)["recognized"] == Decimal("100.00")


def test_an_underpaid_greeter_overflows_to_receivables():
    plan = _plan("40.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)

    recognize_due_revenue()

    assert _lines(_recognitions(g).get()) == {
        Account.RECOGNIZED_REVENUE: (ZERO, Decimal("100.00")),
        Account.CUSTOMER_DEPOSITS: (Decimal("40.00"), ZERO),
        Account.ACCOUNTS_RECEIVABLE: (Decimal("60.00"), ZERO),
    }
    balances = ledger.order_balances(plan.lead)
    assert (balances["deferred"], balances["ar"]) == (ZERO, Decimal("60.00"))


def test_a_history_order_is_never_recognised():
    plan = _plan("0.00")
    _trip(plan.lead)
    Lead.objects.filter(pk=plan.lead.pk).update(imported_history=True)
    g = _greeter(plan.lead)

    assert recognize_due_revenue() == 0
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert (
        not JournalEntry.objects.filter(lead=plan.lead)
        .exclude(idempotency_key__startswith="cap-")
        .exists()
    )


def test_money_paid_outside_is_netted():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, paid_outside_amount=Decimal("40.00"))

    recognize_due_revenue()

    g.refresh_from_db()
    assert g.recognized_amount == Decimal("60.00")
    assert ledger.order_balances(plan.lead)["recognized"] == Decimal("60.00")


def test_a_greeter_paid_wholly_outside_posts_nothing():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, paid_outside_amount=Decimal("100.00"))

    assert ledger.recognize_greeter(g) is None
    assert not _recognitions(g).exists()


def test_a_late_cancelled_greeter_whose_money_is_kept_is_recognised_on_its_date():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(
        plan.lead,
        cancelled_at=timezone.now() - timedelta(days=2),
        cancel_reason="Called off late",
        paid_outside_amount=Decimal("10.00"),
    )

    assert recognize_due_revenue() == 1
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert g.recognized_amount == Decimal("90.00")


def test_a_refunded_greeter_is_never_recognised():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(
        plan.lead,
        cancelled_at=timezone.now() - timedelta(days=2),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )

    assert recognize_due_revenue() == 0
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert not _recognitions(g).exists()


def test_a_trip_level_greeter_is_recognised_inside_its_trip_never_on_its_own():
    plan = _plan("400.00")
    trip = _trip(plan.lead, "300.00", days=-2)
    Reservation.objects.filter(pk=trip.pk).update(trip_status=Reservation.TripStatus.DONE)
    g = GreeterFactory(reservation=trip, lead=plan.lead, amount=Decimal("100.00"))

    assert recognize_due_revenue() == 1  # the trip

    trip.refresh_from_db()
    assert trip.recognized_amount == trip.line_total == Decimal("400.00")
    assert not JournalEntry.objects.filter(greeter=g).exists()
    assert ledger.recognize_greeter(g) is None


@pytest.mark.parametrize(
    "status", [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED, Lead.Status.LOST]
)
def test_an_order_that_is_not_booked_recognises_nothing(status):
    plan = _plan("0.00", status=status)
    _trip(plan.lead)
    g = _greeter(plan.lead)

    assert recognize_due_revenue() == 0
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED


def test_the_service_date_is_read_in_the_greeters_own_zone():
    # 03:00 UTC on Dec 12: still Dec 11 in New York and Honolulu, already Dec 12 in Tokyo.
    now = datetime(2026, 12, 12, 3, 0, tzinfo=ZoneInfo("UTC"))
    plan = _plan("400.00")
    _trip(plan.lead, days=10)
    day = date(2026, 12, 11)
    tokyo = _greeter(plan.lead, zone="Asia/Tokyo")
    honolulu = _greeter(plan.lead, zone="Pacific/Honolulu")
    new_york = _greeter(plan.lead)
    for g in (tokyo, honolulu, new_york):
        Greeter.objects.filter(pk=g.pk).update(service_date=day)

    with patch("django.utils.timezone.now", return_value=now):
        assert recognize_due_revenue() == 1

    for g in (tokyo, honolulu, new_york):
        g.refresh_from_db()
    assert tokyo.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert honolulu.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert new_york.revenue_status == Reservation.RevenueStatus.DEFERRED


def test_a_greeter_with_no_date_is_never_recognised():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    Greeter.objects.filter(pk=g.pk).update(service_date=None)

    assert recognize_due_revenue() == 0


def test_a_bad_zone_reads_as_the_default_zone():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    Greeter.objects.filter(pk=g.pk).update(timezone="Not/AZone")

    assert recognize_due_revenue() == 1
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert _recognitions(g).get().idempotency_key == f"recognize-greeter-{g.pk}"


# --- a run that stops halfway, and a greeter that changes under the job --------------------


def _bare_recognition(g, amount="100.00"):
    """The entry alone, as a run that died before stamping the greeter left it."""
    return ledger.post_entry(
        lead=g.lead,
        greeter=g,
        kind=JournalEntry.Kind.REVENUE_RECOGNIZED,
        lines=[
            (Account.RECOGNIZED_REVENUE, ZERO, Decimal(amount)),
            (Account.CUSTOMER_DEPOSITS, Decimal(amount), ZERO),
        ],
        idempotency_key=f"recognize-greeter-{g.pk}",
    )


def test_a_half_done_recognition_heals_on_the_next_run():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    entry = _bare_recognition(g)

    assert recognize_due_revenue() == 1

    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert g.recognized_at is not None
    assert g.recognized_amount == Decimal("100.00")
    assert list(_recognitions(g)) == [entry]
    assert ledger.order_balances(plan.lead)["recognized"] == Decimal("100.00")


def test_a_failed_stamp_posts_no_entry():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)

    with (
        patch.object(Greeter, "save", side_effect=RuntimeError("db gone")),
        pytest.raises(RuntimeError),
    ):
        ledger.recognize_greeter(g)

    assert not _recognitions(g).exists()
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.DEFERRED


def test_a_greeter_reversed_after_the_job_read_it_is_not_recognised():
    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead)
    stale = Greeter.objects.get(pk=g.pk)
    Greeter.objects.filter(pk=g.pk).update(
        cancelled_at=timezone.now(), revenue_status=Reservation.RevenueStatus.REVERSED
    )

    assert ledger.recognize_greeter(stale) is None

    assert not _recognitions(g).exists()
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert ledger.order_balances(plan.lead)["recognized"] == ZERO


def test_a_kept_unpaid_greeter_is_owed_once_recognised():
    plan = _plan("0.00")
    trip = _trip(plan.lead, "300.00", days=-2)
    Reservation.objects.filter(pk=trip.pk).update(trip_status=Reservation.TripStatus.DONE)
    g = _greeter(
        plan.lead, cancelled_at=timezone.now() - timedelta(days=2), cancel_reason="Called off"
    )

    assert recognize_due_revenue() == 2

    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    lead = Lead.objects.get(pk=plan.lead.pk)
    balances = ledger.order_balances(lead)
    assert balances["ar"] == services.remaining_balance(lead) == Decimal("400.00")
    assert balances["deferred"] == ZERO


# --- refunding a greeter already recognised ------------------------------------------------


def test_refunding_a_recognised_greeter_goes_against_refunds_not_deposits():
    plan = _plan("400.00")
    _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead)
    recognize_due_revenue()
    before = ledger.order_balances(plan.lead)
    assert before["deferred"] == Decimal("300.00")

    with _refunds():
        back = services.cancel_order_greeter(
            plan.lead, g, user=_admin(), refund=True, reason="Never showed up"
        )

    assert back == Decimal("100.00")
    row = plan.charges.get(kind=Charge.Kind.REFUND)
    entry = JournalEntry.objects.get(charge=row)
    assert entry.greeter_id == g.pk and entry.reservation_id is None
    assert entry.memo == "Refund: Greeter Ana Diaz"
    assert _lines(entry) == {
        Account.CASH: (ZERO, Decimal("100.00")),
        Account.REFUNDS: (Decimal("100.00"), ZERO),
    }
    after = ledger.order_balances(plan.lead)
    # The trip's deferred money is untouched; the greeter's revenue is given back in full.
    assert after["deferred"] == Decimal("300.00")
    assert after["collected"] == Decimal("300.00")
    assert after["recognized"] - after["refunded"] == ZERO
    assert after["ar"] == ZERO


def test_a_deferred_greeters_refund_still_comes_out_of_deposits_and_names_the_greeter():
    plan = _plan("400.00")
    _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead, day_offset=2)

    with _refunds():
        services.cancel_order_greeter(plan.lead, g, user=_admin(), refund=True, reason="x")

    entry = JournalEntry.objects.get(charge__kind=Charge.Kind.REFUND)
    assert entry.greeter_id == g.pk
    assert _lines(entry) == {
        Account.CASH: (ZERO, Decimal("100.00")),
        Account.CUSTOMER_DEPOSITS: (Decimal("100.00"), ZERO),
    }


def test_a_greeter_refund_off_a_final_bill_names_the_greeter_on_every_entry():
    plan = _plan("0.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, day_offset=3)
    plan.charges.create(
        kind=Charge.Kind.FINAL,
        amount=Decimal("150.00"),
        overtime_amount=Decimal("50.00"),
        overtime_gratuity=Decimal("10.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_fin",
        idempotency_key="seed-fin",
    )
    ledger.post_capture(
        lead=plan.lead,
        amount=Decimal("150.00"),
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="cap-fin",
    )

    with _refunds():
        services.refund_payment(
            plan, Decimal("100.00"), memo="Refund: Greeter", order_only=True, greeter=g
        )

    entries = JournalEntry.objects.filter(kind=JournalEntry.Kind.REFUND_ISSUED)
    assert entries.count() == 2  # the overtime part, then the balance part
    assert {e.greeter_id for e in entries} == {g.pk}


def test_cancelling_the_last_trip_refunds_a_recognised_greeter_against_refunds():
    plan = _plan("600.00")
    no_show = _trip(plan.lead, "200.00", days=-2)
    Reservation.objects.filter(pk=no_show.pk).update(
        trip_status=Reservation.TripStatus.NO_SHOW, booked_total=Decimal("200.00")
    )
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead)
    ledger.recognize_greeter(g)
    g.refresh_from_db()
    share = services.cancel_shares(plan.lead).greeters[g.pk]
    assert share > 0

    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="Event off")

    entry = JournalEntry.objects.get(greeter=g, kind=JournalEntry.Kind.REFUND_ISSUED)
    assert _lines(entry) == {Account.CASH: (ZERO, share), Account.REFUNDS: (share, ZERO)}
    assert entry.reservation_id is None


def test_the_whole_order_cancel_with_a_recognised_greeter_leaves_the_books_square():
    plan = _plan("400.00")
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead)
    recognize_due_revenue()

    with _refunds():
        result = services.cancel_trips(plan.lead, [a], user=_admin(), reason="Event off")

    assert result.order_cancelled is True
    balances = ledger.order_balances(plan.lead)
    assert balances["collected"] == ZERO
    assert balances["deferred"] == ZERO
    assert balances["ar"] == ZERO
    # Everything recognised was given back through Refunds.
    assert balances["refunded"] == balances["recognized"] == Decimal("100.00")
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED


@pytest.fixture
def _no_la(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


def test_restoring_a_recognised_greeter_is_refused_and_leaves_the_books_as_they_were(_no_la):
    plan = _plan("400.00")
    plan.stripe_customer_id, plan.stripe_payment_method_id = "cus_1", "pm_1"
    plan.save()
    a = _trip(plan.lead, "300.00", days=3)
    g = _greeter(plan.lead)
    recognize_due_revenue()
    with _refunds():
        services.cancel_trips(plan.lead, [a], user=_admin(), reason="Event off")
    before = (ledger.order_balances(plan.lead), JournalEntry.objects.filter(lead=plan.lead).count())

    with (
        patch.object(stripe.PaymentIntent, "create") as create,
        pytest.raises(services.PaymentError, match="revenue was already booked"),
    ):
        services.restore_trip(
            Lead.objects.get(pk=plan.lead.pk), a, user=_admin(), charge=True, greeter_ids=[g.pk]
        )

    create.assert_not_called()
    after = (ledger.order_balances(plan.lead), JournalEntry.objects.filter(lead=plan.lead).count())
    assert after == before
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.REVERSED
    assert recognize_due_revenue() == 0
    assert _recognitions(g).count() == 1


# --- repricing a greeter after its revenue is booked (final review I3) -------------------


def _row(amount, **over) -> dict:
    return {"pricing": "fixed", "amount": str(amount), "firstName": "Ana", **over}


def _greeter_revenue(g) -> Decimal:
    """What the books hold as this greeter's revenue: every Recognized revenue line on an
    entry that names it, credits less debits."""
    from django.db.models import Sum

    from apps.payments.models import JournalLine

    agg = JournalLine.objects.filter(
        entry__greeter=g, account=Account.RECOGNIZED_REVENUE
    ).aggregate(c=Sum("credit"), d=Sum("debit"))
    return (agg["c"] or ZERO) - (agg["d"] or ZERO)


def _square(lead) -> bool:
    from django.db.models import Sum

    from apps.payments.models import JournalLine

    agg = JournalLine.objects.filter(entry__lead=lead).aggregate(c=Sum("credit"), d=Sum("debit"))
    return agg["c"] == agg["d"]


def _recognised(collected="400.00", amount="100.00"):
    plan = _plan(collected)
    _trip(plan.lead)
    g = _greeter(plan.lead, amount=amount)
    recognize_due_revenue()
    g.refresh_from_db()
    assert g.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    return plan, g


def _adjustments(g):
    return JournalEntry.objects.filter(greeter=g, kind=JournalEntry.Kind.ADJUSTMENT)


def test_raising_a_recognised_greeter_books_the_raise():
    from apps.reservations import greeters

    plan, g = _recognised()

    out = greeters.update_greeter(g, _row("150"), user=None)

    g.refresh_from_db()
    assert g.recognized_amount == out.recognized_amount == Decimal("150.00")
    assert _greeter_revenue(g) == g.recognized_amount
    [entry] = _adjustments(g)
    assert entry.idempotency_key == f"recognize-greeter-{g.pk}-adj1"
    assert entry.reservation_id is None and entry.lead_id == plan.lead.pk
    # Deferred first, as recognition draws.
    assert _lines(entry) == {
        Account.RECOGNIZED_REVENUE: (ZERO, Decimal("50.00")),
        Account.CUSTOMER_DEPOSITS: (Decimal("50.00"), ZERO),
    }
    balances = ledger.order_balances(plan.lead)
    assert balances["recognized"] == Decimal("150.00")
    assert balances["deferred"] == Decimal("250.00")
    assert _square(plan.lead)


def test_a_raise_with_no_deferred_money_is_owed_until_the_pay_link_clears_it():
    from apps.reservations import greeters

    plan, g = _recognised(collected="100.00")

    greeters.update_greeter(g, _row("150"), user=None)

    assert ledger.order_balances(plan.lead)["ar"] == Decimal("50.00")
    ledger.post_capture(
        lead=plan.lead,
        amount=Decimal("50.00"),
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="greeter-pay-link",
    )
    balances = ledger.order_balances(plan.lead)
    assert (balances["ar"], balances["deferred"]) == (ZERO, ZERO)
    assert balances["recognized"] == Decimal("150.00")
    assert _square(plan.lead)


def test_lowering_a_recognised_greeter_gives_back_receivables_first_then_deposits():
    from apps.reservations import greeters

    plan, g = _recognised(collected="140.00", amount="200.00")  # $140 deferred, $60 A/R
    assert ledger.order_balances(plan.lead)["ar"] == Decimal("60.00")

    greeters.update_greeter(g, _row("120"), user=None)

    g.refresh_from_db()
    assert g.recognized_amount == Decimal("120.00") == _greeter_revenue(g)
    assert _lines(_adjustments(g).get()) == {
        Account.RECOGNIZED_REVENUE: (Decimal("80.00"), ZERO),
        Account.ACCOUNTS_RECEIVABLE: (ZERO, Decimal("60.00")),
        Account.CUSTOMER_DEPOSITS: (ZERO, Decimal("20.00")),
    }
    balances = ledger.order_balances(plan.lead)
    assert (balances["ar"], balances["deferred"]) == (ZERO, Decimal("20.00"))
    assert balances["recognized"] == Decimal("120.00")
    assert _square(plan.lead)


def test_raising_then_lowering_numbers_each_true_up_and_ends_on_the_price():
    from apps.reservations import greeters

    plan, g = _recognised()

    greeters.update_greeter(g, _row("150"), user=None)
    greeters.update_greeter(Greeter.objects.get(pk=g.pk), _row("90"), user=None)

    g.refresh_from_db()
    assert [e.idempotency_key for e in _adjustments(g).order_by("pk")] == [
        f"recognize-greeter-{g.pk}-adj1",
        f"recognize-greeter-{g.pk}-adj2",
    ]
    assert g.recognized_amount == Decimal("90.00") == _greeter_revenue(g)
    assert ledger.order_balances(plan.lead)["recognized"] == Decimal("90.00")
    assert _square(plan.lead)


def test_an_edit_that_leaves_the_price_alone_posts_nothing():
    from apps.reservations import greeters

    plan, g = _recognised()

    greeters.update_greeter(g, _row("100", firstName="Bo", notes="Door 3"), user=None)
    greeters.update_greeter(
        Greeter.objects.get(pk=g.pk),
        {"pricing": "hourly", "rate": "50", "hours": "2", "firstName": "Bo"},
        user=None,
    )

    assert not _adjustments(g).exists()
    g.refresh_from_db()
    assert g.recognized_amount == Decimal("100.00") == _greeter_revenue(g)


def test_the_true_up_is_idempotent_at_the_same_price():
    from apps.reservations import greeters

    plan, g = _recognised()
    greeters.update_greeter(g, _row("150"), user=None)

    assert ledger.true_up_greeter(Greeter.objects.get(pk=g.pk)) is None
    assert _adjustments(g).count() == 1


def test_a_deferred_greeter_is_never_trued_up():
    """Before its date the nightly recognition books whatever it then costs."""
    from apps.reservations import greeters

    plan = _plan("400.00")
    _trip(plan.lead)
    g = _greeter(plan.lead, day_offset=3)

    greeters.update_greeter(g, _row("150"), user=None)

    assert not JournalEntry.objects.filter(greeter=g).exists()
    assert ledger.true_up_greeter(Greeter.objects.get(pk=g.pk)) is None


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_a_true_up_that_fails_undoes_the_price_change(restore_seeded_rows):
    from apps.reservations import greeters

    plan, g = _recognised()

    with patch("apps.payments.ledger.post_entry", side_effect=ledger.LedgerError("boom")):
        with pytest.raises(ledger.LedgerError):
            greeters.update_greeter(g, _row("150"), user=None)

    g.refresh_from_db()
    assert g.amount == Decimal("100.00")
    assert g.recognized_amount == Decimal("100.00") == _greeter_revenue(g)
