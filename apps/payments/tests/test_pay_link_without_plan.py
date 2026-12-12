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


def _drop_email(lead):
    """A contact with a mobile only: a failed text has no email to fall back to."""
    lead.contact.email = ""
    lead.contact.save(update_fields=["email"])


def _send(lead):
    return services.send_pay_link(lead, base_url="https://x", sender_name="A").channel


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
    _drop_email(lead)
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")),
        pytest.raises(services.PayLinkNotSent),
    ):
        _send(lead)

    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at is None


def test_a_failed_send_keeps_an_earlier_links_stamp():
    lead = _new_order(staff=True)
    _drop_email(lead)
    earlier = timezone.now() - timedelta(days=1)
    PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"), pay_link_sent_at=earlier)
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")),
        pytest.raises(services.PayLinkNotSent),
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


# --- the deposit follows the order until money moves -----------------------------------


def _deposit_due(lead):
    return services.pay_state(Lead.objects.get(pk=lead.pk))


def test_a_resend_after_adding_a_trip_asks_for_the_new_deposit(podium_stub):
    lead = _new_order()
    _send(lead)
    TransferReservationFactory(lead=lead, rate=Decimal("600.00"))

    _send(lead)

    plan = PaymentPlan.objects.get(lead=lead)
    assert plan.quote_total == Decimal("1000.00")
    assert plan.deposit_amount == Decimal("500.00")
    assert _deposit_due(lead) == (Charge.Kind.DEPOSIT, Decimal("500.00"))


def test_a_resend_after_repricing_down_asks_for_the_lower_deposit(podium_stub):
    lead = _new_order()
    _send(lead)
    trip = lead.reservations.get()
    trip.rate = Decimal("200.00")
    trip.save()

    _send(lead)

    plan = PaymentPlan.objects.get(lead=lead)
    assert plan.quote_total == Decimal("200.00")
    assert _deposit_due(lead) == (Charge.Kind.DEPOSIT, Decimal("100.00"))


def _settled_plan(lead, **plan_kw):
    return PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"), **plan_kw)


def test_a_resend_leaves_a_held_deposits_total_alone(podium_stub):
    lead = _new_order(status=Lead.Status.ENGAGED)
    plan = _settled_plan(lead, deposit_status=PaymentPlan.DepositStatus.AUTHORIZED)
    charge = plan.record_charge(kind=Charge.Kind.DEPOSIT, amount=Decimal("200.00"))
    charge.status = Charge.Status.AUTHORIZED
    charge.save(update_fields=["status", "updated_at"])
    TransferReservationFactory(lead=lead, rate=Decimal("600.00"))

    _send(lead)

    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("400.00")


def test_a_resend_leaves_a_paid_deposits_total_alone(podium_stub):
    lead = _new_order()
    _settled_plan(lead, deposit_status=PaymentPlan.DepositStatus.PAID)
    TransferReservationFactory(lead=lead, rate=Decimal("600.00"))

    _send(lead)

    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("400.00")


def test_a_resend_leaves_collected_money_s_total_alone(podium_stub):
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = _new_order()
    _settled_plan(lead)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("50.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="part",
    )
    TransferReservationFactory(lead=lead, rate=Decimal("600.00"))

    _send(lead)

    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("400.00")


def test_a_resend_leaves_a_booked_orders_total_alone(podium_stub):
    lead = _new_order(status=Lead.Status.BOOKED)
    _settled_plan(lead)
    TransferReservationFactory(lead=lead, rate=Decimal("600.00"))

    _send(lead)

    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("400.00")


# --- the two minor guards ----------------------------------------------------------------


def test_a_failed_send_does_not_undo_another_senders_stamp():
    """Two staff press Send at once; the second one's stamp lands while the first is
    sending, and the first then fails. The first must not wipe the second's stamp."""
    lead = _new_order(staff=True)
    _drop_email(lead)
    other = timezone.now() + timedelta(seconds=5)

    def _other_sender_lands_then_we_fail(**_):
        plan = PaymentPlan.objects.get(lead=lead)
        plan.pay_link_sent_at = other
        plan.save(update_fields=["pay_link_sent_at", "updated_at"])
        raise PodiumAPIError("boom")

    with (
        patch(
            "apps.integrations.podium.send_message",
            side_effect=_other_sender_lands_then_we_fail,
        ),
        pytest.raises(services.PayLinkNotSent),
    ):
        _send(lead)

    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at == other


def test_an_order_billed_to_an_account_meanwhile_sends_no_link(podium_stub):
    """The caller loaded the order before a bill-to-account landed: the check under the
    order's lock sees the account and refuses."""
    from apps.billing import services as billing

    lead = _new_order()
    stored = Lead.objects.get(pk=lead.pk)
    stored.billing_group = billing.create_account(
        stored.contact, name="Acme", group_name="HQ"
    ).groups.get()
    stored.save(update_fields=["billing_group", "updated_at"])

    with pytest.raises(services.PaymentError, match="billed to an account"):
        _send(lead)
    podium_stub.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()
