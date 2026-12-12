import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests
import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.accounts.permissions import payment_access_required
from apps.billing import selectors as billing_selectors
from apps.core.choices import Channel
from apps.dispatch import selectors as dispatch_selectors
from apps.integrations.podium import PodiumAPIError, PodiumNotConnected, describe_error
from apps.leads import contact_roles
from apps.leads import services as lead_services
from apps.leads.models import HISTORY_CLOSED, Lead
from apps.messaging import history as message_history
from apps.reservations import editor as reservation_editor
from apps.reservations import groups
from apps.reservations.greeter_views import order_greeter_context
from apps.reservations.greeters import ORDER_GREETERS, TRIP_GREETERS
from apps.reservations.models import Stop
from apps.tasks import selectors as task_selectors

from . import ledger, payables, reports, services, webhooks
from .models import AffiliatePayable

logger = logging.getLogger(__name__)


@csrf_exempt
def stripe_webhook(request):
    """Verify the Stripe signature, then reconcile the event.

    The handler gets plain data: a stripe-python 15 `Event` is not a dict (`.get`,
    `dict(event)` raise), and `to_dict()` converts it all the way down."""
    sig = request.META.get("HTTP_STRIPE_SIGNATURE", "")
    try:
        event = stripe.Webhook.construct_event(request.body, sig, settings.STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.error.SignatureVerificationError):
        return HttpResponseBadRequest("Invalid signature.")
    try:
        webhooks.handle_delivery(event.to_dict())
    except webhooks.EventInFlight:
        # Another delivery of this event is mid-handling: Stripe retries a non-2xx later.
        return HttpResponse(status=409)
    return HttpResponse(status=200)


@login_required
def order_detail(request, lead_id):
    """One order: its trips, who is driving each of them, and its money.

    An order is a BOOKED lead — there is no Order model — so anything else redirects to
    the quote workspace, where that record actually lives, rather than 404ing on a lead
    that plainly exists.

    The trip lines and the money block are the same partials the workspace renders. What
    is different here is the emphasis: ops gets coverage and Edit, not the whole
    build-a-quote action set.
    """
    lead = get_object_or_404(
        Lead.objects.select_related(
            "contact__conversation", "payment", "billing_group__account"
        ).prefetch_related(
            "reservations__vehicle",
            "reservations__service_type",
            "reservations__extras",  # the editor's drafts list them; one query, not one per trip
            TRIP_GREETERS,
            "reservations__named_passengers",
            "reservations__cancelled_by",  # the trip line's cancel line names who
            Prefetch(
                "reservations__stops",
                queryset=Stop.objects.select_related(
                    "airport", "airline", "flight", "flight__airport", "flight__airline"
                ).order_by("sequence"),
            ),
            dispatch_selectors.coverage_prefetch("reservations__assignments"),
        ),
        pk=lead_id,
    )
    if lead.status != Lead.Status.BOOKED:
        return redirect("lead_detail", pk=lead.pk)

    reservations = task_selectors.attach_green_lit(
        dispatch_selectors.attach_coverage(lead.reservations.all())
    )
    # A cancelled trip's Restore button and what its dialog says (no query without one).
    services.attach_restore(lead, reservations, request.user)
    plan = getattr(lead, "payment", None)
    # The totals, journal, charges and cards: empty without payments access.
    money = reports.money_context(lead, request.user)
    owed = money["balances"]["remaining"] if money["balances"] else None
    return render(
        request,
        "orders/order_detail.html",
        {
            "nav": "orders",
            "page_title": lead.quote_no,
            "lead": lead,
            # A linked set is several trips in the database and one line here (APC-14).
            "reservation_lines": groups.as_lines(reservations),
            "reservations": reservations,
            **order_greeter_context(lead, request.user),
            "order_tasks": task_selectors.checklist_for_order(lead),
            "is_booked": True,
            **lead_services.feedback_context(lead),
            **contact_roles.people_context(lead),
            # The same trip editor the quote workspace opens, fed identically.
            **reservation_editor.editor_context(request, lead, reservations),
            **reports.authorized_hold(lead),
            # The cleaning hold's line on the money card (APC-95).
            **reports.cleaning_hold(lead),
            "payment": plan,
            **money,
            "stripe_pk": settings.STRIPE_PUBLISHABLE_KEY,
            **billing_selectors.paid_by_context(lead),
            # The header's Payment button and the modal behind it (spec 2026-12-04 §5.5).
            **reports.payment_summary(lead),
            # Whether the customer's quote and pay link has expired, beside what sends it.
            "link_status": lead_services.link_status(lead, remaining=owed),
            "message_history": message_history.for_lead(lead),
        },
    )


