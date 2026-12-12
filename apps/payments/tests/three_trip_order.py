"""A booked order that grew after booking: the shared fixture for the restore and
allocation tests.

Trip A $300 and trip B $961 were booked (their `booked_total`); trip C $300 was added
afterwards (`booked_total` 0) with a pickup between the two. The deposit and the balance
($780.50 each) both went through, so the order holds $1,561.00 for $1,561.00 of trips."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.leads.models import Lead
from apps.payments import ledger, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reservations import pricing
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation, TripReview


def paid_three_trip_order(days: int = 60):
    """Returns ``(lead, a, b, c)``: A earliest pickup, then C, then B."""
    plan = PaymentPlanFactory(quote_total=Decimal("1561.00"), deposit_pct=50)
    lead = plan.lead
    lead.reservations.all().delete()
    lead.status = Lead.Status.BOOKED
    lead.save(update_fields=["status", "updated_at"])
    trips = []
    for offset, rate, booked in ((0, "300.00", True), (2, "961.00", True), (1, "300.00", False)):
        when = timezone.now() + timedelta(days=days + offset)
        trip = TransferReservationFactory(
            lead=lead,
            rate=Decimal(rate),
            pickup_date=when.date(),
            pickup_time=when.time(),
            trip_status=Reservation.TripStatus.UNASSIGNED,
        )
        trip.booked_total = trip.line_total if booked else Decimal("0.00")
        trip.save(update_fields=["booked_total"])
        trips.append(trip)
    a, b, c = trips
    for kind, journal in (
        (Charge.Kind.DEPOSIT, JournalEntry.Kind.DEPOSIT_CAPTURED),
        (Charge.Kind.BALANCE, JournalEntry.Kind.BALANCE_CAPTURED),
    ):
        charge = plan.charges.create(
            kind=kind,
            amount=Decimal("780.50"),
            status=Charge.Status.SUCCEEDED,
            stripe_payment_intent_id=f"pi_seed_{kind}_{plan.pk}",
            idempotency_key=f"seed-{kind}-{plan.pk}",
        )
        ledger.post_capture(
            lead=lead,
            amount=Decimal("780.50"),
            kind=journal,
            idempotency_key=f"cap-{kind}-{plan.pk}",
            charge=charge,
        )
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    plan.balance_status = PaymentPlan.BalanceStatus.PAID
    plan.stripe_customer_id, plan.stripe_payment_method_id = "cus_1", "pm_1"
    plan.card_brand, plan.card_last4 = "visa", "4242"
    plan.save()
    return Lead.objects.get(pk=lead.pk), a, b, c


def cancel_with_refund(lead, trip, amount: Decimal):
    """Cancel ``trip`` through the real service, which must refund ``amount`` against it."""
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    with patch(
        "apps.payments.services.stripe.Refund.create",
        side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}"),
    ):
        services.cancel_trips(lead, [trip], user=admin, reason="Customer cancelled")
    trip.refresh_from_db()
    assert trip.cancel_refund == amount
    return Lead.objects.get(pk=lead.pk)


def restore_without_charge(lead, trip):
    """Restore ``trip`` through the real service without charging back its refund."""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        services.restore_trip(
            Lead.objects.get(pk=lead.pk),
            trip,
            user=UserFactory(role=User.Role.OWNER_ADMIN),
            charge=False,
        )
    trip.refresh_from_db()
    return Lead.objects.get(pk=lead.pk)


def add_overtime(trip, *, hours: int):
    """Bill ``hours`` of overtime on ``trip`` the way its review decides it (unprocessed)."""
    review, _ = TripReview.objects.get_or_create(reservation=trip)
    review.billable_overtime_minutes = hours * 60
    review.decided_at = timezone.now()
    review.save(update_fields=["billable_overtime_minutes", "decided_at", "updated_at"])
    pricing.apply_review_overtime(review)
    trip.refresh_from_db()
    return trip
