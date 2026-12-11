"""The customer card vault (APC-47) — every Stripe call for a contact's saved cards.

One Stripe customer per contact (`Contact.stripe_customer_id`). Cards are added through a
SetupIntent the browser confirms with our own card form (`apcPay.cardFields`), then read
back here from Stripe — the browser is never trusted to say what card it saved.

Only brand, last four, expiry and Stripe's card fingerprint are kept. Never store, render
or log a PaymentMethod.

Remove is the dangerous one: the balance cron charges `PaymentPlan.stripe_payment_method_id`
30 days before pickup, and charging a detached card fails. So the card is cleared from every
plan that still owes a balance — in the same transaction as the vault row goes — before it is
detached in Stripe. A cleared plan is one the cron skips and the deposit report surfaces.
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import PaymentPlan, SavedCard

logger = logging.getLogger(__name__)

# A plan "still owes a balance" while it's scheduled or a charge failed and will be retried.
# Only these are named in the Remove confirm; the card comes off every live plan regardless.
_OWING = (PaymentPlan.BalanceStatus.SCHEDULED, PaymentPlan.BalanceStatus.FAILED)
# Most recently used first, never-used last — on Postgres (prod) as on MySQL (local, test),
# which put NULLs at opposite ends.
_BY_RECENT_USE = (F("last_used_at").desc(nulls_last=True), "-created_at")


def _lead_status():
    from apps.leads.models import Lead

    return Lead.Status


class CardError(Exception):
    """Something the vault can't do; the message is shown to staff."""


def _stripe():
    from .services import _stripe as configured

    return configured()


def contact_customer(contact) -> str:
    """The contact's Stripe customer, created the first time it's needed. Locked and keyed
    so a double-click or two first payments can't make two customers for one person."""
    from apps.contacts.models import Contact

    if contact.stripe_customer_id:
        return contact.stripe_customer_id
    with transaction.atomic():
        locked = Contact.objects.select_for_update().get(pk=contact.pk)
        if not locked.stripe_customer_id:
            customer = _stripe().Customer.create(
                name=locked.name,
                email=locked.email or None,
                phone=locked.phone or None,
                metadata={"contact_id": locked.pk},
                idempotency_key=f"contact-customer-{locked.pk}",
            )
            locked.stripe_customer_id = customer.id
            locked.save(update_fields=["stripe_customer_id", "updated_at"])
    contact.stripe_customer_id = locked.stripe_customer_id
    return contact.stripe_customer_id


def start_add_card(contact) -> str:
    """A SetupIntent on the contact's customer for an off-session card. Returns its client
    secret for `stripe.confirmCardSetup`."""
    intent = _stripe().SetupIntent.create(
        customer=contact_customer(contact),
        allowed_payment_method_types=["card"],
        usage="off_session",
        metadata={"contact_id": str(contact.pk)},
    )
    return intent.client_secret


def _fingerprint(details) -> str:
    """Stripe's fingerprint for the card, or "" when it sent none."""
    value = getattr(details, "fingerprint", None)
    return value if isinstance(value, str) else ""


def _record(contact, payment_method, *, used: bool) -> SavedCard:
    """Upsert the vault row for a card attached to the contact's customer. The first card a
    contact has becomes their default.

    One row per card, not per PaymentMethod. Entering the same card again — a second deposit
    paid with it, or Add card with a card already saved — makes Stripe a new PaymentMethod
    with the same `card.fingerprint`, and that updates the contact's existing row (expiry,
    and last used when it paid) rather than listing the card twice.

    The row keeps the NEWEST PaymentMethod for charging. It is the entry the bank has just
    confirmed, it carries the card's current expiry (a reissued card keeps its number and
    fingerprint but not its expiry), and it is the one the paying order's plan now holds —
    so Remove clears and detaches what that order would charge. Every live order still on
    an earlier entry of the card is moved onto the newest in the same transaction: same
    card, same customer, so nothing about what it charges changes, and Remove can never miss
    an order that holds a PaymentMethod the vault no longer lists. The earlier entry stays
    attached in Stripe, held by nothing. Rows saved before fingerprints were kept stay
    blank, and learn theirs the next time Stripe shows us their own PaymentMethod.
    """
    details = getattr(payment_method, "card", None)
    if details is None:
        raise CardError("That payment method isn't a card.")
    from apps.contacts.models import Contact

    fingerprint = _fingerprint(details)
    with transaction.atomic():
        # Lock the contact itself: locking their cards locks nothing when they have none,
        # and then two first cards could both become the default.
        Contact.objects.select_for_update().filter(pk=contact.pk).first()
        card = SavedCard.objects.filter(stripe_payment_method_id=payment_method.id).first()
        if card is not None and card.contact_id != contact.pk:
            raise CardError("That card is saved for a different customer.")
        fields = []
        if card is None and fingerprint:
            card = (
                SavedCard.objects.filter(contact=contact, fingerprint=fingerprint)
                .order_by(*_BY_RECENT_USE)
                .first()
            )
            if card is not None:
                _adopt_entry(card, payment_method.id, details)
                fields += ["stripe_payment_method_id", "brand", "last4", "exp_month", "exp_year"]
        if card is None:
            card = SavedCard.objects.create(
                contact=contact,
                stripe_payment_method_id=payment_method.id,
                brand=details.brand or "",
                last4=details.last4,
                exp_month=details.exp_month,
                exp_year=details.exp_year,
                fingerprint=fingerprint,
            )
            if not SavedCard.objects.filter(contact=contact, is_default=True).exists():
                card.is_default = True
                fields.append("is_default")
        elif fingerprint and not card.fingerprint:
            card.fingerprint = fingerprint
            fields.append("fingerprint")
        if used:
            card.last_used_at = timezone.now()
            fields.append("last_used_at")
        if fields:
            card.save(update_fields=[*fields, "updated_at"])
    return card