# Filters that sort orders by their money; they mean nothing to a user who cannot see it.
_MONEY_FILTERS = ("failed", "ar", "recognized")


@login_required
def orders_list(request):
    """Booked orders. Every agent sees the orders, their customers and their totals; the
    finance strip, the money columns and the money filters need payments access."""
    can_see_money = request.user.has_payments_access
    leads = (
        Lead.objects.filter(status=Lead.Status.BOOKED)
        .select_related("contact", "payment")
        .prefetch_related("reservations", ORDER_GREETERS)
        .order_by("-created_at")
    )
    status_filter = request.GET.get("filter", "all")
    if not can_see_money and status_filter in _MONEY_FILTERS:
        status_filter = "all"
    # The engaged queue is a different shape from the finance table — a time-boxed
    # worklist, not a money ledger — so it renders its own rows rather than being squeezed
    # into nine columns of totals.
    awaiting = reports.awaiting_confirmation_rows()
    if not can_see_money:
        return render(
            request,
            "orders/order_list.html",
            {
                "orders": [{"lead": lead} for lead in leads],
                "awaiting": awaiting,
                "awaiting_summary": reports.awaiting_confirmation_summary(rows=awaiting),
                "filter": status_filter,
                "nav": "orders",
                "page_title": "Orders",
                "summary": None,
                "channels": Channel.choices,
                "agent_options": lead_services.agent_options(),
            },
        )
    orders = []
    for lead in leads:
        bals = ledger.order_balances(lead)
        bals["refunds_paid"] = ledger.refunds_paid(lead)
        plan = getattr(lead, "payment", None)
        orders.append({"lead": lead, "balances": bals, "plan": plan})
    if status_filter == "failed":
        orders = [o for o in orders if o["plan"] and o["plan"].balance_status == "failed"]
    elif status_filter == "ar":
        orders = [o for o in orders if o["balances"]["ar"] > 0]
    elif status_filter == "recognized":
        orders = [
            o for o in orders if o["balances"]["deferred"] == 0 and o["balances"]["recognized"] > 0
        ]
    summary = {
        key: sum((o["balances"][key] for o in orders), Decimal("0.00"))
        for key in ("collected", "deferred", "recognized", "ar")
    }
    # 'total refunded' on the strip: all cash refunded, not only earned revenue (PAY-15).
    summary["refunded"] = sum((o["balances"]["refunds_paid"] for o in orders), Decimal("0.00"))
    return render(
        request,
        "orders/order_list.html",
        {
            "orders": orders,
            "awaiting": awaiting,
            "awaiting_summary": reports.awaiting_confirmation_summary(rows=awaiting),
            "filter": status_filter,
            "nav": "orders",
            "page_title": "Orders",
            "summary": summary,
            "channels": Channel.choices,
            "agent_options": lead_services.agent_options(),
        },
    )


def _plan(lead_id):
    lead = get_object_or_404(Lead, pk=lead_id)
    return lead, getattr(lead, "payment", None)


@login_required
@payment_access_required
@require_POST
def order_refund(request, lead_id):
    lead, plan = _plan(lead_id)
    if lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return redirect("lead_detail", pk=lead_id)
    if plan:
        refundable = services.refundable_total(plan)
        try:
            amount = Decimal(request.POST.get("amount") or refundable)
            valid = amount.is_finite() and amount > 0 and amount == amount.quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError):
            valid = False
        if not valid:
            messages.error(request, "Enter a valid refund amount.")
            return redirect("lead_detail", pk=lead_id)
        if amount > refundable:
            # Refused outright rather than silently capped: staff asked for more than the
            # card can take back, which is worth knowing before anything moves (APC-75).
            messages.error(request, f"You can refund at most ${refundable:,.2f} to the card.")
            return redirect("lead_detail", pk=lead_id)
        try:
            refunded = services.refund_payment(plan, amount, notify=True)
        except stripe.error.StripeError as exc:
            messages.error(request, f"Stripe refused the refund: {exc.user_message or exc}")
            return redirect("lead_detail", pk=lead_id)
        messages.success(request, f"Refunded ${refunded}.")
    return redirect("lead_detail", pk=lead_id)


