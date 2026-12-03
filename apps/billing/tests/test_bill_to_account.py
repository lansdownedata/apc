"""APC-105: an order billed to a billing account group instead of a card (spec 2026-10-25 §5).

The switch is a label on the order, nothing more: no money moves, so the ledger must read
the same before and after, both ways. What it changes is everything that assumes a card,
and those paths are tested where they live.
"""

from decimal import Decimal

import pytest
from django.conf import settings
from django.utils import timezone

from apps.billing import selectors, services
from apps.billing.services import BillingError
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger
from apps.payments.models import JournalEntry
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import TripReview

pytestmark = pytest.mark.django_db


def _account(contact, *, po_required=False, group_name="Accounts Payable"):
    return services.create_account(
        contact,
        name=f"{contact.name} account",
        group_name=group_name,
        invoice_email="ap@example.com",
        po_required=po_required,
    )


def _order(status=Lead.Status.BOOKED, **over):
    lead = LeadFactory(status=status, **over)
    account = _account(lead.contact)
    return lead, account.groups.get()


def _collect(lead, amount):
    ledger.post_capture(
        lead=lead,
        amount=Decimal(amount),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"test-capture-{lead.pk}-{amount}",
    )


# --- bill_to_account -----------------------------------------------------------------


@pytest.mark.parametrize("status", [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.BOOKED])
def test_bills_an_order_to_a_group_of_the_customers_account(status):
    lead, group = _order(status=status)

    services.bill_to_account(lead, group, po_number=" 4471 ", user=None)

    lead.refresh_from_db()
    assert lead.billing_group == group
    assert lead.po_number == "4471"
    assert lead.on_account


def test_the_billing_contacts_account_is_offered_too():
    company = CompanyFactory(billing_contact=ContactFactory(name="Pat Payables"))
    lead = LeadFactory(status=Lead.Status.BOOKED, contact=ContactFactory(company=company))
    group = _account(company.billing_contact).groups.get()

    services.bill_to_account(lead, group, po_number="", user=None)

    assert Lead.objects.get(pk=lead.pk).billing_group == group


def test_another_customers_group_is_refused():
    lead, _ = _order()
    stranger = _account(ContactFactory()).groups.get()

    with pytest.raises(BillingError, match="isn't one of this customer's"):
        services.bill_to_account(lead, stranger, po_number="", user=None)
    assert Lead.objects.get(pk=lead.pk).billing_group is None


def test_po_required_group_accepts_an_order_without_a_po():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    group = _account(lead.contact, po_required=True, group_name="Events").groups.get()

    services.bill_to_account(lead, group, po_number="  ", user=None)

    lead.refresh_from_db()
    assert lead.billing_group == group and lead.po_number == ""


def test_the_po_hint_does_not_read_as_blocking():
    """A PO-required group takes the order without a PO (above), so neither the picker's
    group line nor the PO field may read as if the PO is needed now."""
    lead = LeadFactory(status=Lead.Status.BOOKED)
    _account(lead.contact, po_required=True, group_name="Events")
    (row,) = selectors.paid_by_context(lead)["billing_picker"]
    assert "PO needed before invoicing" in row["detail"]
    assert "required" not in row["detail"]
    js = (settings.BASE_DIR / "static" / "js" / "app.js").read_text()
    assert "PO number (can be added later)" in js
    assert "PO number (when the group needs one)" not in js


def test_a_lost_order_is_refused():
    lead, group = _order(status=Lead.Status.LOST)
    with pytest.raises(BillingError, match="lost"):
        services.bill_to_account(lead, group, po_number="", user=None)


def test_an_order_with_a_deposit_on_hold_is_refused():
    lead, group = _order(status=Lead.Status.ENGAGED)
    with pytest.raises(BillingError, match="on hold"):
        services.bill_to_account(lead, group, po_number="", user=None)


def test_an_order_with_card_money_collected_is_refused():
    lead, group = _order()
    _collect(lead, "100.00")

    with pytest.raises(BillingError, match="Refund what was collected first"):
        services.bill_to_account(lead, group, po_number="", user=None)


def test_an_order_refunded_back_to_nothing_collected_can_move():
    lead, group = _order()
    _collect(lead, "100.00")
    ledger.post_refund(lead=lead, amount=Decimal("100.00"), idempotency_key="test-refund")

    services.bill_to_account(lead, group, po_number="", user=None)
    assert Lead.objects.get(pk=lead.pk).on_account


def test_the_switch_moves_no_money_either_way():
    lead, group = _order()
    before = (ledger.order_balances(lead), JournalEntry.objects.count())

    services.bill_to_account(lead, group, po_number="", user=None)
    assert (ledger.order_balances(lead), JournalEntry.objects.count()) == before

    services.bill_to_card(Lead.objects.get(pk=lead.pk), user=None)
    assert (ledger.order_balances(lead), JournalEntry.objects.count()) == before