def _adopt_entry(card: SavedCard, pm_id: str, details) -> None:
    """Point `card` at `pm_id`, a newer entry of the same card, and move every live order
    on its old entry with it. One save per plan, never a queryset update: plans are in the
    audit log, and a bulk write would leave the move out of it. Saved by the caller."""
    old_pm = card.stripe_payment_method_id
    for plan in PaymentPlan.objects.filter(stripe_payment_method_id=old_pm).exclude(
        lead__status=_lead_status().LOST
    ):
        plan.stripe_payment_method_id = pm_id
        plan.save(update_fields=["stripe_payment_method_id", "updated_at"])
    card.stripe_payment_method_id = pm_id
    card.brand = details.brand or card.brand
    card.last4 = details.last4
    card.exp_month = details.exp_month
    card.exp_year = details.exp_year


def finish_add_card(contact, setup_intent_id: str) -> SavedCard:
    """Read the confirmed SetupIntent back from Stripe and record its card. Refuses one that
    isn't finished or belongs to someone else's customer."""
    intent = _stripe().SetupIntent.retrieve(setup_intent_id, expand=["payment_method"])
    if intent.status != "succeeded":
        raise CardError("The card wasn't confirmed. Please try again.")
    if not contact.stripe_customer_id or intent.customer != contact.stripe_customer_id:
        raise CardError("That card belongs to a different customer.")
    return _record(contact, intent.payment_method, used=False)


def remember_card(plan: PaymentPlan, payment_method) -> None:
    """A payment on `plan` saved a card. When the plan is on its contact's own Stripe
    customer and the card is attached to it, the card is the contact's — put it in the vault.
    Anything else is left alone: a legacy order's card, and a detached card coming back on a
    late webhook or a held deposit's capture (it has no customer).

    Bookkeeping only: the payment has already succeeded, so nothing here may break it."""
    contact = plan.lead.contact
    customer = getattr(payment_method, "customer", None)
    if not contact.stripe_customer_id or plan.stripe_customer_id != contact.stripe_customer_id:
        return
    if customer != contact.stripe_customer_id:
        return
    try:
        _record(contact, payment_method, used=True)
    except Exception:
        logger.exception("saving a paid card to the vault failed (plan %s)", plan.pk)


def make_default(card: SavedCard) -> SavedCard:
    """`card` becomes the contact's only default. A vault preference only: an order holds a
    card once the customer pays on it, never because it is the default (Moe, 2026-10-24)."""
    from apps.contacts.models import Contact

    with transaction.atomic():
        Contact.objects.select_for_update().filter(pk=card.contact_id).first()
        rows = SavedCard.objects.filter(contact_id=card.contact_id)
        rows.exclude(pk=card.pk).update(is_default=False)
        rows.filter(pk=card.pk).update(is_default=True)
    card.refresh_from_db()
    return card


def plans_holding(card: SavedCard) -> list[PaymentPlan]:
    """Orders that would charge this card for a balance they still owe."""
    return list(
        PaymentPlan.objects.filter(
            stripe_payment_method_id=card.stripe_payment_method_id,
            balance_status__in=_OWING,
            lead__status=_lead_status().BOOKED,
        )
        .select_related("lead")
        .order_by("lead__pk")
    )


def remove_card(card: SavedCard) -> list:
    """Remove the card. It comes off every live order that holds it, in the same
    transaction as the vault row goes — not only the ones that still owe a balance: a paid
    order can still charge its card for the final bill, and an engaged order's held deposit
    would put it back on capture. So nothing can charge it after this (the balance cron
    skips a card-less plan; the deposit report surfaces it). Then it is detached in Stripe.
    Past charges keep the card they were paid with. Returns the leads that still owed a
    balance on it — the ones the confirm named."""
    from apps.contacts.models import Contact

    with transaction.atomic():
        Contact.objects.select_for_update().filter(pk=card.contact_id).first()
        card = SavedCard.objects.get(pk=card.pk)  # re-read under the lock
        holding = plans_holding(card)
        live = PaymentPlan.objects.filter(
            stripe_payment_method_id=card.stripe_payment_method_id
        ).exclude(lead__status=_lead_status().LOST)
        # One save per plan, never a queryset update: plans are in the audit log, and each
        # order's history should say its card was taken off.
        for plan in live:
            plan.stripe_payment_method_id = plan.card_brand = plan.card_last4 = ""
            plan.save(
                update_fields=["stripe_payment_method_id", "card_brand", "card_last4", "updated_at"]
            )
        was_default = card.is_default
        contact_id = card.contact_id
        pm_id = card.stripe_payment_method_id
        card.delete()
        if was_default:
            nxt = SavedCard.objects.filter(contact_id=contact_id).order_by(*_BY_RECENT_USE).first()
            if nxt is not None:
                SavedCard.objects.filter(pk=nxt.pk).update(is_default=True)
    try:
        _stripe().PaymentMethod.detach(pm_id)
    except Exception:
        # The vault and the orders are already safe; Stripe still holding the card can
        # only mean it's never charged again from here. Logged for the office, not raised.
        logger.exception("detaching a removed card from Stripe failed (contact %s)", contact_id)
    return [p.lead for p in holding]
