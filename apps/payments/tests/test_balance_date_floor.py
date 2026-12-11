from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


def _plan(*, pickup_in_days, zone="", deposit_paid=True, status=Lead.Status.BOOKED):
    lead = LeadFactory(status=status, contact=ContactFactory())
    local_today = timezone.now().astimezone(ZoneInfo(zone or "America/New_York")).date()
    TransferReservationFactory(
        lead=lead,
        pickup_date=local_today + timedelta(days=pickup_in_days),
        pickup_timezone=zone,
        rate=Decimal("1000.00"),
    )
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"), deposit_pct=50)
    if deposit_paid:
        ChargeFactory(plan=plan, kind=Charge.Kind.DEPOSIT, status=Charge.Status.SUCCEEDED)
    return plan


def test_balance_date_is_floored_at_the_deposit_day():
    plan = _plan(pickup_in_days=7)
    assert plan.balance_due_date == plan._today()
    assert plan.balance_due_now is True


def test_balance_date_unchanged_when_pickup_is_far():
    plan = _plan(pickup_in_days=90)
    assert plan.balance_due_date == plan.earliest_pickup - timedelta(days=30)


def test_floor_uses_the_trips_zone_not_the_servers():
    # 2026-12-12 05:30 UTC is still Dec 11 in America/Los_Angeles
    frozen = datetime(2026, 12, 12, 5, 30, tzinfo=ZoneInfo("UTC"))
    with patch("django.utils.timezone.now", return_value=frozen):
        plan = _plan(pickup_in_days=5, zone="America/Los_Angeles", deposit_paid=False)
        assert plan.balance_due_date == date(2026, 12, 11)


def test_success_page_says_within_a_day_when_due_now(client):
    plan = _plan(pickup_in_days=7)
    plan.deposit_status = plan.DepositStatus.PAID
    plan.save(update_fields=["deposit_status"])
    url = reverse("quote_deposit_success", args=[services.make_deposit_token(plan.lead)])
    html = client.get(url).content.decode()
    assert "will be charged to the same card within a day" in html
    assert "The balance is due" not in html


def test_floor_is_the_day_the_deposit_was_captured_not_authorized():
    plan = _plan(pickup_in_days=7, deposit_paid=False)
    now = timezone.now()
    # The row was created with the hold, six days before the money was taken.
    with patch("django.utils.timezone.now", return_value=now - timedelta(days=6)):
        ChargeFactory(
            plan=plan,
            kind=Charge.Kind.DEPOSIT,
            status=Charge.Status.SUCCEEDED,
            authorized_at=now - timedelta(days=6),
            captured_at=now,
        )
    assert plan.balance_due_date == plan._today()
