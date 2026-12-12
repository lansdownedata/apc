"""A LimoAnywhere history order is never acted on (APC-146): no job, queue, message or
QuickBooks push reaches it, while an ordinary order beside it still does."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.billing.factories import AccountGroupFactory
from apps.dispatch import monitoring
from apps.dispatch.board_filters import BoardFilters
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment, DispatchAlertConfig
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.messaging import events, rules
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.payments import holds, qbo_bills, tasks
from apps.payments.models import AffiliatePayable, PaymentPlan
from apps.payments.reports import _open_balance_leads, unpaid_deposit_leads
from apps.reports.ranges import DateRange
from apps.reservations import processing
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation
from apps.tasks import jobs
from apps.tasks import reports as task_reports
from apps.tasks import services as task_services
from apps.tasks.models import Task, TaskConfig

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db
S = Reservation.TripStatus


@pytest.fixture
def history():
    VehicleTypeFactory(name="Luxury Sedans")
    user = UserFactory()
    apply_all(preview([trip_pair("50001", -3)], user=user), user)
    lead = Lead.objects.get(imported_history=True)
    return lead, lead.reservations.get()


@pytest.fixture
def control():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead, pickup_date=timezone.localdate() - timedelta(days=3), trip_status=S.DONE
    )
    return lead, trip


def _ids(rows):
    return {getattr(r, "pk", r) for r in rows}


def test_no_balance_charge(history, control):
    for lead, _ in (history, control):
        PaymentPlan.objects.create(
            lead=lead,
            deposit_pct=50,
            balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
            stripe_payment_method_id="pm_test",
        )
    with patch("apps.payments.services.charge_balance") as charge:
        tasks.charge_due_balances()
    charged = {call.args[0].lead_id for call in charge.call_args_list}
    assert history[0].pk not in charged


def test_no_revenue_recognised(history, control):
    with patch("apps.payments.ledger.recognize_reservation") as recognise:
        tasks.recognize_due_revenue()
    recognised = {call.args[0].pk for call in recognise.call_args_list}
    assert recognised == {control[1].pk}


def test_no_vendor_bill_pushed(history, control):
    AffiliatePayable.objects.update(invoice_amount=Decimal("1200.00"))
    assignment = AssignmentFactory(reservation=control[1], status=Assignment.Status.CONFIRMED)
    AffiliatePayable.objects.create(
        assignment=assignment,
        expected_amount=Decimal("10.00"),
        invoice_amount=Decimal("10.00"),
        status=AffiliatePayable.Status.PAID,
    )
    billed = {p.assignment.reservation_id for p in qbo_bills._billable()}
    assert billed == {control[1].pk}


def test_not_on_the_unpaid_deposit_report(history, control):
    today = timezone.localdate()
    rng = DateRange(today - timedelta(days=30), today + timedelta(days=30), "custom", True)
    leads = _ids(unpaid_deposit_leads(today, rng))
    assert control[0].pk in leads and history[0].pk not in leads


def test_a_live_imported_order_is_not_on_the_unpaid_deposit_report(control):
    VehicleTypeFactory(name="Luxury Sedans")
    user = UserFactory()
    apply_all(preview([trip_pair("50009", 5)], user=user), user)
    live = Lead.objects.get(imported_run__isnull=False)
    assert live.imported_history is False
    assert live.pk not in _ids(unpaid_deposit_leads())


def test_not_on_the_open_balance_list(history, control):
    for lead, _ in (history, control):
        PaymentPlan.objects.create(
            lead=lead,
            deposit_pct=50,
            deposit_status=PaymentPlan.DepositStatus.PAID,
            balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
        )
    leads = _ids(_open_balance_leads())
    assert control[0].pk in leads and history[0].pk not in leads


def test_not_monitored_by_dispatch(history, control):
    for _, trip in (history, control):
        Reservation.objects.filter(pk=trip.pk).update(
            pickup_date=timezone.localdate(), trip_status=S.UNASSIGNED
        )
    trips = _ids(monitoring._monitored_trips(DispatchAlertConfig.load(), timezone.now()))
    assert control[1].pk in trips and history[1].pk not in trips


def test_no_tasks(history, control):
    config = TaskConfig.load()
    entering = jobs._entering(config, timezone.now())
    assert history[0].pk not in entering
    task_services.ensure_tasks(Lead.objects.get(pk=history[0].pk))
    assert not Task.objects.filter(lead=history[0]).exists()


def test_not_on_the_review_report(history, control):
    now = timezone.now()
    rows = task_reports.review_report_rows(now - timedelta(days=30), now)
    assert all(history[0].contact.name not in str(row) for row in rows)


def test_no_cleaning_hold(history, control):
    for _, trip in (history, control):
        Reservation.objects.filter(pk=trip.pk).update(
            pickup_date=timezone.localdate() + timedelta(days=1), trip_status=S.ASSIGNED
        )
    with patch.object(holds, "HELD", holds.Q(pk__isnull=False)):
        leads = _ids(holds._candidates(timezone.now(), lead_hours=72))
    assert history[0].pk not in leads


def test_not_in_the_processing_queues(history, control):
    ready = _ids(processing._base(processing.Filters()))
    assert control[1].pk in ready and history[1].pk not in ready
    bills = _ids(processing._bill_queryset())
    assert history[1].pk not in bills


def test_not_ready_to_invoice_or_missing_a_po(history, control):
    from apps.billing.invoices import BillingFilters, ready_queryset
    from apps.billing.reports import missing_po_rows

    group = AccountGroupFactory(po_required=True)
    Lead.objects.filter(pk__in=[history[0].pk, control[0].pk]).update(billing_group=group)
    trips = _ids(ready_queryset(BillingFilters()))
    assert history[1].pk not in trips
    today = timezone.localdate()
    rng = DateRange(today - timedelta(days=30), today + timedelta(days=30), "custom", True)
    rows = missing_po_rows(rng, timezone.now())
    assert str(control[0].pk) in {r.id for r in rows}
    assert str(history[0].pk) not in {r.id for r in rows}


def test_not_on_the_dispatch_board(history, control):
    day = timezone.localdate() - timedelta(days=3)
    from apps.dispatch.selectors import board_trips

    trips = _ids(board_trips(BoardFilters(view="day", start=day, end=day, anchor=day)))
    assert control[1].pk in trips and history[1].pk not in trips


def test_no_message_is_queued_or_sent(history, control):
    lead, trip = history
    assert events.emit("all_trips_done", lead) == []
    events.schedule_dates(lead)
    events.reschedule_trip(trip)
    assert not TouchPoint.objects.filter(lead=lead).exists()
    # A switched-on row: a row that is off skips as disabled before the order is read.
    row = MessageTemplate.objects.live().filter(enabled=True).first()
    tp = TouchPoint.objects.create(
        lead=lead, reservation=trip, kind=row.key, message=row, scheduled_for=timezone.now()
    )
    assert rules.check(tp, row, master=True) == ("skip", rules.HISTORY)


PAYMENT_ROWS = {
    "card_payment_receipt": "card_charged",
    "refund_notice": "refund_issued",
    "trip_cancelled_customer": "trip_cancelled",
}


def test_the_payment_messages_switched_on_send_nothing_for_a_history_order(history, settings):
    """The three payment rows ship switched off; once signed off and switched on, an order
    closed in LimoAnywhere still hears nothing from them."""
    from apps.messaging import sender

    settings.TOUCHPOINTS_ENABLED = True
    settings.OUTBOUND_ENABLED = True
    lead, trip = history
    rows = {row.key: row for row in MessageTemplate.objects.live().filter(key__in=PAYMENT_ROWS)}
    assert rows.keys() == PAYMENT_ROWS.keys()
    for row in rows.values():
        row.enabled = True
        row.save(update_fields=["enabled", "updated_at"])

    for trigger in PAYMENT_ROWS.values():
        assert events.emit(trigger, lead, trip) == []
    assert not TouchPoint.objects.filter(lead=lead).exists()

    with (
        patch("apps.integrations.podium.send_message") as text,
        patch("apps.notifications.email.deliver_html_email") as mail,
    ):
        for row in rows.values():
            tp = TouchPoint.objects.create(
                lead=lead, reservation=trip, kind=row.key, message=row, scheduled_for=timezone.now()
            )
            assert rules.check(tp, row, master=True) == ("skip", rules.HISTORY)
            assert sender.deliver(tp) is False
    text.assert_not_called()
    mail.assert_not_called()