@login_required
@payment_access_required
@require_POST
def order_cancel_refund(request, lead_id):
    """Cancel the chosen trips (repeated ``trips=<pk>``; none = every live trip) and
    refund their money (APC-127). JSON for the page's dialog, a flash and redirect for a
    plain form post."""
    lead, _plan_ = _plan(lead_id)
    wants_json = "application/json" in request.headers.get("Accept", "")

    def fail(message: str, status: int = 400):
        if wants_json:
            return _json_error(message, status)
        messages.error(request, message)
        return redirect("lead_detail", pk=lead_id)

    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        return fail("Give a reason.")
    try:
        pks = [int(v) for v in request.POST.getlist("trips")]
    except ValueError:
        return fail("Pick the trips to cancel.")
    trips = list(lead.reservations.filter(pk__in=pks)) if pks else services._live_trips(lead)
    try:
        result = services.cancel_trips(
            lead,
            trips,
            user=request.user,
            reason=reason,
            covid=request.POST.get("covid") in ("1", "on", "true"),
        )
    except services.PaymentError as exc:
        return fail(str(exc))
    except stripe.error.StripeError as exc:
        # Stop before cancelling: a trip is never cancelled with money still on it
        # because Stripe said no. Whatever did refund is already on the books.
        return fail(
            f"Stripe refused the refund, so the trip was not cancelled: {exc.user_message or exc}"
        )
    # Flashed on both paths: the dialog posts for JSON and then reloads (PAY-16).
    if result.order_cancelled:
        messages.success(request, "Order cancelled and refunded.")
    else:
        n = len(result.cancelled)
        trips_ = f"{n} trip{'s' if n != 1 else ''}"
        messages.success(request, f"{trips_} cancelled and ${result.refunded:,.2f} refunded.")
    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "refunded": f"{result.refunded:.2f}",
                "cancelled": [t.pk for t in result.cancelled],
                "order_cancelled": result.order_cancelled,
            }
        )
    return redirect("lead_detail", pk=lead_id)


@login_required
@payment_access_required
@require_POST
def order_restore_trip(request, lead_id, trip_id):
    """Restore one cancelled trip; ``charge=1`` first charges the saved card what its
    cancellation refunded (`services.restore_trip`), and each repeated ``greeters=<pk>``
    (an order-level greeter cancelled with it) comes back with it. JSON for the page's
    dialog: 409 for a trip that is not, or is no longer, cancelled; 400 with the reason
    for anything else refused, a decline included (nothing was restored). The flash is
    the toast the page shows after it reloads."""
    lead = get_object_or_404(Lead, pk=lead_id)
    trip = get_object_or_404(lead.reservations, pk=trip_id)
    try:
        greeter_ids = [int(v) for v in request.POST.getlist("greeters")]
    except ValueError:
        return _json_error("Pick the greeters to bring back.")
    try:
        result = services.restore_trip(
            lead,
            trip,
            user=request.user,
            charge=request.POST.get("charge") in ("1", "on", "true"),
            greeter_ids=greeter_ids,
        )
    except services.TripNotCancelled as exc:
        return _json_error(str(exc), status=409)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    what = "Trip"
    if result.greeters:
        what = "Trip and its greeter" + ("s" if len(result.greeters) > 1 else "")
    if result.charged:
        card = result.card[:1].upper() + result.card[1:]
        said = f"{what} restored and ${result.charged:,.2f} charged to {card}."
    elif result.owed:
        said = f"{what} restored. ${result.owed:,.2f} was added to what the order owes."
    else:
        said = f"{what} restored."
    if result.order_rebooked:
        said += " The order is booked again."
    messages.success(request, said, extra_tags="toast")
    return JsonResponse(
        {
            "ok": True,
            "charged": f"{result.charged:.2f}",
            "owed": f"{result.owed:.2f}",
            "order_rebooked": result.order_rebooked,
            "message": said,
        }
    )