def test_the_label_reads_account_group_and_po():
    lead, group = _order()
    services.bill_to_account(lead, group, po_number="4471", user=None)
    lead = Lead.objects.get(pk=lead.pk)

    assert lead.billed_to_label == f"{group.account.name} — Accounts Payable · PO 4471"


# --- bill_to_card --------------------------------------------------------------------


def test_back_to_card_clears_the_group_and_po():
    lead, group = _order()
    services.bill_to_account(lead, group, po_number="4471", user=None)

    services.bill_to_card(Lead.objects.get(pk=lead.pk), user=None)

    lead = Lead.objects.get(pk=lead.pk)
    assert (lead.billing_group, lead.po_number, lead.on_account) == (None, "", False)


def test_back_to_card_is_refused_once_a_trip_was_processed_on_account():
    lead, group = _order()
    trip = ReservationFactory(lead=lead)
    services.bill_to_account(lead, group, po_number="", user=None)
    TripReview.objects.create(reservation=trip, processed_at=timezone.now())

    with pytest.raises(BillingError, match="Unlock its processed trips first"):
        services.bill_to_card(Lead.objects.get(pk=lead.pk), user=None)


# --- groups ----------------------------------------------------------------------------


def test_a_group_an_order_bills_to_cannot_be_removed():
    lead, group = _order()
    other = services.add_group(group.account, name="Events")
    services.set_default_group(other)
    services.bill_to_account(lead, group, po_number="", user=None)
    group.refresh_from_db()

    with pytest.raises(BillingError, match="1 order bills to this group"):
        services.delete_group(group)


def test_groups_for_lead_covers_both_contacts_once():
    company = CompanyFactory(billing_contact=ContactFactory())
    booker = ContactFactory(company=company)
    lead = LeadFactory(contact=booker)
    mine = _account(booker).groups.get()
    theirs = _account(company.billing_contact).groups.get()

    assert selectors.groups_for_lead(lead) == [mine, theirs]

    lead.billing_contact = booker  # the same person twice: listed once
    assert selectors.groups_for_lead(lead) == [mine]


def test_groups_for_lead_is_empty_without_an_account():
    assert selectors.groups_for_lead(LeadFactory()) == []


# --- what the card already holds (plan review, APC-105) ----------------------------------


def test_an_order_with_a_processed_trip_cannot_move_to_account():
    lead, group = _order()
    trip = ReservationFactory(lead=lead)
    TripReview.objects.create(reservation=trip, processed_at=timezone.now())

    with pytest.raises(BillingError, match="processed"):
        services.bill_to_account(lead, group, po_number="", user=None)


def _open_intent(lead, pi="pi_open"):
    from apps.payments.factories import PaymentPlanFactory
    from apps.payments.models import Charge

    plan = PaymentPlanFactory(lead=lead)
    return plan.charges.create(
        kind=Charge.Kind.DEPOSIT,
        amount=Decimal("100.00"),
        status=Charge.Status.PENDING,
        stripe_payment_intent_id=pi,
        idempotency_key=f"k-{pi}",
    )


def test_an_open_card_payment_is_cancelled_at_the_switch():
    from unittest.mock import patch

    from apps.payments.models import Charge

    lead, group = _order()
    charge = _open_intent(lead)

    with patch("apps.payments.services._stripe") as stripe:
        services.bill_to_account(lead, group, po_number="", user=None)

    stripe.return_value.PaymentIntent.cancel.assert_called_once_with("pi_open")
    charge.refresh_from_db()
    assert charge.status == Charge.Status.FAILED


def test_a_card_payment_that_just_went_through_stops_the_switch():
    from unittest.mock import MagicMock, patch

    import stripe as stripe_lib

    lead, group = _order()
    _open_intent(lead)

    with patch("apps.payments.services._stripe") as stripe:
        stripe.return_value.PaymentIntent.cancel.side_effect = stripe_lib.error.InvalidRequestError(
            "already succeeded", None
        )
        stripe.return_value.PaymentIntent.retrieve.return_value = MagicMock(status="succeeded")
        with pytest.raises(BillingError, match="just went through"):
            services.bill_to_account(lead, group, po_number="", user=None)

    assert not Lead.objects.get(pk=lead.pk).on_account


# --- branch review (APC-105) -------------------------------------------------------------


def test_a_deposit_on_hold_on_a_booked_order_stops_the_switch():
    from apps.payments.models import Charge

    lead, group = _order()
    charge = _open_intent(lead)
    Charge.objects.filter(pk=charge.pk).update(status=Charge.Status.AUTHORIZED)

    with pytest.raises(BillingError, match="on hold on their card"):
        services.bill_to_account(lead, group, po_number="", user=None)


