"""Podium inbox — conversation list, thread view, and outbound send.

The Podium API call itself lives in `apps.integrations.podium`; these views stay thin
(build the queryset / validate / persist the resulting Message row).
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP

from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count, DecimalField, Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.leads.models import Lead
from apps.reservations.greeters import ORDER_GREETERS

from . import events, history, services
from .models import Conversation, Message, Review

# Live leads shown under a thread; older or extra ones sit behind "+N more".
LEAD_RAIL_LIMIT = 5

FILTERS = ("open", "archived", "all")
FILTER_TABS = [("open", "Open"), ("archived", "Archived"), ("all", "All")]


def _conversations(q: str = "", conversation_filter: str = "open") -> QuerySet[Conversation]:
    """Conversations with at least one message, annotated for the inbox list."""
    qs = (
        Conversation.objects.filter(messages__isnull=False)
        .select_related("contact", "contact__company")
        .annotate(
            unread_count=Count(
                "messages",
                filter=Q(
                    messages__direction=Message.Direction.IN,
                    messages__read_at__isnull=True,
                ),
                distinct=True,
            ),
        )
        .distinct()
        .order_by("-last_message_at", "-id")
    )
    if conversation_filter == "open":
        qs = qs.filter(status=Conversation.Status.OPEN)
    elif conversation_filter == "archived":
        qs = qs.filter(status=Conversation.Status.ARCHIVED)
    if q:
        qs = qs.filter(
            Q(contact__name__icontains=q)
            | Q(contact__company__name__icontains=q)
            | Q(contact__phone__icontains=q)
        )
    return qs


def _is_planner_thread(conversation: Conversation, thread: list[Message]) -> bool:
    """The contact signs in to the planner portal, or the latest message came from it. A
    customer portal request (`customer_request`) shares the channel but is a customer's."""
    from apps.planners.models import PlannerAccount

    last = thread[-1] if thread else None
    if (
        last is not None
        and last.channel == Message.Channel.PORTAL
        and not hasattr(last, "customer_request")
    ):
        return True
    return PlannerAccount.objects.filter(contact_id=conversation.contact_id).exists()


@login_required
def inbox(request):
    """Conversation list + (optionally) the selected thread, marking it read."""
    q = request.GET.get("q", "").strip()
    conversation_filter = request.GET.get("filter", "open")
    if conversation_filter not in FILTERS:
        conversation_filter = "open"

    selected = None
    planner_thread = False
    thread_messages: list[Message] = []
    leads: list[Lead] = []
    more_leads = 0
    conversation_pk = request.GET.get("conversation")
    if conversation_pk:
        # Validate that conversation_pk is numeric to avoid ValueError → 500.
        if not conversation_pk.isdigit():
            raise Http404
        selected = get_object_or_404(
            Conversation.objects.filter(messages__isnull=False)
            .select_related("contact", "contact__company")
            .distinct(),
            pk=conversation_pk,
        )
        # Mark read before building list so response reflects cleared unread count.
        Message.objects.filter(
            conversation=selected, direction=Message.Direction.IN, read_at__isnull=True
        ).update(read_at=timezone.now())
        # A planner's (APC-68) or a customer's portal request carries its order, for the
        # bubble's marker.
        thread_messages = list(
            selected.messages.select_related(
                "planner_request__lead", "customer_request__reservation"
            )
        )
        # One conversation can spawn several quotes — the rail shows them all, so an
        # agent sees "2 quotes already" instead of creating a third by accident.
        # A planner's thread (APC-68) isn't a lead to qualify: the rail shows the weddings
        # they hold a role on, and Create lead is hidden.
        planner_thread = _is_planner_thread(selected, thread_messages)
        rail = (
            Lead.objects.real().filter(people__contact=selected.contact).distinct()
            if planner_thread
            else selected.contact.leads.real()
        )
        # Only leads still in play: a repeat customer's history would bury the thread.
        # The rest are one "+N more" link away, on the contact page.
        live = rail.filter(
            Q(status__in=[Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED])
            | Q(status=Lead.Status.BOOKED, reservations__pickup_date__gte=timezone.localdate())
        ).distinct()
        leads = list(
            live.select_related("payment")
            .prefetch_related("reservations", ORDER_GREETERS)
            .order_by("-id")[:LEAD_RAIL_LIMIT]
        )
        more_leads = rail.count() - len(leads)

    return render(
        request,
        "messaging/inbox.html",
        {
            "nav": "inbox",
            "page_title": "Inbox",
            "conversations": list(_conversations(q, conversation_filter)),
            "selected": selected,
            "thread_messages": thread_messages,
            "leads": leads,
            "more_leads": more_leads,
            "planner_thread": planner_thread,
            "conversation_filter": conversation_filter,
            "filter_tabs": FILTER_TABS,
            "q": q,
        },
    )