@login_required
@payment_access_required
@require_POST
def order_retry_balance(request, lead_id):
    lead, plan = _plan(lead_id)
    if lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return redirect("lead_detail", pk=lead_id)
    if plan:
        try:
            services.charge_balance(plan)
        except services.PaymentError as exc:
            messages.error(request, str(exc))
    return redirect("lead_detail", pk=lead_id)


def _json_error(message: str, status: int = 400):
    return JsonResponse({"ok": False, "error": message}, status=status)


def _setup_refused(lead: Lead) -> JsonResponse | None:
    """A draft has no payment setup, and a LimoAnywhere history order (APC-146) is closed as
    paid: the Payment modal's endpoints refuse both before any plan is made. (The pay link
    refuses a draft in `services._claim_pay_link`, under the order's lock.)"""
    if lead.status == Lead.Status.DRAFT:
        return _json_error("Add a trip before setting up payment.")
    if lead.imported_history:
        return _json_error(HISTORY_CLOSED)
    return None


@login_required
@payment_access_required
@require_POST
def order_confirm(request, lead_id):
    """APC verified availability — capture the held deposit and book the order (APC-26).

    The only place in the app that turns an authorization into money, so it is gated on
    payment access like every other capture, and it is the moment the customer's booking
    actually becomes real: LA push, balance schedule and the service-date messages all
    follow from the `book_lead` this triggers.
    """
    lead, _ = _plan(lead_id)
    if lead.imported_history:
        return _json_error(HISTORY_CLOSED)
    # Mirror of `order_cancel`'s guard. `record_payment` only calls `book_lead` from
    # NEW/QUOTED/ENGAGED, so capturing a hold on a lead someone has since marked LOST would
    # take the customer's money and never produce a booking, an LA push or a confirmation.
    if lead.status not in (Lead.Status.ENGAGED, Lead.Status.BOOKED):
        return _json_error("Only an engaged order can have its authorization captured.")
    try:
        services.confirm_order(lead, user=request.user)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    except stripe.error.StripeError as exc:
        # The hold can lapse on the issuer's clock between the page render and the click —
        # the queue deliberately still shows a Confirm button on a lapsed row. Say so
        # instead of 500ing into a generic "Request failed."
        return _json_error(
            getattr(exc, "user_message", None) or "Stripe could not capture this hold.",
            status=502,
        )
    messages.success(request, f"{lead.quote_no} confirmed — deposit captured.")
    return JsonResponse({"ok": True})


@login_required
@payment_access_required
@require_POST
def order_cancel(request, lead_id):
    """APC could not cover the trip — release the hold, no money ever moves (APC-26)."""
    lead, _ = _plan(lead_id)
    # Once captured, an order is cancelled through the refund path — this one only ever
    # releases a hold, and must not quietly mark a paid order lost with money still taken.
    if lead.status != Lead.Status.ENGAGED:
        return _json_error("Only an engaged order can have its authorization released.")
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        return _json_error("Give a reason.")
    try:
        services.cancel_order(lead, user=request.user, reason=reason)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    except stripe.error.StripeError as exc:
        return _json_error(
            getattr(exc, "user_message", None) or "Stripe could not release this hold.",
            status=502,
        )
    messages.success(request, f"{lead.quote_no} cancelled — the authorization was released.")
    return JsonResponse({"ok": True})


@login_required
@payment_access_required
@require_POST
def order_admin_intent(request, lead_id):
    lead, plan = _plan(lead_id)
    if refused := _setup_refused(lead):
        return refused
    plan = plan or services.ensure_plan(lead)
    try:
        charge, client_secret = services.create_admin_payment_intent(
            plan, request.POST.get("amount")
        )
    except services.PaymentError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, "client_secret": client_secret, "charge_id": charge.pk})


def _charge_toast(request, charge) -> None:
    """Say what a staff card charge did, on the page the browser reloads to: a toast,
    because the reload keeps the user scrolled down at the money card, below the banners."""
    if charge.status == charge.Status.FAILED:
        reason = charge.failure_reason or "no reason given"
        messages.error(request, f"The card was declined: {reason}", extra_tags="toast")
        return
    card = "the card on file"
    if charge.card_last4:
        card = f"{(charge.card_brand or 'card').title()} ••••{charge.card_last4}"
    messages.success(request, f"Charged ${charge.amount:,.2f} to {card}.", extra_tags="toast")