def test_a_cancelled_intent_stays_cancelled_when_a_later_one_stops_the_switch():
    from unittest.mock import MagicMock, patch

    import stripe as stripe_lib

    from apps.payments.models import Charge

    lead, group = _order()
    first = _open_intent(lead, pi="pi_a")
    lead.payment.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=Decimal("5.00"),
        status=Charge.Status.PENDING,
        stripe_payment_intent_id="pi_b",
        idempotency_key="k-pi_b",
    )

    def cancel(pi):
        if pi == "pi_b":
            raise stripe_lib.error.InvalidRequestError("succeeded", None)

    with patch("apps.payments.services._stripe") as stripe:
        stripe.return_value.PaymentIntent.cancel.side_effect = cancel
        stripe.return_value.PaymentIntent.retrieve.return_value = MagicMock(status="succeeded")
        with pytest.raises(BillingError, match="just went through"):
            services.bill_to_account(lead, group, po_number="", user=None)

    first.refresh_from_db()
    assert first.status == Charge.Status.FAILED  # dead at Stripe, so never reused


def test_stripe_unreachable_is_a_refusal_not_a_crash():
    from unittest.mock import patch

    import stripe as stripe_lib

    lead, group = _order()
    _open_intent(lead)

    with patch("apps.payments.services._stripe") as stripe:
        stripe.return_value.PaymentIntent.cancel.side_effect = stripe_lib.error.APIConnectionError(
            "x"
        )
        stripe.return_value.PaymentIntent.retrieve.side_effect = (
            stripe_lib.error.APIConnectionError("x")
        )
        with pytest.raises(BillingError, match="Stripe"):
            services.bill_to_account(lead, group, po_number="", user=None)
    assert not Lead.objects.get(pk=lead.pk).on_account


def test_the_current_group_is_still_offered_after_the_billing_contact_changes():
    lead, group = _order()
    services.bill_to_account(lead, group, po_number="", user=None)
    lead = Lead.objects.get(pk=lead.pk)
    lead.contact = ContactFactory()  # the account no longer belongs to the booking contact
    assert group in selectors.groups_for_lead(lead)


# --- APC-139: the lock names its own row -----------------------------------------------------


def test_bill_to_account_lock_names_only_the_lead_row(django_assert_max_num_queries):
    """Postgres refuses FOR UPDATE on the nullable side of an outer join; the lead lock
    joins contact__company (nullable), so it must be `FOR UPDATE OF` the lead alone."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    lead, group = _order()
    with CaptureQueriesContext(connection) as ctx:
        services.bill_to_account(lead, group, po_number="", user=None)
    joined_locks = [
        q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"] and " JOIN " in q["sql"]
    ]
    assert joined_locks, "the lead lock with its contact join was not exercised"
    assert all("FOR UPDATE OF" in sql for sql in joined_locks)


# --- the cleaning hold (APC-95) ----------------------------------------------------------
# Spec §2: an order billed to an account is never held. Moving one releases its hold.


def _cleaning_hold(lead, **kw):
    from apps.payments.factories import PaymentPlanFactory
    from apps.payments.models import Charge

    plan = PaymentPlanFactory(lead=lead)
    return plan.charges.create(
        kind=Charge.Kind.HOLD,
        amount=Decimal("500.00"),
        status=Charge.Status.AUTHORIZED,
        stripe_payment_intent_id="pi_hold",
        idempotency_key="k-hold",
        note="Cleaning hold",
        **kw,
    )


def test_bill_to_account_releases_the_cleaning_hold():
    from unittest.mock import patch

    from apps.payments.models import Charge

    lead, group = _order()
    hold = _cleaning_hold(lead)

    with patch("apps.payments.services._stripe") as stripe:
        services.bill_to_account(lead, group, po_number="", user=None)

    stripe.return_value.PaymentIntent.cancel.assert_called_once_with("pi_hold")
    hold.refresh_from_db()
    assert (hold.status, hold.note) == (Charge.Status.RELEASED, "billed to an account")
    assert Lead.objects.get(pk=lead.pk).on_account


def test_a_cleaning_hold_stripe_will_not_release_stops_the_switch():
    from unittest.mock import MagicMock, patch

    import stripe as stripe_lib

    from apps.payments.models import Charge

    lead, group = _order()
    hold = _cleaning_hold(lead)

    with patch("apps.payments.services._stripe") as stripe:
        stripe.return_value.PaymentIntent.cancel.side_effect = stripe_lib.error.APIConnectionError(
            "x"
        )
        stripe.return_value.PaymentIntent.retrieve.return_value = MagicMock(
            status="requires_capture"
        )
        with pytest.raises(BillingError, match="A cleaning hold is on the card"):
            services.bill_to_account(lead, group, po_number="", user=None)

    hold.refresh_from_db()
    assert hold.status == Charge.Status.AUTHORIZED
    assert not Lead.objects.get(pk=lead.pk).on_account


def test_a_cleaning_hold_captured_at_stripe_stops_the_switch():
    """Money moved at Stripe and no trip has booked it yet: never billed twice."""
    from unittest.mock import patch

    lead, group = _order()
    _cleaning_hold(lead, captured_at=timezone.now())

    with patch("apps.payments.services._stripe") as stripe:
        with pytest.raises(BillingError, match="cleaning hold was taken"):
            services.bill_to_account(lead, group, po_number="", user=None)

    stripe.return_value.PaymentIntent.cancel.assert_not_called()
    assert not Lead.objects.get(pk=lead.pk).on_account
