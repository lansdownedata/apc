"""Greeter pay (spec 2026-12-11, "Greeter pay"): a greeter with a vendor and pay gets a draft
`AffiliatePayable` when its job is done, through its own trigger, and from there the vendor-bill
flow applies unchanged: record invoice, approve, mark paid, the QuickBooks Bill.

Trip-level: when its trip is processed, whoever covered the trip. Order-level: the day after
its date, from the daily revenue pass."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.audit.models import AuditEntry
from apps.billing.models import QboAccount, QboAccountMapping, SyncState
from apps.core.choices import Account
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.notifications.models import Notification
from apps.payments import ledger, payables, qbo_bills
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import AffiliatePayable, Charge, JournalEntry
from apps.payments.tasks import recognize_due_revenue
from apps.reservations import processing
from apps.reservations.drafts import DraftError
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.greeters import replace_trip_greeters
from apps.reservations.models import Greeter, Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

NY = "America/New_York"
S = Reservation.TripStatus
REQ = "apps.payments.qbo_bills.qbo.request"
REALM = "9341"


@pytest.fixture(autouse=True)
def _quiet(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


@pytest.fixture
def accountant():
    return UserFactory(can_manage_payments=True)


@pytest.fixture
def agent():
    return UserFactory()


_NEW_VENDOR = object()


def _trip(status=S.DONE, *, lead=None, greeter_pay="60.00", vendor=_NEW_VENDOR, **greeter):
    """A trip that ran yesterday, prepaid in full, with one trip-level greeter paid
    `greeter_pay` to `vendor` (a new one by default; None for no vendor)."""
    lead = lead or LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead,
        trip_status=status,
        trip_type="hourly",
        rate=Decimal("200"),
        hours=Decimal("3"),
        min_hours=0,
        pickup_date=timezone.localdate() - timedelta(days=1),
        pickup_time=time(10, 0),
        pickup_timezone=NY,
    )
    GreeterFactory(
        reservation=trip,
        amount=Decimal("100.00"),
        vendor=VendorFactory(name="Meet & Greet Co") if vendor is _NEW_VENDOR else vendor,
        pay_amount=Decimal(greeter_pay),
        **greeter,
    )
    trip.refresh_from_db()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    plan = PaymentPlanFactory(lead=lead, quote_total=trip.line_total)
    plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=trip.line_total,
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=f"pi_full_{trip.pk}",
        idempotency_key=f"bal-{trip.pk}",
    )
    ledger.post_capture(
        lead=lead,
        amount=trip.line_total,
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key=f"paid-{trip.pk}",
    )
    return trip


def _order_greeter(*, day_offset=-1, pay="80.00", vendor=None, lead=None, **over) -> Greeter:
    """An order-level greeter on a booked order, `day_offset` days from today in New York."""
    lead = lead or LeadFactory(status=Lead.Status.BOOKED)
    today = timezone.localdate(timezone=ZoneInfo(NY))
    return GreeterFactory(
        order_level=True,
        lead=lead,
        service_date=today + timedelta(days=day_offset),
        timezone=NY,
        vendor=vendor if vendor is not None else VendorFactory(name="Meet & Greet Co"),
        pay_amount=Decimal(pay),
        **{"amount": Decimal("150.00"), **over},
    )


def _greeter_payable(greeter) -> AffiliatePayable:
    return AffiliatePayable.objects.get(greeter=greeter)


# --- the model ----------------------------------------------------------------------------


def test_a_payable_is_for_an_assignment_or_a_greeter_never_both_nor_neither():
    greeter = _order_greeter()
    assignment = AssignmentFactory(status=Assignment.Status.CONFIRMED)

    with pytest.raises(IntegrityError), transaction.atomic():
        AffiliatePayable.objects.create(expected_amount=Decimal("1"))
    with pytest.raises(IntegrityError), transaction.atomic():
        AffiliatePayable.objects.create(
            assignment=assignment, greeter=greeter, expected_amount=Decimal("1")
        )
    assert AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("1")).pk


def test_vendor_trip_and_order_read_through_whichever_is_set():
    trip = _trip()
    trip_greeter = trip.greeters.get()
    order_greeter = _order_greeter(lead=trip.lead)
    assignment = AssignmentFactory(reservation=trip, status=Assignment.Status.CONFIRMED)

    farm_out = AffiliatePayable(assignment=assignment)
    on_trip = AffiliatePayable(greeter=trip_greeter)
    on_order = AffiliatePayable(greeter=order_greeter)

    assert (farm_out.vendor, farm_out.trip, farm_out.lead) == (assignment.vendor, trip, trip.lead)
    assert (on_trip.vendor, on_trip.trip, on_trip.lead) == (trip_greeter.vendor, trip, trip.lead)
    assert (on_order.vendor, on_order.trip, on_order.lead) == (
        order_greeter.vendor,
        None,
        trip.lead,
    )


# --- trip-level: made when the trip is processed ---------------------------------------------


def test_an_in_house_trip_with_a_paid_greeter_gets_a_greeter_payable_on_processing(agent):
    trip = _trip()
    AssignmentFactory(reservation=trip, in_house=True)
    greeter = trip.greeters.get()

    processing.process(trip, user=agent, expected="0.00")

    payable = _greeter_payable(greeter)
    assert payable.status == AffiliatePayable.Status.DRAFT
    assert payable.expected_amount == Decimal("60.00")
    assert payable.vendor == greeter.vendor
    assert payable.trip == trip
    assert payable.assignment_id is None


def test_an_uncovered_trip_still_pays_its_greeter(agent):
    trip = _trip()

    processing.process(trip, user=agent, expected="0.00")

    assert AffiliatePayable.objects.filter(greeter__reservation=trip).count() == 1


def test_a_farmed_out_trip_and_its_greeter_are_separate_payables(agent):
    trip = _trip()
    assignment = AssignmentFactory(
        reservation=trip, status=Assignment.Status.CONFIRMED, payout=Decimal("420")
    )
    greeter = trip.greeters.get()

    processing.process(trip, user=agent, expected="0.00")

    farm_out = AffiliatePayable.objects.get(assignment=assignment)
    on_greeter = _greeter_payable(greeter)
    assert farm_out.pk != on_greeter.pk
    assert farm_out.expected_amount == Decimal("420.00")
    assert on_greeter.expected_amount == Decimal("60.00")
    assert farm_out.vendor == assignment.vendor and on_greeter.vendor == greeter.vendor


def test_making_greeter_payables_twice_makes_one(agent):
    trip = _trip()
    processing.process(trip, user=agent, expected="0.00")

    again = payables.ensure_greeter_payables(trip.lead)

    assert again == []
    assert AffiliatePayable.objects.filter(greeter__reservation=trip).count() == 1


def test_an_unprocessed_trips_greeter_has_no_payable_yet():
    trip = _trip()

    assert payables.ensure_greeter_payables(trip.lead) == []


@pytest.mark.parametrize(
    "over",
    [{"greeter_pay": "0.00"}, {"vendor": None, "greeter_pay": "60.00"}],
    ids=["unpaid", "no-vendor"],
)
def test_a_greeter_with_no_pay_or_no_vendor_gets_no_payable(agent, over):
    trip = _trip(**over)

    processing.process(trip, user=agent, expected="0.00")

    assert not AffiliatePayable.objects.filter(greeter__reservation=trip).exists()


def test_a_late_cancelled_trips_greeter_is_still_paid(agent):
    trip = _trip(S.LATE_CANCEL)

    processing.process(trip, user=agent, expected="0.00")

    assert AffiliatePayable.objects.filter(greeter__reservation=trip).exists()


def test_a_cancelled_trips_greeter_is_not_paid():
    trip = _trip(S.CANCELLED)
    from apps.reservations.models import TripReview

    TripReview.objects.create(reservation=trip, processed_at=timezone.now())

    assert payables.ensure_greeter_payables(trip.lead) == []
    recognize_due_revenue()
    assert not AffiliatePayable.objects.filter(greeter__reservation=trip).exists()


def test_the_nightly_pass_makes_a_trip_greeter_payable_processing_missed(agent):
    trip = _trip()
    with patch("apps.payments.payables.ensure_greeter_payables", side_effect=RuntimeError("boom")):
        processing.process(trip, user=agent, expected="0.00")
    assert not AffiliatePayable.objects.filter(greeter__reservation=trip).exists()

    recognize_due_revenue()

    payable = AffiliatePayable.objects.get(greeter__reservation=trip)
    assert payable.expected_amount == Decimal("60.00")


def test_the_nightly_pass_never_pays_an_unprocessed_trips_greeter():
    trip = _trip()

    recognize_due_revenue()

    assert not AffiliatePayable.objects.filter(greeter__reservation=trip).exists()


# --- order-level: the day after its date, from the daily pass ------------------------------


def test_an_order_greeter_payable_appears_the_day_after_its_date():
    today = _order_greeter(day_offset=0)
    yesterday = _order_greeter(day_offset=-1)

    recognize_due_revenue()

    assert not AffiliatePayable.objects.filter(greeter=today).exists()
    payable = _greeter_payable(yesterday)
    assert payable.expected_amount == Decimal("80.00")
    assert payable.trip is None and payable.lead == yesterday.lead


def test_the_daily_pass_pays_a_greeter_whose_revenue_was_already_booked():
    greeter = _order_greeter(
        revenue_status=Reservation.RevenueStatus.RECOGNIZED, recognized_at=timezone.now()
    )

    recognize_due_revenue()
    recognize_due_revenue()

    assert AffiliatePayable.objects.filter(greeter=greeter).count() == 1


def test_a_free_greeter_with_pay_is_still_paid():
    greeter = _order_greeter(amount=Decimal("0.00"))

    recognize_due_revenue()

    assert _greeter_payable(greeter).expected_amount == Decimal("80.00")


def test_a_refunded_greeter_gets_no_payable():
    greeter = _order_greeter(
        cancelled_at=timezone.now(), revenue_status=Reservation.RevenueStatus.REVERSED
    )

    recognize_due_revenue()

    assert not AffiliatePayable.objects.filter(greeter=greeter).exists()


@pytest.mark.parametrize(("pay", "paid"), [("80.00", True), ("0.00", False)])
def test_a_kept_late_cancel_is_paid_only_if_its_pay_was_left_in_place(pay, paid):
    greeter = _order_greeter(pay=pay, cancelled_at=timezone.now())

    recognize_due_revenue()

    assert AffiliatePayable.objects.filter(greeter=greeter).exists() is paid


@pytest.mark.parametrize(
    "lead_over",
    [{"status": Lead.Status.QUOTED}, {"imported_history": True}],
    ids=["unbooked", "history"],
)
def test_an_unbooked_or_history_order_greeter_gets_no_payable(lead_over):
    greeter = _order_greeter(lead=LeadFactory(**{"status": Lead.Status.BOOKED, **lead_over}))

    recognize_due_revenue()

    assert not AffiliatePayable.objects.filter(greeter=greeter).exists()


def test_one_failing_order_never_stops_the_daily_pass():
    first = _order_greeter()
    second = _order_greeter()
    real = payables.ensure_greeter_payables

    def flaky(lead):
        if lead.pk == first.lead_id:
            raise RuntimeError("boom")
        return real(lead)

    with patch("apps.payments.payables.ensure_greeter_payables", side_effect=flaky):
        recognize_due_revenue()

    assert AffiliatePayable.objects.filter(greeter=second).exists()


# --- the vendor-bill flow on a greeter payable -------------------------------------------------


def test_record_invoice_approve_and_mark_paid_work_on_a_greeter_payable(accountant):
    trip = _trip()
    greeter = trip.greeters.get()
    processing.process(trip, user=UserFactory(), expected="0.00")
    payable = _greeter_payable(greeter)

    payables.record_invoice(payable, user=accountant, number="G-12", amount=Decimal("65.00"))
    with pytest.raises(payables.PayableError, match="note"):
        payables.approve(payable, user=accountant)
    payables.approve(payable, user=accountant, note="Waited an extra half hour")
    payables.mark_paid(payable, user=accountant, method=AffiliatePayable.Method.ZELLE)

    payable.refresh_from_db()
    assert payable.status == AffiliatePayable.Status.PAID
    accrued = JournalEntry.objects.get(idempotency_key=f"payable{payable.pk}-accrue")
    assert (accrued.reservation, accrued.greeter, accrued.lead) == (trip, greeter, trip.lead)
    assert "Meet & Greet Co invoice G-12" in accrued.memo
    lines = {(line.account, line.debit, line.credit) for line in accrued.lines.all()}
    assert lines == {
        (Account.VENDOR_COST, Decimal("65.00"), Decimal("0.00")),
        (Account.VENDOR_PAYABLE, Decimal("0.00"), Decimal("65.00")),
    }
    assert JournalEntry.objects.filter(idempotency_key=f"payable{payable.pk}-paid").exists()


def test_an_order_greeters_bill_posts_on_the_order_and_names_the_greeter(accountant):
    greeter = _order_greeter()
    recognize_due_revenue()
    payable = _greeter_payable(greeter)

    payables.record_invoice(payable, user=accountant, number="", amount=Decimal("80.00"))
    payables.approve(payable, user=accountant)

    entry = JournalEntry.objects.get(idempotency_key=f"payable{payable.pk}-accrue")
    assert (entry.reservation, entry.greeter, entry.lead) == (None, greeter, greeter.lead)


def test_a_draft_greeter_payable_follows_its_pay_until_approved(accountant):
    greeter = _order_greeter()
    recognize_due_revenue()
    payable = _greeter_payable(greeter)
    greeter.pay_amount = Decimal("90.00")
    greeter.save()

    payables.record_invoice(payable, user=accountant, number="", amount=Decimal("90.00"))

    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("90.00")
    payables.approve(payable, user=accountant)
    greeter.pay_amount = Decimal("10.00")
    greeter.save()
    payable.refresh_from_db()
    assert payable.expected_amount == Decimal("90.00")


def test_the_payable_endpoints_take_a_greeter_payable(client, accountant):
    greeter = _order_greeter()
    recognize_due_revenue()
    payable = _greeter_payable(greeter)
    client.force_login(accountant)

    invoiced = client.post(
        reverse("payable_invoice", args=[payable.pk]),
        {"invoice_number": "G-1", "invoice_amount": "80.00"},
    )
    approved = client.post(reverse("payable_approve", args=[payable.pk]))
    paid = client.post(reverse("payable_paid", args=[payable.pk]), {"method": "check"})

    assert [r.status_code for r in (invoiced, approved, paid)] == [200, 200, 200]
    assert paid.json()["payable"]["stage"] == "paid"


def test_greeter_payables_count_on_the_vendors_open_payables_with_flat_queries():
    vendor = VendorFactory()
    farm_out = AssignmentFactory(
        reservation=ReservationFactory(pickup_date=date(2026, 12, 1)),
        vendor=vendor,
        status=Assignment.Status.CONFIRMED,
    )
    AffiliatePayable.objects.create(assignment=farm_out, expected_amount=Decimal("100"))
    trip_greeter = GreeterFactory(
        reservation=ReservationFactory(pickup_date=date(2026, 12, 3)),
        vendor=vendor,
        pay_amount=Decimal("40"),
    )
    AffiliatePayable.objects.create(greeter=trip_greeter, expected_amount=Decimal("40"))
    order_greeter = _order_greeter(vendor=vendor)
    AffiliatePayable.objects.create(greeter=order_greeter, expected_amount=Decimal("80"))

    with CaptureQueriesContext(connection) as ctx:
        rows = payables.vendor_payables(vendor)
        labels = [(p.lead.quote_no, p.lead.contact.name, p.trip, p.vendor.name) for p in rows]

    assert len(ctx.captured_queries) == 1
    assert len(labels) == 3
    assert [p.assignment_id or p.greeter_id for p in rows] == [
        farm_out.pk,
        trip_greeter.pk,
        order_greeter.pk,
    ]


def test_the_vendor_page_lists_a_greeter_payable(client):
    vendor = VendorFactory()
    trip_greeter = GreeterFactory(vendor=vendor, pay_amount=Decimal("40"))
    order_greeter = _order_greeter(vendor=vendor)
    AffiliatePayable.objects.create(greeter=trip_greeter, expected_amount=Decimal("40"))
    AffiliatePayable.objects.create(greeter=order_greeter, expected_amount=Decimal("80"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    response = client.get(reverse("vendor_detail", args=[vendor.pk]))

    body = response.content.decode()
    assert response.status_code == 200
    assert "2 open" in body
    assert f"?trip={trip_greeter.reservation_id}" in body
    assert reverse("lead_detail", args=[order_greeter.lead_id]) in body


def test_a_greeter_payable_is_filed_on_its_order_trip_and_vendor_in_history():
    trip = _trip()
    greeter = trip.greeters.get()

    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("60"))

    entry = AuditEntry.objects.get(content_type__model="affiliatepayable", object_id=payable.pk)
    assert (entry.trip_id, entry.order_id, entry.profile) == (
        trip.pk,
        trip.lead_id,
        f"vendor:{greeter.vendor_id}",
    )


def test_a_trip_greeter_with_a_vendor_bill_cannot_be_removed_from_the_trip():
    trip = _trip()
    greeter = trip.greeters.get()
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("60"))

    with pytest.raises(DraftError, match="vendor bill"):
        replace_trip_greeters(trip, [])

    assert Greeter.objects.filter(pk=greeter.pk).exists()


def test_an_order_greeter_with_a_vendor_bill_cannot_be_removed():
    from apps.reservations.greeters import GreeterRefused, remove_greeter

    greeter = _order_greeter(lead=LeadFactory(status=Lead.Status.LOST))
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))

    with pytest.raises(GreeterRefused, match="vendor bill"):
        remove_greeter(greeter)


def test_a_vendor_paying_a_greeter_cannot_be_deleted_and_the_admin_says_so(admin_client):
    greeter = _order_greeter()

    response = admin_client.post(
        reverse("admin:vendors_vendor_delete", args=[greeter.vendor_id]), {"post": "yes"}
    )

    assert response.status_code == 200
    assert "protected" in response.content.decode().lower()
    assert greeter.vendor.__class__.objects.filter(pk=greeter.vendor_id).exists()


def test_undoing_an_import_takes_its_greeter_payables_with_it():
    from apps.imports.la_import import _delete_orders

    greeter = _order_greeter()
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))

    _delete_orders([greeter.lead_id])

    assert not Lead.objects.filter(pk=greeter.lead_id).exists()
    assert not AffiliatePayable.objects.exists()


# --- QuickBooks ----------------------------------------------------------------------------------


@pytest.fixture
def connected():
    with (
        patch("apps.payments.qbo_bills.qbo.is_connected", return_value=True),
        patch("apps.billing.qbo_sync.qbo.is_connected", return_value=True),
        patch("apps.billing.qbo_sync.current_realm", return_value=REALM),
    ):
        yield


def _account(qbo_id, name, kind="Expense"):
    return QboAccount.objects.get_or_create(
        realm_id=REALM, qbo_id=qbo_id, defaults={"name": name, "account_type": kind}
    )[0]


def _map(*, greeter=True):
    config = QboAccountMapping.load()
    config.bills_from = date(2026, 10, 1)
    config.expense_account = _account("70", "Subcontracted transportation", "Cost of Goods Sold")
    config.payment_account = _account("35", "Checking", "Bank")
    config.greeter_expense_account = _account("71", "Greeter services") if greeter else None
    config.save()
    return config


def _linked_vendor():
    return VendorFactory(
        name="Meet & Greet Co",
        qbo_id="56",
        qbo_sync_token="0",
        qbo_realm_id=REALM,
        qbo_sync_state=SyncState.SYNCED,
    )


def _approved_greeter_payable(*, order_level=False, **extra) -> AffiliatePayable:
    """Approved at 11:30 PM ET on Oct 20 (already Oct 21 in UTC), invoice $65."""
    vendor = _linked_vendor()
    if order_level:
        greeter = GreeterFactory(
            order_level=True,
            service_date=date(2026, 10, 20),
            timezone=NY,
            vendor=vendor,
            pay_amount=Decimal("60"),
        )
    else:
        greeter = GreeterFactory(
            reservation=ReservationFactory(pickup_date=date(2026, 10, 20), pickup_timezone=NY),
            vendor=vendor,
            pay_amount=Decimal("60"),
        )
    received = datetime(2026, 10, 21, 3, 30, tzinfo=UTC)
    return AffiliatePayable.objects.create(
        greeter=greeter,
        expected_amount=Decimal("60"),
        invoice_amount=Decimal("65"),
        invoice_number="G-12",
        invoice_received_at=received,
        approved_at=received,
        approval_note="Waited longer",
        status=AffiliatePayable.Status.APPROVED,
        **extra,
    )


def _bill(total=65.0):
    return {
        "Bill": {
            "Id": "145",
            "SyncToken": "0",
            "DocNumber": "G-12",
            "VendorRef": {"value": "56"},
            "TotalAmt": total,
        }
    }


@pytest.mark.parametrize("order_level", [False, True], ids=["trip", "order"])
def test_a_greeter_bill_posts_to_the_greeter_expense_account(connected, order_level):
    _map()
    payable = _approved_greeter_payable(order_level=order_level)

    with patch(REQ, return_value=_bill()) as req:
        assert qbo_bills.push_bill(payable) is True

    body = req.call_args.kwargs["json"]
    assert body["VendorRef"] == {"value": "56"}
    assert body["TxnDate"] == "2026-10-20"  # the greeter's own day, not UTC's Oct 21
    (line,) = body["Line"]
    assert line["Amount"] == 65.0
    assert line["AccountBasedExpenseLineDetail"]["AccountRef"] == {"value": "71"}
    if order_level:
        assert line["Description"] == (
            f"{payable.lead.quote_no} greeter Oct 20, 2026 (approved: Waited longer)"
        )
    else:
        assert line["Description"] == (
            f"{payable.trip.reference} greeter (approved: Waited longer)"
        )
    assert payable.lead.quote_no in body["PrivateNote"]


def test_a_greeter_bill_is_refused_with_a_sentence_until_its_account_is_mapped(connected):
    _map(greeter=False)
    payable = _approved_greeter_payable()

    with patch(REQ) as req:
        assert qbo_bills.push_bill(payable) is False

    req.assert_not_called()
    payable.refresh_from_db()
    assert payable.qbo_sync_state == SyncState.ERROR
    assert payable.qbo_sync_error == (
        "Map a QuickBooks expense account for greeters in Settings → QuickBooks first."
    )


def test_the_run_holds_greeter_bills_without_their_account_and_sends_the_rest(connected):
    _map(greeter=False)
    greeter_payable = _approved_greeter_payable()
    assignment = AssignmentFactory(
        reservation=ReservationFactory(pickup_timezone=NY),
        vendor=greeter_payable.vendor,
        status=Assignment.Status.CONFIRMED,
        payout=Decimal("65"),
    )
    farm_out = AffiliatePayable.objects.create(
        assignment=assignment,
        expected_amount=Decimal("65"),
        invoice_amount=Decimal("65"),
        status=AffiliatePayable.Status.APPROVED,
        approved_at=datetime(2026, 10, 21, 3, 30, tzinfo=UTC),
    )

    with patch(REQ, return_value=_bill()) as req:
        qbo_bills.sync_pending()
        qbo_bills.sync_pending()

    assert req.call_count == 1  # the farm-out's bill only
    greeter_payable.refresh_from_db()
    farm_out.refresh_from_db()
    assert farm_out.qbo_sync_state == SyncState.SYNCED
    assert greeter_payable.qbo_sync_state == SyncState.ERROR
    assert "greeters" in greeter_payable.qbo_sync_error
    (alert,) = Notification.objects.all()
    assert alert.title == "Greeter bills can't go to QuickBooks yet"


def test_a_vendor_with_only_a_greeter_bill_is_pushed():
    vendor = VendorFactory()
    greeter = _order_greeter(vendor=vendor)
    AffiliatePayable.objects.create(
        greeter=greeter,
        expected_amount=Decimal("80"),
        invoice_amount=Decimal("80"),
        status=AffiliatePayable.Status.APPROVED,
        approved_at=timezone.now(),
    )

    assert list(qbo_bills.pending_vendors(REALM, date(2026, 10, 1))) == [vendor]


def test_a_paid_greeter_bill_gets_its_payment(connected):
    _map()
    payable = _approved_greeter_payable(
        paid_at=datetime(2026, 10, 24, 15, 0, tzinfo=UTC),
        paid_method=AffiliatePayable.Method.CHECK,
    )
    AffiliatePayable.objects.filter(pk=payable.pk).update(
        status=AffiliatePayable.Status.PAID,
        qbo_id="145",
        qbo_sync_token="0",
        qbo_realm_id=REALM,
        qbo_sync_state=SyncState.SYNCED,
    )
    payment = {
        "BillPayment": {"Id": "190", "SyncToken": "0", "VendorRef": {"value": "56"}, "TotalAmt": 65}
    }

    with patch(REQ, return_value=payment) as req:
        assert qbo_bills.push_payment(payable) is True

    body = req.call_args.kwargs["json"]
    assert body["TotalAmt"] == 65.0
    assert "greeter" in body["PrivateNote"].lower()


# --- where staff act on a greeter's bill (Task 12) ----------------------------------------


def _processed(trip):
    from apps.reservations.models import TripReview

    TripReview.objects.update_or_create(reservation=trip, defaults={"processed_at": timezone.now()})
    return trip


def test_the_trip_pane_lists_a_trip_greeters_bill_with_its_actions(client):
    trip = _processed(_trip(first_name="Ana", last_name="Diaz"))
    payable = AffiliatePayable.objects.create(
        greeter=trip.greeters.get(), expected_amount=Decimal("60")
    )
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("trip_review_trip", args=[trip.pk])).content.decode()

    assert "Greeter: Ana Diaz" in body
    assert f'data-greeter-payable="{payable.pk}"' in body
    for name in ("payable_invoice", "payable_approve", "payable_paid"):
        assert reverse(name, args=[payable.pk]) in body


def test_the_order_page_lists_an_order_greeters_bill_with_its_actions(client):
    greeter = _order_greeter(first_name="Bo", last_name="Lee")
    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("order_detail", args=[greeter.lead_id])).content.decode()

    assert f'data-greeter-payable="{payable.pk}"' in body
    for name in ("payable_invoice", "payable_approve", "payable_paid"):
        assert reverse(name, args=[payable.pk]) in body


def test_the_order_page_shows_an_order_greeters_pay_and_what_we_keep(client):
    greeter = _order_greeter(pay="80.00", amount=Decimal("150.00"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("order_detail", args=[greeter.lead_id])).content.decode()

    assert "data-greeter-margin" in body
    assert "Meet &amp; Greet Co" in body
    assert "$80.00" in body
    assert "$70.00" in body


def test_the_vendor_page_labels_greeter_bills():
    vendor = VendorFactory()
    greeter = _order_greeter(vendor=vendor)
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    from django.test import Client

    client = Client()
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("vendor_detail", args=[vendor.pk])).content.decode()

    assert "Greeter bill" in body


def test_needs_vendor_bill_lists_greeter_bills_under_their_vendor():
    vendor = VendorFactory(name="Meet & Greet Co")
    trip = _processed(_trip(vendor=vendor, first_name="Ana", last_name="Diaz"))
    on_trip = AffiliatePayable.objects.create(
        greeter=trip.greeters.get(), expected_amount=Decimal("60")
    )
    on_order = AffiliatePayable.objects.create(
        greeter=_order_greeter(vendor=vendor, day_offset=-2), expected_amount=Decimal("80")
    )

    [group] = processing.vendor_bills(processing.Filters.from_query({"view": "bills"}))

    assert group.vendor == vendor
    assert [row.payable.pk for row in group.trips] == [on_order.pk, on_trip.pk]  # oldest first
    assert group.expected_total == Decimal("140.00")
    assert processing.vendor_bill_count() == 2


def test_needs_vendor_bill_drops_a_greeter_bill_once_its_invoice_is_in(accountant):
    greeter = _order_greeter()
    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    payables.record_invoice(payable, user=accountant, number="G-1", amount=Decimal("80"))

    assert processing.vendor_bills(processing.Filters.from_query({"view": "bills"})) == []
    assert processing.vendor_bill_count() == 0


def test_needs_vendor_bill_renders_a_greeter_row(client):
    vendor = VendorFactory(name="Meet & Greet Co")
    greeter = _order_greeter(vendor=vendor, first_name="Bo", last_name="Lee")
    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))

    body = client.get(reverse("processing") + f"?view=bills&vendor={vendor.pk}").content.decode()

    assert "Greeter: Bo Lee" in body
    assert reverse("payable_invoice", args=[payable.pk]) in body


def test_the_affiliate_exception_lines_count_only_farm_outs_and_greeter_bills_have_their_own():
    from apps.tasks import exceptions

    _processed(_trip())
    AffiliatePayable.objects.create(
        greeter=_order_greeter(), expected_amount=Decimal("80"), status="approved"
    )
    AffiliatePayable.objects.create(greeter=_order_greeter(), expected_amount=Decimal("80"))

    counts = exceptions.counts()

    assert counts["missing_invoices"] == 0
    assert counts["pending_payments"] == 0
    assert counts["greeter_bills"] == processing.vendor_bill_count() == 1
    view = next(v for v in exceptions.VIEWS if v.key == "greeter_bills")
    assert view.url == reverse("processing") + "?view=bills&kind=greeter"


# --- polish round (Task 12 review) --------------------------------------------------------


def _admin_client(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def _farmed_bill(vendor):
    """A processed farmed-out trip whose bill has no invoice yet."""
    trip = _processed(_trip(vendor=None, greeter_pay="0"))
    AssignmentFactory(
        reservation=trip, status=Assignment.Status.CONFIRMED, vendor=vendor, payout=Decimal("90")
    )
    return payables.ensure_payable(trip)


def test_the_order_page_reads_quickbooks_once_however_many_greeters_are_billed(client, settings):
    settings.QBO_CLIENT_ID, settings.QBO_CLIENT_SECRET = "id", "secret"
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(lead=lead)
    AffiliatePayable.objects.create(greeter=_order_greeter(lead=lead), expected_amount=80)
    _admin_client(client)
    url = reverse("order_detail", args=[lead.pk])
    client.get(url)
    with CaptureQueriesContext(connection) as one:
        client.get(url)
    for _ in range(2):
        AffiliatePayable.objects.create(greeter=_order_greeter(lead=lead), expected_amount=80)
    with CaptureQueriesContext(connection) as three:
        body = client.get(url).content.decode()

    assert body.count("data-greeter-payable=") == 3
    assert len(three) == len(one)


def test_approved_greeter_bills_are_greeter_payments_pending_and_match_their_list(client):
    from apps.tasks import exceptions

    vendor = VendorFactory(name="Meet & Greet Co")
    owed = AffiliatePayable.objects.create(
        greeter=_order_greeter(vendor=vendor, first_name="Bo", last_name="Lee"),
        expected_amount=Decimal("80"),
        status="approved",
    )
    AffiliatePayable.objects.create(
        greeter=_order_greeter(vendor=vendor), expected_amount=Decimal("80"), status="paid"
    )
    AffiliatePayable.objects.create(greeter=_order_greeter(vendor=vendor), expected_amount=80)

    counts = exceptions.counts()
    view = next(v for v in exceptions.VIEWS if v.key == "greeter_payments")
    filters = processing.Filters.from_query({"view": "bills", "kind": "greeter_pending"})
    [group] = processing.vendor_bills(filters)

    assert view.label == "Greeter payments pending"
    assert view.url == reverse("processing") + "?view=bills&kind=greeter_pending"
    assert counts["greeter_payments"] == 1 == group.count
    assert [row.payable.pk for row in group.trips] == [owed.pk]
    body = _admin_client(client).get(view.url + f"&vendor={vendor.pk}").content.decode()
    assert f'data-greeter-payable="{owed.pk}"' in body
    assert reverse("payable_paid", args=[owed.pk]) in body


def test_greeter_invoices_missing_lands_on_greeter_bills_only(client):
    from apps.tasks import exceptions

    cars = VendorFactory(name="Capital Coach")
    _farmed_bill(cars)
    greeters = VendorFactory(name="Meet & Greet Co")
    AffiliatePayable.objects.create(greeter=_order_greeter(vendor=greeters), expected_amount=80)

    view = next(v for v in exceptions.VIEWS if v.key == "greeter_bills")
    groups = processing.vendor_bills(
        processing.Filters.from_query({"view": "bills", "kind": "greeter"})
    )

    assert view.url == reverse("processing") + "?view=bills&kind=greeter"
    assert [g.vendor for g in groups] == [greeters]
    assert exceptions.counts()["greeter_bills"] == sum(g.count for g in groups) == 1
    body = _admin_client(client).get(view.url).content.decode()
    assert "Meet &amp; Greet Co" in body and "Capital Coach" not in body
    picker = body[body.index('name="kind"') :]
    assert "Greeter invoices missing (1)" in picker[:1500]


def test_a_vendor_whose_greeter_bills_are_filtered_out_says_the_filters_hid_them(client):
    vendor = VendorFactory(name="Meet & Greet Co")
    AffiliatePayable.objects.create(greeter=_order_greeter(vendor=vendor), expected_amount=80)

    body = (
        _admin_client(client)
        .get(reverse("processing") + f"?view=bills&vendor={vendor.pk}&q=zzz")
        .content.decode()
    )

    assert "None of Meet &amp; Greet Co's bills match these filters." in body
    assert "Nothing waiting from" not in body


def test_the_order_greeters_bill_sits_inside_its_row(client):
    greeter = _order_greeter(first_name="Bo", last_name="Lee")
    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))

    body = (
        _admin_client(client).get(reverse("order_detail", args=[greeter.lead_id])).content.decode()
    )

    row = body[body.index(f'data-order-greeter="{greeter.pk}"') :]
    row = row[: row.index("data-greeter-form-tpl")]
    assert f'data-greeter-payable="{payable.pk}"' in row
    # The bill is part of the greeter's row: one wrapper holds both.
    start = body.rindex("<div", 0, body.index(f'data-order-greeter="{greeter.pk}"'))
    depth, i = 0, start
    while True:
        nxt_open, nxt_close = body.find("<div", i + 1), body.find("</div>", i + 1)
        if nxt_open != -1 and nxt_open < nxt_close:
            depth, i = depth + 1, nxt_open
        elif depth:
            depth, i = depth - 1, nxt_close
        else:
            break
    assert f'data-greeter-payable="{payable.pk}"' in body[start:nxt_close]


def _margin_line(body: str) -> str:
    line = body[body.index("data-greeter-margin") :]
    return line[: line.index("</div>")]


def test_the_margin_line_reads_pay_and_kept_and_flags_a_loss(client):
    greeter = _order_greeter(pay="80.00", amount=Decimal("150.00"))
    url = reverse("order_detail", args=[greeter.lead_id])
    _admin_client(client)

    line = _margin_line(client.get(url).content.decode())
    assert "Pay $80.00 to Meet &amp; Greet Co" in line
    assert "$70.00 kept" in line and "text-emerald-700" in line

    greeter.pay_amount = Decimal("180.00")
    greeter.save()
    line = _margin_line(client.get(url).content.decode())
    assert "-$30.00 kept" in line or "$-30.00 kept" in line
    assert "text-rose-600" in line


def test_a_reversed_greeter_shows_no_kept_margin(client):
    greeter = _order_greeter(
        cancelled_at=timezone.now(), revenue_status=Reservation.RevenueStatus.REVERSED
    )

    body = (
        _admin_client(client).get(reverse("order_detail", args=[greeter.lead_id])).content.decode()
    )

    assert "data-greeter-margin" not in body


def test_a_kept_cancelled_greeter_still_shows_its_margin(client):
    greeter = _order_greeter(cancelled_at=timezone.now())

    body = (
        _admin_client(client).get(reverse("order_detail", args=[greeter.lead_id])).content.decode()
    )

    assert "$70.00 kept" in _margin_line(body)


def test_the_invoice_file_hint_says_the_vendors_invoice(client):
    greeter = _order_greeter()
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))

    body = (
        _admin_client(client).get(reverse("order_detail", args=[greeter.lead_id])).content.decode()
    )

    assert "PDF or photo of the vendor's invoice" in body
    assert "affiliate's invoice" not in body


# --- a refunded greeter's bill (final review M5) -----------------------------------------


def test_refunding_a_greeter_deletes_its_draft_bill_with_no_invoice():
    from apps.reservations.greeters import cancel_greeter

    greeter = _order_greeter()
    recognize_due_revenue()
    assert AffiliatePayable.objects.filter(greeter=greeter).exists()

    cancel_greeter(greeter, user=None, refund=Decimal("150.00"), whole=False)

    assert not AffiliatePayable.objects.filter(greeter=greeter).exists()
    assert processing.greeter_bill_queryset().count() == 0


def test_keeping_a_late_cancelled_greeter_keeps_its_draft_bill():
    from apps.reservations.greeters import cancel_greeter

    greeter = _order_greeter()
    recognize_due_revenue()

    cancel_greeter(greeter, user=None, refund=Decimal("0"), whole=False, keep=True)

    assert AffiliatePayable.objects.filter(greeter=greeter).exists()


def test_refunding_a_greeter_keeps_a_bill_whose_invoice_is_in(accountant):
    from apps.reservations.greeters import cancel_greeter

    greeter = _order_greeter()
    payable = AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    payables.record_invoice(payable, user=accountant, number="G-1", amount=Decimal("80"))

    cancel_greeter(greeter, user=None, refund=Decimal("150.00"), whole=False)

    assert AffiliatePayable.objects.filter(pk=payable.pk).exists()


def test_greeter_invoices_missing_leaves_out_a_reversed_greeters_bill():
    greeter = _order_greeter(revenue_status=Reservation.RevenueStatus.REVERSED)
    AffiliatePayable.objects.create(greeter=greeter, expected_amount=Decimal("80"))
    live = AffiliatePayable.objects.create(greeter=_order_greeter(), expected_amount=Decimal("80"))

    assert list(processing.greeter_bill_queryset()) == [live]