@login_required
@payment_access_required
@require_POST
def order_admin_complete(request, lead_id):
    lead, plan = _plan(lead_id)
    if lead.imported_history:
        return _json_error(HISTORY_CLOSED)
    if plan is None:
        return _json_error("No payment plan on this quote.")
    pi_id = (request.POST.get("payment_intent_id") or "").strip()
    if not pi_id:
        return _json_error("Missing payment intent.")
    opened = plan.charges.filter(stripe_payment_intent_id=pi_id).first()
    if opened is None:
        # Only an intent this order's Payment element opened (`order_admin_intent`), as the
        # customer's `quote_pay_complete` checks: an unknown or another order's intent must
        # not be booked here as this order's money.
        return _json_error("Unknown payment.")
    try:
        charge = services.record_payment(plan, pi_id, kind=opened.kind)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    _charge_toast(request, charge)
    return JsonResponse({"ok": True, "remaining": str(services.remaining_balance(lead))})


@login_required
@payment_access_required
@require_POST
def order_save_card(request, lead_id):
    lead, plan = _plan(lead_id)
    if refused := _setup_refused(lead):
        return refused
    plan = plan or services.ensure_plan(lead)
    pm_id = (request.POST.get("payment_method_id") or "").strip()
    if not pm_id:
        return _json_error("Missing payment method.")
    try:
        services.save_payment_method(plan, pm_id)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    plan.refresh_from_db()
    return JsonResponse({"ok": True, "card_brand": plan.card_brand, "card_last4": plan.card_last4})


@login_required
@payment_access_required
@require_POST
def order_charge_saved(request, lead_id):
    lead, plan = _plan(lead_id)
    if refused := _setup_refused(lead):
        return refused
    if plan is None:
        return _json_error("No payment plan on this quote.")
    try:
        charge = services.charge_saved_card(plan, request.POST.get("amount"))
    except services.PaymentError as exc:
        return _json_error(str(exc))
    _charge_toast(request, charge)
    lead.refresh_from_db()
    return JsonResponse(
        {
            "ok": True,
            "remaining": str(services.remaining_balance(lead)),
            "status": lead.status,
        }
    )


@login_required
@payment_access_required
@require_POST
def order_send_pay_link(request, lead_id):
    """Send the customer pay-page link over Podium (SMS preferred, email fallback) and
    record it as an outbound message on the conversation."""
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=lead_id)
    try:
        sent = services.send_pay_link(
            lead,
            base_url=request.build_absolute_uri("/")[:-1],
            sender_name=request.user.get_full_name() or request.user.username,
        )
    except services.PayLinkNotSent as exc:
        # The raw reasons (which can carry a settings path) go to the log, not the screen;
        # the link is the office's to hand over.
        logger.warning("pay link for lead %s reached nobody: %s", lead.pk, exc.errors)
        message = "The link could not be sent by text or email."
        if exc.texting_not_connected:
            message += " Texting is not connected: Settings → Integrations."
        return JsonResponse({"ok": False, "error": message, "link": exc.link}, status=502)
    except services.PaymentError as exc:
        return _json_error(str(exc))
    except (PodiumAPIError, PodiumNotConnected) as exc:
        logger.warning("link send for lead %s refused: %s", lead.pk, exc)
        return _json_error(describe_error(str(exc)), status=502)
    except requests.RequestException:
        # A timeout or refused connection never reaches PodiumAPIError (that wraps HTTP
        # errors only); report it as the gateway failure it is, not a 500.
        return _json_error("Could not reach Podium. Please try again.", status=502)
    answer = {"ok": True, "channel": sent.channel, "link": sent.link, **_payment_button(lead.pk)}
    # The send may have brought an expired link back: the panel's line says until when.
    if line := lead_services.link_status(lead).line:
        answer["link_line"] = line
    return JsonResponse(answer)


@login_required
@require_POST
def order_send_terms_link(request, lead_id):
    """APC-93 — send the customer the terms-acceptance link. Any staff member: it moves no
    money, and Customer Service owns the contract_signed task it closes."""
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=lead_id)
    try:
        channel = services.send_terms_link(
            lead,
            base_url=request.build_absolute_uri("/")[:-1],
            sender_name=request.user.get_full_name() or request.user.username,
        )
    except services.PaymentError as exc:
        return _json_error(str(exc))
    except (PodiumAPIError, PodiumNotConnected) as exc:
        logger.warning("link send for lead %s refused: %s", lead.pk, exc)
        return _json_error(describe_error(str(exc)), status=502)
    except requests.RequestException:
        # A timeout or refused connection never reaches PodiumAPIError (that wraps HTTP
        # errors only); report it as the gateway failure it is, not a 500.
        return _json_error("Could not reach Podium. Please try again.", status=502)
    return JsonResponse({"ok": True, "channel": channel})


