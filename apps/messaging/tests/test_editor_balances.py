from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import editor
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import PaymentPlan
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def _scheduled_order() -> None:
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(
        lead=lead, pickup_date=timezone.localdate() + timedelta(days=45), rate=Decimal("100.00")
    )
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal("100.00"),
        stripe_payment_method_id="pm_1",
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
    )
    ChargeFactory(plan=plan, kind="deposit", status="succeeded")


def test_scheduled_balances_cost_no_query_per_order():
    for _ in range(2):
        _scheduled_order()
    with CaptureQueriesContext(connection) as few:
        assert len(editor._balances_scheduled()) == 2
    for _ in range(3):
        _scheduled_order()
    with CaptureQueriesContext(connection) as many:
        assert len(editor._balances_scheduled()) == 5
    assert len(many) == len(few)
