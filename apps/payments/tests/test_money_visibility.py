"""Who reads an order's money. Any signed-in agent opens the Orders pages and the quote
workspace and sees the trips, the customer and the prices; what was collected, what is owed,
the plan, the charges, the journal and the cards need payments access (an Admin, or the
per-user switch)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.audit.context import audit_context
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan, SavedCard
from apps.reservations.factories import ReservationFactory, StopFactory

pytestmark = pytest.mark.django_db

QUIET_LINE = "Payment details need payments access."
INTENT = "pi_3MoneyVisibilityMarker"
# Text only the money blocks render: the totals, the plan, the journal, the charges, the
# cards and the failure reason.
DETAIL_MARKERS = (
    "Collected",
    "Deferred",
    "Recognized",
    "Remaining",
    "Payment plan",
    "Deposit (50%)",
    "Balance due",
    "Journal entries",
    "Trip recognition",
    "Charges",
    "insufficient funds",
    INTENT,
    "unionpay",
    "Card on file</div>",
    "Saved on the customer",
    "data-card-on-file",
    "adminCardPay(",
    "/refund/",
    "/charge-saved/",
    "Send payment link",
    "$500.00",
)
LIST_MARKERS = (
    "Deferred liability",
    "A/R outstanding",
    "total refunded",
    "Collected",
    "Recognized",
    "Status / next",
    "?filter=failed",
    "?filter=ar",
    "?filter=recognized",
    "$500.00",
)


def _user(kind: str) -> User:
    if kind == "admin":
        return UserFactory(role=User.Role.OWNER_ADMIN)
    return UserFactory(role=User.Role.AGENT, can_manage_payments=kind == "switch")


@pytest.fixture
def order(settings) -> Lead:
    """A booked $1,000 order: deposit paid on a card, the balance charge failed."""
    settings.STRIPE_PUBLISHABLE_KEY = "pk_test_123"
    lead = LeadFactory(status=Lead.Status.BOOKED)
    lead.contact.stripe_customer_id = "cus_visibility"
    lead.contact.save(update_fields=["stripe_customer_id"])
    trip = ReservationFactory(
        lead=lead,
        rate=Decimal("1000"),
        hours=1,
        min_hours=0,
        pickup_date=timezone.localdate() + timedelta(days=60),
    )
    StopFactory(reservation=trip, sequence=0, address="Dulles International")
    StopFactory(reservation=trip, sequence=1, address="The Hay-Adams")
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal("1000.00"),
        deposit_status=PaymentPlan.DepositStatus.PAID,
        balance_status=PaymentPlan.BalanceStatus.FAILED,
        fail_reason="insufficient funds",
        stripe_customer_id="cus_visibility",
        stripe_payment_method_id="pm_order",
        card_brand="unionpay",
        card_last4="7391",
    )
    charge = ChargeFactory(
        plan=plan,
        kind=Charge.Kind.DEPOSIT,
        amount=Decimal("500.00"),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=INTENT,
        card_brand="unionpay",
        card_last4="7391",
    )
    ledger.post_capture(
        lead=lead,
        amount=Decimal("500.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="cap-visibility",
        charge=charge,
    )
    SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_profile",
        brand="unionpay",
        last4="6622",
        exp_month=12,
        exp_year=timezone.localdate().year + 2,
    )
    return lead


def _body(client, url: str, **params) -> str:
    response = client.get(url, params)
    assert response.status_code == 200
    return response.content.decode()


# --- the order page ----------------------------------------------------------------------


def test_an_agent_reads_the_order_without_its_money(client, order):
    client.force_login(_user("agent"))
    response = client.get(reverse("order_detail", args=[order.pk]))
    assert response.status_code == 200
    body = response.content.decode()
    assert "The Hay-Adams" in body
    assert order.contact.name in body
    assert "$1,000.00" in body  # the order's price, as on the quote
    assert body.count(QUIET_LINE) == 2  # the money card and the Payment panel's card section
    for marker in DETAIL_MARKERS:
        assert marker not in body, marker
    # Nothing money-shaped reaches the template either.
    context = response.context
    assert context["balances"] is None
    assert context["charges"] == [] and context["profile_cards"] == []
    assert list(context["ledger_entries"]) == []
    assert context["cancel_options_json"] == "[]"


@pytest.mark.parametrize("kind", ["switch", "admin"])
def test_payments_access_reads_the_order_as_before(client, order, kind):
    client.force_login(_user(kind))
    body = _body(client, reverse("order_detail", args=[order.pk]))
    assert QUIET_LINE not in body
    for marker in DETAIL_MARKERS:
        assert marker in body, marker


def test_an_agent_reads_the_workspace_without_its_money(client, order):
    client.force_login(_user("agent"))
    body = _body(client, reverse("lead_detail", args=[order.pk]))
    assert "The Hay-Adams" in body and "$1,000.00" in body
    assert "Card · deposit paid" in body  # the status chip stays
    assert QUIET_LINE in body
    for marker in DETAIL_MARKERS:
        assert marker not in body, marker
    assert "js.stripe.com" not in body


@pytest.mark.parametrize("kind", ["switch", "admin"])
def test_payments_access_reads_the_workspace_as_before(client, order, kind):
    client.force_login(_user(kind))
    body = _body(client, reverse("lead_detail", args=[order.pk]))
    assert QUIET_LINE not in body
    for marker in DETAIL_MARKERS:
        assert marker in body, marker


# --- the order list ----------------------------------------------------------------------


def test_an_agent_reads_the_order_list_without_its_money(client, order):
    client.force_login(_user("agent"))
    response = client.get(reverse("orders_list"))
    assert response.status_code == 200
    body = response.content.decode()
    assert order.quote_no in body and order.contact.name in body
    assert "$1,000.00" in body
    for marker in LIST_MARKERS:
        assert marker not in body, marker
    assert response.context["summary"] is None
    assert "balances" not in response.context["orders"][0]


@pytest.mark.parametrize("kind", ["switch", "admin"])
def test_payments_access_reads_the_order_list_as_before(client, order, kind):
    client.force_login(_user(kind))
    response = client.get(reverse("orders_list"))
    body = response.content.decode()
    for marker in LIST_MARKERS:
        assert marker in body, marker
    assert response.context["summary"]["deferred"] == Decimal("500.00")


@pytest.mark.parametrize("name", ["failed", "ar", "recognized"])
def test_a_money_filter_tells_an_agent_nothing(client, order, name):
    """Filtering by what failed or is owed would say it one order at a time."""
    other = LeadFactory(status=Lead.Status.BOOKED)
    client.force_login(_user("agent"))
    response = client.get(reverse("orders_list"), {"filter": name})
    assert response.context["filter"] == "all"
    assert {o["lead"].pk for o in response.context["orders"]} == {order.pk, other.pk}


def _held_order() -> Lead:
    lead = LeadFactory(status=Lead.Status.ENGAGED)
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("1234.00"))
    ChargeFactory(
        plan=plan,
        kind=Charge.Kind.DEPOSIT,
        amount=Decimal("617.00"),
        status=Charge.Status.AUTHORIZED,
        authorized_at=timezone.now(),
        capture_expires_at=timezone.now() + timedelta(days=3),
    )
    return lead


def test_the_confirmation_queue_hides_the_held_amount_from_an_agent(client):
    lead = _held_order()
    client.force_login(_user("agent"))
    for name in ("awaiting", "all"):
        body = _body(client, reverse("orders_list"), filter=name)
        assert "awaiting confirmation" in body.lower()
        assert "$617.00" not in body and "Held" not in body and " held" not in body
    assert lead.quote_no in _body(client, reverse("orders_list"), filter="awaiting")
    assert "$617.00" not in _body(client, reverse("dashboard"))


def test_the_confirmation_queue_shows_the_held_amount_with_payments_access(client):
    _held_order()
    client.force_login(_user("switch"))
    assert "$617.00" in _body(client, reverse("orders_list"), filter="awaiting")
    assert "$617.00 held" in _body(client, reverse("orders_list"))


# --- the endpoints behind those sections -------------------------------------------------

LEAD_POSTS = (
    "order_confirm",
    "order_cancel",
    "order_refund",
    "order_cancel_refund",
    "order_retry_balance",
    "order_admin_intent",
    "order_admin_complete",
    "order_save_card",
    "order_charge_saved",
    "order_send_pay_link",
    "order_bill_to_account",
    "order_awaiting_account",
    "order_set_po",
    "order_bill_to_card",
)


@pytest.mark.parametrize("name", LEAD_POSTS)
def test_every_money_endpoint_refuses_an_agent(client, order, name):
    client.force_login(_user("agent"))
    assert client.post(reverse(name, args=[order.pk])).status_code == 403


def test_the_receipt_and_the_charge_sync_refuse_an_agent(client, order):
    charge = Charge.objects.get(plan__lead=order)
    client.force_login(_user("agent"))
    assert client.get(reverse("order_receipt", args=[charge.pk])).status_code == 403
    assert client.post(reverse("charge_qbo_sync", args=[charge.pk])).status_code == 403


def _history(client, order) -> str:
    return _body(client, reverse("audit:order", args=[order.pk]))


def test_order_history_leaves_the_money_out_for_an_agent(client):
    """The History drawer on the same page would otherwise read out every charge."""
    actor = UserFactory(first_name="Jane", last_name="Doe")
    with audit_context(actor=actor, source="portal"):
        lead = LeadFactory(status=Lead.Status.BOOKED)
        ReservationFactory(lead=lead, rate=Decimal("1000"), hours=1, min_hours=0)
        plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"), card_last4="7391")
        ChargeFactory(plan=plan, amount=Decimal("512.34"), status=Charge.Status.SUCCEEDED)

    client.force_login(_user("switch"))
    full = _history(client, lead)
    assert "512.34" in full and "Payment plan" in full

    client.force_login(_user("agent"))
    quiet = _history(client, lead)
    assert "512.34" not in quiet and "Payment plan" not in quiet and "7391" not in quiet
    assert lead.quote_no in quiet or "Jane Doe" in quiet  # the rest of the history is there


# --- the switch itself -------------------------------------------------------------------


def test_the_switch_is_off_by_default_and_admins_always_pass():
    assert User._meta.get_field("can_manage_payments").default is False
    assert not UserFactory().has_payments_access
    assert UserFactory(role=User.Role.OWNER_ADMIN, can_manage_payments=False).has_payments_access
    assert UserFactory(can_manage_payments=True).has_payments_access


def test_the_users_page_says_what_the_switch_controls(client):
    client.force_login(_user("admin"))
    target = UserFactory()
    for url in (reverse("user_detail", args=[target.pk]), reverse("user_list")):
        body = _body(client, url)
        assert "Payments access" in body
    body = _body(client, reverse("user_detail", args=[target.pk]))
    assert "See payment details and take payments, refunds and retries on orders." in body