# --- affiliate payables (APC-61): record only, nothing moves money -------------------


@login_required
@payment_access_required
@require_POST
def order_bill_to_account(request, lead_id):
    """APC-105: invoice the whole order to one of the customer's account groups."""
    from apps.billing import services as billing
    from apps.billing.models import AccountGroup

    lead = get_object_or_404(Lead, pk=lead_id)
    if refused := _setup_refused(lead):
        return refused
    raw = request.POST.get("group", "")
    group = (
        AccountGroup.objects.select_related("account").filter(pk=raw).first()
        if raw.isdigit()
        else None
    )
    if group is None:
        return _json_error("Pick a billing group.")
    try:
        billing.bill_to_account(
            lead, group, po_number=request.POST.get("po_number", ""), user=request.user
        )
    except billing.BillingError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, **_payment_button(lead.pk)})


def _payment_button(lead_id: int) -> dict:
    """The Payment button's label and state after a change, read fresh: the service saved
    its own locked copy of the order, not the one the view holds."""
    lead = Lead.objects.select_related("payment", "billing_group__account").get(pk=lead_id)
    summary = reports.payment_summary(lead)
    return {"label": summary["payment_label"], "state": summary["payment_state"]}


@login_required
@payment_access_required
@require_POST
def order_awaiting_account(request, lead_id):
    """Turn "Waiting on billing account" on (`on=1`) or off; answers the Payment button's
    new label and state."""
    lead = get_object_or_404(Lead, pk=lead_id)
    if refused := _setup_refused(lead):
        return refused
    try:
        services.set_awaiting_account(lead, request.POST.get("on") == "1")
    except services.PaymentError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, **_payment_button(lead.pk)})


@login_required
@payment_access_required
@require_POST
def order_set_po(request, lead_id):
    """Enter or change the PO on an order billed to an account."""
    from apps.billing import services as billing

    lead = get_object_or_404(Lead, pk=lead_id)
    try:
        lead = billing.set_po_number(lead, request.POST.get("po_number", ""), user=request.user)
    except billing.BillingError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, "po_number": lead.po_number})


@login_required
@payment_access_required
@require_POST
def order_bill_to_card(request, lead_id):
    """APC-105: back to card; the deposit and the balance schedule apply again."""
    from apps.billing import services as billing

    lead = get_object_or_404(Lead, pk=lead_id)
    if lead.imported_history:
        return _json_error(HISTORY_CLOSED)
    try:
        billing.bill_to_card(lead, user=request.user)
    except billing.BillingError as exc:
        return _json_error(str(exc))
    return JsonResponse({"ok": True, **_payment_button(lead.pk)})


def _payable(pk: int) -> AffiliatePayable:
    return get_object_or_404(
        AffiliatePayable.objects.select_related(
            "assignment__reservation", "assignment__vendor", "greeter__vendor"
        ),
        pk=pk,
    )


def _payable_ok(payable: AffiliatePayable) -> JsonResponse:
    payable.refresh_from_db()
    return JsonResponse({"ok": True, "payable": payables.payable_json(payable)})


@login_required
@payment_access_required
@require_POST
def payable_invoice(request, pk):
    payable = _payable(pk)
    raw = (request.POST.get("invoice_amount") or "").replace("$", "").replace(",", "").strip()
    try:
        amount = Decimal(raw) if raw else None
    except InvalidOperation:
        return _json_error("The invoice amount has to be an amount.")
    if amount is not None and (not amount.is_finite() or amount >= Decimal("99999999.995")):
        return _json_error("The invoice amount has to be an amount.")
    if amount is not None:
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    try:
        payables.record_invoice(
            payable,
            user=request.user,
            number=request.POST.get("invoice_number", ""),
            amount=amount,
            file=request.FILES.get("invoice_file"),
        )
    except payables.PayableError as exc:
        return _json_error(str(exc))
    return _payable_ok(payable)