def composed(request: HttpRequest, contact: Contact) -> Message:
    """Send what a composer posted (JSON `channel` and `body`) to ``contact``. Raises
    `services.ComposeError`."""
    try:
        payload = json.loads(request.body or b"{}")
    except (ValueError, TypeError) as exc:
        raise services.ComposeError("Invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise services.ComposeError("Invalid payload.")
    return services.send_from_staff(
        contact,
        channel=(payload.get("channel") or "").strip(),
        body=(payload.get("body") or "").strip(),
        sender_name=request.user.get_full_name() or request.user.username,
    )


@login_required
@require_POST
def inbox_send(request: HttpRequest, pk: int) -> JsonResponse:
    """Send an outbound SMS/email through Podium and record the Message row."""
    conversation = get_object_or_404(Conversation.objects.select_related("contact"), pk=pk)
    try:
        message = composed(request, conversation.contact)
    except services.ComposeError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    return JsonResponse(
        {
            "ok": True,
            "message": {
                "id": message.pk,
                "direction": message.direction,
                "channel": message.channel,
                "body": message.body,
                "sent_at": message.sent_at.isoformat(),
            },
        }
    )


@login_required
@require_POST
def lead_message_send(request: HttpRequest, lead_pk: int) -> JsonResponse:
    """Text or email an order's customer from its own page. Answers with the order's
    messages, redrawn."""
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=lead_pk)
    try:
        composed(request, lead.contact)
    except services.ComposeError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=exc.status)
    html = render_to_string(
        "orders/_message_rows.html", {"message_history": history.for_lead(lead)}, request
    )
    return JsonResponse({"ok": True, "html": html})


@login_required
@require_POST
def conversation_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark a conversation as not-a-lead.

    Permanent until an agent unarchives it — later inbound messages are still recorded
    (see apps.messaging.services) but do not reopen the thread.
    """
    conversation = get_object_or_404(Conversation, pk=pk)
    conversation.status = Conversation.Status.ARCHIVED
    conversation.archived_at = timezone.now()
    conversation.archived_by = request.user
    conversation.save(update_fields=["status", "archived_at", "archived_by", "updated_at"])
    return redirect("inbox")


@login_required
@require_POST
def conversation_unarchive(request: HttpRequest, pk: int) -> HttpResponse:
    conversation = get_object_or_404(Conversation, pk=pk)
    conversation.status = Conversation.Status.OPEN
    conversation.archived_at = None
    conversation.archived_by = None
    conversation.save(update_fields=["status", "archived_at", "archived_by", "updated_at"])
    return redirect(f"{reverse('inbox')}?conversation={conversation.pk}")


@login_required
@require_POST
def conversation_create_lead(request: HttpRequest, pk: int) -> HttpResponse:
    """Qualify a conversation into a lead.

    Intentionally repeatable: one conversation can spawn several quotes, and each click
    produces a distinct lead. Mirrors `apps.leads.views.lead_create` minus the form —
    the contact already exists, and trip details belong in the quote workspace.
    """
    conversation = get_object_or_404(Conversation.objects.select_related("contact"), pk=pk)
    lead = Lead.objects.create(
        contact=conversation.contact,
        channel=Channel.PHONE,
        assigned_agent=request.user,
        status=Lead.Status.NEW,
    )
    events.emit("lead_created", lead)
    return redirect("lead_detail", pk=lead.pk)


@login_required
def review_list(request: HttpRequest) -> HttpResponse:
    """Review invites — delivery status + incoming ratings, newest first.

    One aggregate query: average + response count over rated reviews, plus a count of
    invites still outstanding (sent/pending, no rating yet).
    """
    reviews = Review.objects.select_related("lead", "lead__contact").order_by("-created_at")

    rated = Q(rating__isnull=False)
    outstanding = Q(
        rating__isnull=True,
        delivery_status__in=[Review.DeliveryStatus.PENDING, Review.DeliveryStatus.SENT],
    )
    agg = reviews.aggregate(
        avg=Avg(
            "rating",
            filter=rated,
            output_field=DecimalField(max_digits=4, decimal_places=2),
        ),
        responses=Count("id", filter=rated),
        pending=Count("id", filter=outstanding),
    )
    stats = {"avg": agg["avg"], "responses": agg["responses"], "pending": agg["pending"]}

    avg_stars = 0
    if stats["avg"] is not None:
        avg_stars = int(stats["avg"].to_integral_value(rounding=ROUND_HALF_UP))

    return render(
        request,
        "messaging/review_list.html",
        {
            "nav": "reviews",
            "page_title": "Reviews",
            "reviews": reviews,
            "stats": stats,
            "avg_stars": avg_stars,
        },
    )
