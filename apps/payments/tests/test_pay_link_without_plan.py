"""A pay link before there is a payment plan (spec 2026-12-04 §5.5): sending it on a New
order creates the plan first, so the pay page has a deposit to collect. Paying it then
follows a paid quote's path: the deposit is held and the order moves to Engaged."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.integrations.podium import PodiumAPIError
from apps.leads import services as lead_services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def podium_stub():
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}) as send:
        yield send


def _new_order(*, rate=Decimal("400.00"), staff=False, **kw):
    contact = ContactFactory(phone="+15715551212", email="rider@example.com")
    lead = LeadFactory(
        status=kw.pop("status", Lead.Status.NEW),
        contact=contact,
        started_by=UserFactory() if staff else None,
    )
    if rate:
        TransferReservationFactory(lead=lead, rate=rate)
    return lead


def _send(lead):
    return services.send_pay_link(lead, base_url="https://x", sender_name="A")


def test_pay_link_on_new_order_creates_the_plan_and_stamps_it(podium_stub):
    lead = _new_order()

    assert _send(lead) == "sms"

    plan = lead.payment
    assert plan.quote_total == lead.quote_total == Decimal("400.00")
    assert plan.pay_link_sent_at is not None
    lead.refresh_from_db()
    assert lead.quote_sent_at is None
    assert lead.status == Lead.Status.NEW
    assert services.pay_state(lead)[0] == Charge.Kind.DEPOSIT


def test_pay_link_refused_on_a_draft(podium_stub):
    lead = _new_order(status=Lead.Status.DRAFT)
    with pytest.raises(services.PaymentError):
        _send(lead)
    podium_stub.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()


def test_pay_link_refused_on_a_lost_order(podium_stub):
    lead = _new_order(status=Lead.Status.LOST)
    with pytest.raises(services.PaymentError):
        _send(lead)
    podium_stub.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()


def test_pay_link_refused_when_total_is_zero(podium_stub):
    lead = _new_order(rate=None)
    with pytest.raises(services.PaymentError, match="Add a priced trip before sending a payment"):
        _send(lead)
    podium_stub.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()


def test_pay_state_is_none_for_a_draft():
    lead = _new_order(status=Lead.Status.DRAFT)
    PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"))
    assert services.pay_state(lead) == (None, Decimal("0.00"))


def test_authorization_on_a_new_order_moves_it_to_engaged(podium_stub):
    lead = _new_order()
    _send(lead)
    plan = lead.payment
    charge = plan.record_charge(kind=Charge.Kind.DEPOSIT, amount=plan.deposit_amount)
    charge.stripe_payment_intent_id = "pi_1"
    charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    intent = MagicMock(
        id="pi_1",
        status="requires_capture",
        amount=20000,
        payment_method=MagicMock(id="pm_1", card=MagicMock(brand="visa", last4="4242")),
    )
    with patch.object(services.stripe.PaymentIntent, "retrieve", return_value=intent):
        services.record_authorization(plan, "pi_1")

    lead.refresh_from_db()
    charge.refresh_from_db()
    assert lead.status == Lead.Status.ENGAGED
    assert charge.status == Charge.Status.AUTHORIZED


# --- the link and a concurrent Discard -------------------------------------------------


def test_the_order_is_not_discardable_while_the_link_is_being_sent():
    """The plan and its stamp are committed before the outbound call, so a Discard that
    runs during the send (it locks the order and re-checks) refuses."""
    lead = _new_order(staff=True)
    seen = {}

    def _during_send(**_):
        fresh = Lead.objects.get(pk=lead.pk)
        seen["stamped"] = PaymentPlan.objects.get(lead=lead).pay_link_sent_at is not None
        seen["discardable"] = lead_services.can_discard(fresh)
        return {"uid": "m1"}

    with patch("apps.integrations.podium.send_message", side_effect=_during_send):
        _send(lead)

    assert seen == {"stamped": True, "discardable": False}


def test_a_successful_send_leaves_the_order_undiscardable(podium_stub):
    lead = _new_order(staff=True)
    assert lead_services.can_discard(lead)
    _send(lead)
    assert not lead_services.can_discard(Lead.objects.get(pk=lead.pk))


def test_a_failed_send_leaves_the_order_discardable_again(podium_stub):
    lead = _new_order(staff=True)
    lead.contact.phone = lead.contact.email = ""
    lead.contact.save(update_fields=["phone", "email"])
    with pytest.raises(services.PaymentError, match="No phone or email"):
        _send(lead)

    podium_stub.assert_not_called()
    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at is None
    assert lead_services.can_discard(Lead.objects.get(pk=lead.pk))


def test_a_podium_failure_puts_the_stamp_back():
    """The pay link's own stamp is cleared. (The failed send's touch-point still counts as
    touched for Discard: that is `can_discard`'s own rule.)"""
    lead = _new_order(staff=True)
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")),
        pytest.raises(PodiumAPIError),
    ):
        _send(lead)

    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at is None


def test_a_failed_send_keeps_an_earlier_links_stamp():
    lead = _new_order(staff=True)
    earlier = timezone.now() - timedelta(days=1)
    PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"), pay_link_sent_at=earlier)
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")),
        pytest.raises(PodiumAPIError),
    ):
        _send(lead)

    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at == earlier


def test_a_discarded_order_sends_nothing(podium_stub):
    """Discard won the lock first: the order is gone, and the link is refused unsent."""
    lead = _new_order(staff=True)
    lead_services.discard(Lead.objects.get(pk=lead.pk))
    with pytest.raises(services.PaymentError):
        _send(lead)
    podium_stub.assert_not_called()