@login_required
@payment_access_required
@require_POST
def payable_approve(request, pk):
    payable = _payable(pk)
    try:
        payables.approve(payable, user=request.user, note=request.POST.get("note", ""))
    except payables.PayableError as exc:
        return _json_error(str(exc))
    return _payable_ok(payable)


@login_required
@payment_access_required
@require_POST
def payable_paid(request, pk):
    payable = _payable(pk)
    try:
        payables.mark_paid(
            payable,
            user=request.user,
            method=request.POST.get("method", ""),
            reference=request.POST.get("reference", ""),
        )
    except payables.PayableError as exc:
        return _json_error(str(exc))
    return _payable_ok(payable)


@login_required
@payment_access_required
@require_POST
def payable_sync(request, pk):
    """Retry QuickBooks for one payable, now: its vendor if needed, its bill, its payment
    (APC-74). A person asked, so this one call may wait on Intuit."""
    from apps.integrations import qbo

    from . import qbo_bills

    payable = _payable(pk)
    if not qbo.is_connected():
        return _json_error("QuickBooks isn't connected.")
    try:
        reason = qbo_bills.push_everything_for(payable)
    except qbo.QboNotConnected as exc:
        return _json_error(str(exc))
    except qbo_bills.SyncPaused:
        return _json_error("QuickBooks couldn't be reached. Try again in a minute.", status=502)
    payable.refresh_from_db()
    return JsonResponse({"ok": True, "payable": payables.payable_json(payable), "reason": reason})


@login_required
@payment_access_required
@require_POST
def charge_qbo_sync(request, pk):
    """Retry one card receipt's QuickBooks push, now (APC-108): its customer first, then the
    receipt. A person asked, so this one call may wait on Intuit. Judged on the closing date
    QuickBooks has now (APC-109)."""
    from apps.billing import qbo_invoices, qbo_receipts
    from apps.billing.qbo_sync import current_realm
    from apps.integrations import qbo

    from .models import Charge

    charge = get_object_or_404(
        Charge.objects.select_related("reservation__lead__contact"),
        pk=pk,
        kind__in=(Charge.Kind.TRIP, Charge.Kind.HOLD, Charge.Kind.REFUND),
        reservation__isnull=False,
    )
    if not qbo.is_connected():
        return _json_error("QuickBooks isn't connected.")
    qbo_invoices.refresh_preferences_quietly()
    contact = charge.reservation.lead.contact
    try:
        if qbo_receipts.customer_ref(contact, current_realm()) is None:
            link = qbo_receipts.ensure_link(contact)
            if link is None or not qbo_receipts.push_customer(link):
                if link is not None:
                    link.refresh_from_db()
                return JsonResponse(
                    {
                        "ok": True,
                        "state": link.qbo_sync_state if link else charge.qbo_sync_state,
                        "error": (link.qbo_sync_error if link else "")
                        or qbo_receipts.WAITING_FOR_CUSTOMER,
                    }
                )
        qbo_receipts.push_receipt(charge)
    except qbo.QboNotConnected as exc:
        return _json_error(str(exc))
    except qbo_receipts.SyncPaused:
        return _json_error("QuickBooks couldn't be reached. Try again in a minute.", status=502)
    charge.refresh_from_db()
    return JsonResponse(
        {"ok": True, "state": charge.qbo_sync_state, "error": charge.qbo_sync_error}
    )


@login_required
@payment_access_required
def order_receipt(request, pk):
    """Staff view of a customer's receipt (APC-103): the same email the customer got, and
    whether it went."""
    from django.http import Http404
    from django.template.loader import render_to_string

    from . import receipts
    from .models import Charge

    charge = get_object_or_404(Charge.objects.select_related("reservation__lead__contact"), pk=pk)
    if not receipts.is_receipt(charge):
        raise Http404("Not a receipt")
    context = receipts.receipt_context(charge)
    return render(
        request,
        "payments/receipt.html",
        {
            "nav": "processing",
            "page_title": f"Receipt {charge.receipt_number}",
            "charge": charge,
            "trip": charge.reservation,
            "recipient": receipts.recipient(charge),
            "subject": receipts.subject(context),
            "email_html": render_to_string("email/trip_receipt.html", context),
        },
    )
