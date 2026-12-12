"""Leads & Quotes — list, filter, and the quote/reservations detail view."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import replace
from datetime import date
from decimal import Decimal
from functools import wraps
from urllib.parse import urlencode

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.signing import BadSignature
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Prefetch, Window, prefetch_related_objects
from django.db.models.functions import RowNumber
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts.permissions import owner_admin_required
from apps.billing import selectors as billing_selectors
from apps.contacts import services as contact_services
from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.core.clock import staff_clock
from apps.core.phone import to_e164
from apps.dispatch import farm_in_drawer
from apps.dispatch import selectors as dispatch_selectors
from apps.dispatch.models import FarmInRequest
from apps.imports.models import ImportRun
from apps.messaging import events
from apps.messaging import history as message_history
from apps.notifications.models import Notification
from apps.payments import reports as payment_reports
from apps.payments import services as payment_services
from apps.public import services as public_services
from apps.public.wedding import (
    blank_payload,
    is_wedding_payload,
    venue_cap_line,
    wedding_answers,
)
from apps.reports import exports
from apps.reservations import editor as reservation_editor
from apps.reservations import groups
from apps.reservations import services as reservation_services
from apps.reservations.greeter_views import order_greeter_context
from apps.reservations.greeters import ORDER_GREETERS, TRIP_GREETERS, order_greeters_shown
from apps.reservations.models import Greeter, Reservation, Stop
from apps.tasks import schedule as task_schedule
from apps.tasks import selectors as task_selectors

from . import came_in as came_in_filter
from . import contact_roles, services
from . import pipeline as pipeline_rows
from .forms import ChangeCustomerForm, NewLeadForm, PortalWeddingForm
from .models import (
    HISTORY_CLOSED_CUSTOMER,
    Lead,
    LeadContact,
)

ZERO = Decimal("0.00")
LEADS_PAGE_SIZE = 50
# How many cards a pipeline column renders; the rest are a link to the Leads list.
PIPELINE_COLUMN_CARDS = 100
# The Leads list's tab of archived orders (`LeadQuerySet.archived`): not a status.
ARCHIVED = "archived"
ENGAGED_BOOK_REFUSED = "The deposit is on hold: book this order with Confirm & capture."
ENGAGED_LOST_REFUSED = "The deposit is on hold: use Cancel order to release it."

logger = logging.getLogger(__name__)


# What a list row reads off its trips: the first one's service name and date, the count, and
# every trip's price. One query for the page's trips, not one per row.
_TRIPS_FOR_ROWS = Prefetch(
    "reservations", queryset=Reservation.objects.select_related("service_type")
)


@login_required
def lead_list(request):
    status = request.GET.get("status", "").strip().lower()
    # A draft shows only under its own tab: every other view, the counts included, reads
    # `real()`.
    drafts = Lead.objects.filter(status=Lead.Status.DRAFT)
    everything = Lead.objects.real()
    if status == Lead.Status.DRAFT:
        leads = drafts
    elif status == ARCHIVED:
        leads = everything.archived()
    else:
        leads = everything
    leads = (
        leads.select_related("contact__company", "assigned_agent")
        .prefetch_related(_TRIPS_FOR_ROWS, ORDER_GREETERS)
        .order_by("-created_at")
    )
    if status in Lead.Status.values:
        leads = leads.filter(status=status)

    # What a pipeline column's "Show all N in the list" link carries, so the list it opens
    # is that column: the board's date filter, and the archive left out.
    came_in = came_in_filter.resolve(request.GET, timezone.localdate())
    leads = leads.came_in(came_in.start, came_in.end)
    archive_hidden = request.GET.get("archive") == "hide" and status != ARCHIVED
    if archive_hidden:
        leads = leads.not_archived()

    channel = request.GET.get("channel", "").strip().lower()
    if channel in Channel.values:
        leads = leads.filter(channel=channel)

    query = request.GET.get("q", "").strip()
    if query:
        leads = leads.search(query)

    by_status = dict(everything.order_by().values_list("status").annotate(n=Count("pk")))
    counts = {
        "all": sum(by_status.values()),
        **{s.value: by_status.get(s, 0) for s in Lead.Status},
        "draft": drafts.count(),
        ARCHIVED: everything.archived().count(),
    }

    page_obj = Paginator(leads, LEADS_PAGE_SIZE).get_page(request.GET.get("page"))
    context = {
        "nav": "leads",
        "page_title": "Leads & Quotes",
        "leads": page_obj.object_list,
        "page_obj": page_obj,
        "previous_link": (
            _page_link(request, page_obj.previous_page_number()) if page_obj.has_previous() else ""
        ),
        "next_link": _page_link(request, page_obj.next_page_number())
        if page_obj.has_next()
        else "",
        "counts": counts,
        "status_tabs": _status_tabs(request, status or "all", counts),
        "open_pipeline": Lead.objects.open_pipeline_value(),
        "status_filter": status or "all",
        "channel_filter": channel or "",
        "q": query,
        "came_in": came_in,
        "archive_hidden": archive_hidden,
        "narrowed_clear_url": _without(request, "range", "from", "to", "archive", "page"),
        "channels": Channel.choices,
        "agent_options": services.agent_options(),
    }
    return render(request, "leads/lead_list.html", context)


def _page_link(request: HttpRequest, page: int) -> str:
    """This list at `page`, keeping its tab, channel and search."""
    query = request.GET.copy()
    query["page"] = str(page)
    return "?" + urlencode({k: v for k, v in query.items() if v})


def _without(request: HttpRequest, *names: str) -> str:
    """This list's URL with `names` dropped from its query string."""
    query = {k: v for k, v in request.GET.items() if v and k not in names}
    return request.path + ("?" + urlencode(query) if query else "")


def _status_tabs(request: HttpRequest, current: str, counts: dict[str, int]) -> list[dict]:
    """The Leads list's status tabs as plain links, each keeping the search and channel (and
    starting again at page one). The Duplicate, Expired, Drafts and
    Archived tabs show only while there are any."""
    tabs = [("all", "All"), ("new", "New"), ("quoted", "Quoted")]
    tabs += [("engaged", Lead.Status.ENGAGED.label), ("booked", "Booked"), ("lost", "Lost")]
    tabs += [(s, s.label) for s in (Lead.Status.DUPLICATE, Lead.Status.EXPIRED) if counts[s]]
    tabs += [("draft", "Drafts")] if counts["draft"] else []
    tabs += [(ARCHIVED, "Archived")] if counts[ARCHIVED] else []
    rows = []
    for value, label in tabs:
        query = request.GET.copy()
        query["status"] = "" if value == "all" else value
        query.pop("page", None)
        rows.append(
            {
                "value": value,
                "label": label,
                "count": None if value == "all" else counts[value],
                "url": "?" + urlencode({k: v for k, v in query.items() if v}),
                "active": value == current,
            }
        )
    return rows


@login_required
def pipeline(request: HttpRequest) -> HttpResponse:
    """The sales pipeline (spec 2026-07-12 §1), as a board of lanes or, with `?view=list`,
    as a table of every status.

    Archived orders stay off the board; `?range=` or `?from=`/`?to=` narrows either view by
    the day the orders came in."""
    today = timezone.localdate()
    query = pipeline_rows.ListQuery.from_params(request.GET, today)
    listing = request.GET.get("view") == "list"
    came_in, path = query.came_in, request.path
    keep = {"view": "list"} if listing else {}
    others = {k: v for k, v in query.params().items() if k not in came_in.params and listing}
    return render(
        request,
        "leads/pipeline.html",
        {
            "nav": "pipeline",
            "page_title": "Pipeline",
            "view": "list" if listing else "board",
            "board_url": _with_query(path, came_in.params),
            "list_url": _with_query(path, {**came_in.params, "view": "list"}),
            "came_in": came_in,
            "came_in_chips": came_in_filter.chips(came_in, path, {**others, **keep}),
            "clear_url": _with_query(path, {**others, **keep}),
            **(_pipeline_list(request, query, today) if listing else _pipeline_board(came_in)),
        },
    )


def _with_query(path: str, params: dict[str, str]) -> str:
    return f"{path}?{urlencode(params)}" if params else path


def _pipeline_list(
    request: HttpRequest, query: pipeline_rows.ListQuery, today: date
) -> dict[str, object]:
    """One page of the list, its tabs with their counts, and its sortable headings."""
    path = request.path
    leads = pipeline_rows.with_facts(query.leads(today))
    page_obj = Paginator(leads, LEADS_PAGE_SIZE).get_page(request.GET.get("page"))

    def link(page: int = 1, **changes) -> str:
        extra = {"view": "list", **({"page": str(page)} if page > 1 else {})}
        return replace(query, **changes).url(path, **extra)

    headers = []
    for column in pipeline_rows.COLUMNS:
        on = query.sort == column.key
        headers.append(
            {
                "label": column.label,
                "aria_sort": ("descending" if query.desc else "ascending") if on else "none",
                "url": link(sort=column.key, desc=on and not query.desc) if column.sort else "",
            }
        )
    counts = query.counts()
    labels = {pipeline_rows.ALL: "All", **dict(Lead.Status.choices)}
    archived = Lead.objects.real().archived().came_in(query.came_in.start, query.came_in.end)
    export = reverse("pipeline_export")
    return {
        "query": query,
        "rows": [
            {"lead": lead, "facts": pipeline_rows.facts(lead, today)}
            for lead in page_obj.object_list
        ],
        "headers": headers,
        "tabs": [
            {
                "label": labels[key],
                "count": count,
                "url": link(status=key),
                "active": key == query.status,
            }
            for key, count in counts.items()
        ],
        "page_obj": page_obj,
        "previous_link": link(page_obj.previous_page_number()) if page_obj.has_previous() else "",
        "next_link": link(page_obj.next_page_number()) if page_obj.has_next() else "",
        "archived_count": archived.count(),
        "archive_url": link(archive=not query.archive),
        "export_links": {fmt: query.url(export, format=fmt) for fmt in exports.FORMATS},
    }


@login_required
@owner_admin_required
@require_GET
def pipeline_export(request: HttpRequest) -> HttpResponse:
    """Every order in the list view as it stands (all pages), as .xlsx or .csv. It carries
    customers' details, so it follows the contacts export: admins only, and logged."""
    fmt = request.GET.get("format", "xlsx")
    if fmt not in exports.FORMATS:
        return HttpResponseBadRequest("Unknown format")
    now = timezone.now()
    today = timezone.localdate(now)
    query = pipeline_rows.ListQuery.from_params(request.GET, today)
    columns = pipeline_rows.COLUMNS
    table = [
        [row[c.key] for c in columns]
        for row in (
            pipeline_rows.cells(lead, today)
            for lead in pipeline_rows.with_facts(query.leads(today))
        )
    ]
    content, content_type = exports.render_table("Pipeline", [c.label for c in columns], table, fmt)
    filename = f"pipeline-{today:%Y-%m-%d}.{fmt}"
    ImportRun.objects.create(
        kind=ImportRun.Kind.EXPORT,
        status=ImportRun.Status.APPLIED,
        screen=ImportRun.Screen.PIPELINE,
        user=request.user,
        filename=filename,
        filters=query.params(),
        counts={"rows": len(table)},
        applied_at=now,
    )
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response


def _pipeline_board(came_in: came_in_filter.CameIn) -> dict:
    """The board's lanes, its open value and how many orders sit in the archive.

    A lane holds its newest `PIPELINE_COLUMN_CARDS` cards of each status, while its count and
    value are the whole lane's. The queries don't grow with the leads. Booked starts with the
    orders awaiting confirmation, the hold that lapses soonest first, and their money is
    given apart (`awaiting_value`): it isn't booked until APC confirms."""
    board = Lead.objects.real().not_archived().came_in(came_in.start, came_in.end)
    lanes = pipeline_rows.LANES
    counts = dict(board.values_list("status").annotate(n=Count("pk")))
    values = _column_values(board)
    newest = Window(
        RowNumber(), partition_by=F("status"), order_by=[F("created_at").desc(), F("pk").desc()]
    )
    cards: dict[str, list[Lead]] = defaultdict(list)
    today = timezone.localdate()
    for lead in pipeline_rows.with_facts(
        board.filter(status__in=[s for group in lanes.values() for s in group])
        .annotate(place=newest)
        .filter(place__lte=PIPELINE_COLUMN_CARDS)
    ).order_by("-created_at", "-pk"):
        lead.facts = pipeline_rows.facts(lead, today)
        cards[lead.status].append(lead)
    _attach_holds(cards[Lead.Status.ENGAGED])
    columns = []
    for lane, statuses in lanes.items():
        leads = [lead for status in statuses for lead in cards[status]]
        count = sum(counts.get(status, 0) for status in statuses)
        waiting = Lead.Status.ENGAGED in statuses
        more = {**came_in.params, "status": str(lane), "view": "list"}
        columns.append(
            {
                "status": str(lane),
                "label": Lead.Status(lane).label,
                "leads": leads,
                "count": count,
                "value": values.get(lane, ZERO),
                "awaiting_value": values.get(Lead.Status.ENGAGED, ZERO) if waiting else ZERO,
                "more_url": (_with_query(reverse("pipeline"), more) if count > len(leads) else ""),
            }
        )
    return {
        "columns": columns,
        "open_value": sum(
            (values.get(s, ZERO) for s in (Lead.Status.NEW, Lead.Status.QUOTED)), ZERO
        ),
        "archived_count": Lead.objects.real().archived().count(),
        "archive_url": _list_link(status=ARCHIVED),
    }


def _attach_holds(leads: list[Lead]) -> None:
    """Give each order awaiting confirmation its held deposit (`lead.hold`) and put the one
    that lapses soonest first; one with no deadline goes last."""
    prefetch_related_objects(leads, "payment__charges")
    for lead in leads:
        lead.hold = payment_reports.authorized_hold(lead)
    leads.sort(
        key=lambda lead: (
            lead.hold["authorized_expires_at"] is None,
            lead.hold["authorized_expires_at"] or lead.created_at,
        )
    )


def _column_values(board) -> dict[str, Decimal]:
    """What each status's orders on `board` add up to: the sum of `Lead.quote_total`.

    One query for the trips and one for the order-level greeters, added up here. A trip's
    `line_total` is not a column: it is rate x hours, travel and garage time, a
    flat-or-percent discount, overtime at the discounted rate and gratuity, each rounded to
    the cent and the whole floored at zero. Rebuilding that in SQL would be a second copy of
    the pricing rules, free to drift from the one every quote and invoice uses. So the trip
    rows are read, never the orders."""
    values: dict[str, Decimal] = {}
    trips = (
        Reservation.objects.filter(lead__in=board)
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .annotate(lead_status=F("lead__status"))
        .order_by()
    )
    for trip in trips.iterator(chunk_size=2000):
        values[trip.lead_status] = values.get(trip.lead_status, ZERO) + trip.line_total
    # The order-level greeters, one more query: each is priced by `Greeter.total`, a refunded
    # one is left out like a refunded trip.
    greeters = (
        Greeter.objects.filter(lead__in=board, reservation__isnull=True)
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .annotate(lead_status=F("lead__status"))
        .order_by()
    )
    for greeter in greeters.iterator(chunk_size=2000):
        values[greeter.lead_status] = values.get(greeter.lead_status, ZERO) + greeter.total
    return values


def _list_link(**params: str) -> str:
    """The Leads list with these filters."""
    return reverse("lead_list") + "?" + urlencode(params)


def _wedding_state(lead) -> dict | None:
    """The wedding's saved answers, ready for `weddingPlanner()`, or None when this lead
    is not a wedding. `intake_payload` also archives Calendly bookings, so non-empty is
    not the test — see `is_wedding_payload`."""
    payload = lead.intake_payload or {}
    return dict(payload) if is_wedding_payload(payload) else None


def _wedding_trip_defaults(wedding_state: dict | None) -> dict:
    """What a new trip on a wedding starts with: the day and the occasion.

    The office builds a wedding's trips by hand, one after another, in the ordinary trip
    editor — retyping the date and re-picking "Wedding Transportation" on each is the
    part a computer should do. Everything else about a trip is the agent's call.
    """
    if wedding_state is None:
        return {}
    return {
        "date": wedding_state.get("wedding_date") or "",
        "serviceType": public_services.wedding_service_type().pk,
    }


@login_required
def lead_detail(request, pk):
    lead = get_object_or_404(
        Lead.objects.select_related(
            "contact__conversation", "contact", "assigned_agent", "billing_group__account"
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
            "notifications",
            # Who is driving each trip, for the shared trip line's driver chip. One
            # prefetch for the whole page — see dispatch.selectors.coverage_prefetch.
            dispatch_selectors.coverage_prefetch("reservations__assignments"),
        ),
        pk=pk,
    )
    reservations = lead.reservations.all()
    if lead.status == Lead.Status.BOOKED:
        # Only a booked trip can be assigned (`dispatch.services._claim`), so only then
        # does a trip carry `.coverage` and only then does the line render a driver chip.
        dispatch_selectors.attach_coverage(reservations)
        # The trip line's checklist icon (APC-54) — three queries for the whole order.
        task_selectors.attach_green_lit(reservations)
    # A cancelled trip's Restore button and what its dialog says (no query without one).
    payment_services.attach_restore(lead, reservations, request.user)
    # A linked set is several trips in the database and one line on the screen (APC-14).
    reservation_lines = groups.as_lines(reservations)

    wedding_state = _wedding_state(lead)
    payment_summary = payment_reports.payment_summary(lead)
    # The totals, journal, charges and cards: empty without payments access.
    money = payment_reports.money_context(lead, request.user)
    owed = money["balances"]["remaining"] if money["balances"] else None
    farm_in_req = lead.farm_in
    context = {
        "can_discard": services.can_discard(lead),
        **_farm_in_context(farm_in_req),
        "nav": "leads",
        "page_title": lead.quote_no,
        "lead": lead,
        "farm_in_summary": task_schedule.farm_in_summary() if lead.is_farm_in else "",
        "wedding_state": wedding_state,
        "wedding_answers": wedding_answers(wedding_state, clock=staff_clock),
        "wedding_venue_cap": venue_cap_line(wedding_state),
        "is_wedding": wedding_state is not None
        or any(reservation_services.is_wedding_trip(r) for r in reservations),
        # The held deposit + its deadline, for the Confirm/Cancel controls (APC-26).
        **payment_reports.authorized_hold(lead),
        # The cleaning hold's line on the money card (APC-95).
        **payment_reports.cleaning_hold(lead),
        "wedding_open": request.GET.get("wedding") == "1",
        "reservations": reservations,
        # Book now needs a trip still to run (a reopened order's trips stay cancelled).
        "has_live_trip": any(not r.is_cancelled for r in reservations),
        "payment": getattr(lead, "payment", None),
        **money,
        "stripe_pk": settings.STRIPE_PUBLISHABLE_KEY,
        **billing_selectors.paid_by_context(lead),
        # The header's Payment button and the modal behind it (spec 2026-12-04 §5.5).
        **payment_summary,
        # Whether the customer's quote and pay link has expired, beside what sends it.
        "link_status": services.link_status(lead, remaining=owed),
        "progress_items": [
            (key, key.capitalize(), state)
            for key, state in services.completion(
                lead, reservations, payment_summary["payment_state"]
            ).items()
        ],
        "channels": Channel.choices,
        "agents": services.agent_options(),
        "reservation_lines": reservation_lines,
        **order_greeter_context(lead, request.user),
        "order_tasks": task_selectors.checklist_for_order(lead),
        "is_booked": lead.status == Lead.Status.BOOKED,
        "message_history": message_history.for_lead(lead),
        **services.feedback_context(lead),
        **contact_roles.people_context(lead),
        # Everything the shared trip editor needs — the order page feeds it the same way.
        **reservation_editor.editor_context(
            request, lead, reservations, trip_defaults=_wedding_trip_defaults(wedding_state)
        ),
    }
    return render(request, "leads/lead_detail.html", context)


def _farm_in_context(req) -> dict:
    """What the GNet banner needs; empty keys for an ordinary lead."""
    if req is None:
        return {"farm_in": None, "farm_in_is_pending": False}
    pending = req.status == req.Status.PENDING
    res = req.reservation
    # Not `farm_in_pending`: that is the chrome context processor's header count.
    return {
        "farm_in": req,
        "farm_in_is_pending": pending,
        "farm_in_lead_lost": pending and req.lead.status == Lead.Status.LOST,
        "farm_in_needs_price": res.vehicle_id is None or res.line_total <= 0,
        "farm_in_price": res.line_total,
        "farm_in_pushes": [] if pending else list(req.pushes.order_by("created_at", "pk")),
        "farm_in_closed_reason": farm_in_drawer.closed_reason(req),
    }


@login_required
@require_POST
def lead_update(request, pk: int) -> JsonResponse:
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=pk)

    # Validate before writing anything.
    if "name" in request.POST and not request.POST.get("name", "").strip():
        return JsonResponse({"ok": False, "error": "Name cannot be blank."}, status=400)
    if "email" in request.POST:
        email_val = request.POST.get("email", "").strip()
        if email_val:
            try:
                validate_email(email_val)
            except ValidationError:
                return JsonResponse(
                    {"ok": False, "error": "Enter a valid email address."}, status=400
                )

    normalized_phone = None  # tri-state: None = key absent, "" = explicit clear, str = new value
    if "phone" in request.POST:
        phone_val = request.POST.get("phone", "").strip()
        if phone_val:
            normalized_phone = to_e164(phone_val)
            if normalized_phone is None:
                return JsonResponse(
                    {"ok": False, "error": "Enter a valid phone number."}, status=400
                )
        else:
            normalized_phone = ""

    # Day-of wedding details (APC-18) — usually filled by the couple on the T-7d link's
    # own form, but staff can key in what a couple calls in with the same field.
    normalized_day_of_phone = None  # tri-state, same convention as the contact phone above
    if "day_of_contact_phone" in request.POST:
        phone_val = request.POST.get("day_of_contact_phone", "").strip()
        if phone_val:
            normalized_day_of_phone = to_e164(phone_val)
            if normalized_day_of_phone is None:
                return JsonResponse(
                    {"ok": False, "error": "Enter a valid day-of contact phone number."},
                    status=400,
                )
        else:
            normalized_day_of_phone = ""

    contact = lead.contact
    contact_fields = []
    for field in ("name", "email"):
        if field in request.POST:
            setattr(contact, field, request.POST.get(field, "").strip())
            contact_fields.append(field)
    company_was = contact.company_id
    if "company" in request.POST:
        from apps.contacts.models import Company

        contact.company = Company.objects.get_or_create_by_name(request.POST.get("company", ""))
        contact_fields.append("company")
    if normalized_phone is not None:
        contact.phone = normalized_phone
        contact_fields.append("phone")
    if contact_fields:
        try:
            contact.save(update_fields=contact_fields + ["updated_at"])
        except IntegrityError:
            return JsonResponse(
                {"ok": False, "error": "That email is already used by another contact."},
                status=400,
            )
        if contact.company_id != company_was:
            from apps.tasks import services as task_services

            task_services.refresh_farm_in_for_contact(contact)  # APC-92

    lead_fields = []
    channel = request.POST.get("channel")
    if channel in Channel.values:
        lead.channel = channel
        lead_fields.append("channel")
    if "agent" in request.POST:
        agent_id = request.POST.get("agent") or None
        lead.assigned_agent_id = int(agent_id) if agent_id else None
        lead_fields.append("assigned_agent")
    if "wedding_name" in request.POST:
        lead.wedding_name = request.POST.get("wedding_name", "").strip()[:200]
        lead_fields.append("wedding_name")
    if lead_fields:
        lead.save(update_fields=lead_fields + ["updated_at"])
    # APC-64: the day-of contact is a role now. A field left out of the POST keeps the
    # role's current value; set_day_of_contact also keeps the old columns in step.
    if "day_of_contact_name" in request.POST or normalized_day_of_phone is not None:
        name, phone = contact_roles.day_of_contact(lead)
        if "day_of_contact_name" in request.POST:
            name = request.POST.get("day_of_contact_name", "")
        if normalized_day_of_phone is not None:
            phone = normalized_day_of_phone
        contact_roles.set_day_of_contact(lead, name=name, phone=phone)
    return JsonResponse({"ok": True})


@login_required
@require_POST
def lead_people_add(request, pk: int) -> JsonResponse:
    """The People card's add (APC-64): a role for an existing contact, or for someone new
    typed into the picker."""
    lead = get_object_or_404(Lead, pk=pk)
    try:
        row = contact_roles.add_person(
            lead,
            role=request.POST.get("role", ""),
            contact=request.POST.get("contact", ""),
            phone=request.POST.get("phone", ""),
        )
    except contact_roles.RoleError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "id": row.pk})


@login_required
@require_POST
def lead_people_remove(request, pk: int, row_pk: int) -> JsonResponse:
    row = get_object_or_404(LeadContact.objects.select_related("lead"), pk=row_pk, lead_id=pk)
    contact_roles.remove_person(row)
    return JsonResponse({"ok": True})


def _wants_json(request: HttpRequest) -> bool:
    return "application/json" in request.headers.get("Accept", "")


def _transition_refused(request: HttpRequest, message: str) -> HttpResponse:
    if _wants_json(request):
        return JsonResponse({"ok": False, "error": message}, status=400)
    return HttpResponse(message, status=400)


@login_required
@require_POST
def lead_mark_lost(request, pk: int) -> HttpResponse:
    lead = get_object_or_404(Lead, pk=pk)
    if lead.farm_in_requests.filter(status=FarmInRequest.Status.PENDING).exists():
        return _transition_refused(request, "Use Decline on the GNet request")
    # ENGAGED -> LOST is legal only as Cancel order (payments-gated), which releases the
    # held deposit. Lost here would strand the hold: Confirm and Cancel both refuse Lost.
    if lead.status == Lead.Status.ENGAGED:
        return _transition_refused(request, ENGAGED_LOST_REFUSED)
    try:
        services.mark_lost(lead, request.POST.get("reason") or "")
    except services.LeadStateError as exc:
        return _transition_refused(request, str(exc))
    if _wants_json(request):
        return JsonResponse({"ok": True, "status": lead.status})
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_mark_duplicate(request, pk: int) -> HttpResponse:
    lead = get_object_or_404(Lead, pk=pk)
    if lead.farm_in_requests.filter(status=FarmInRequest.Status.PENDING).exists():
        return _transition_refused(request, "Use Decline on the GNet request")
    try:
        services.mark_duplicate(lead)
    except services.LeadStateError as exc:
        return _transition_refused(request, str(exc))
    if _wants_json(request):
        return JsonResponse({"ok": True, "status": lead.status})
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_discard(request, pk: int) -> HttpResponse:
    lead = get_object_or_404(Lead, pk=pk)
    was_draft = lead.status == Lead.Status.DRAFT
    try:
        services.discard(lead)
    except services.LeadStateError as exc:
        return _transition_refused(request, str(exc))
    target = reverse("lead_list")
    if _wants_json(request):
        return JsonResponse({"ok": True, "redirect": target})
    messages.success(request, "Draft discarded." if was_draft else "Order discarded.")
    return redirect(target)


@login_required
@require_POST
def lead_reopen(request, pk: int) -> HttpResponse:
    lead = get_object_or_404(Lead, pk=pk)
    try:
        services.reopen(lead)
    except services.LeadStateError as exc:
        return _transition_refused(request, str(exc))
    if _wants_json(request):
        return JsonResponse({"ok": True, "status": lead.status})
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_mark_booked(request, pk: int) -> HttpResponse:
    lead = get_object_or_404(Lead, pk=pk)
    if lead.status == Lead.Status.BOOKED:
        if _wants_json(request):
            return JsonResponse({"ok": True, "status": lead.status})
        return redirect("lead_detail", pk=pk)
    # ENGAGED -> BOOKED is legal only as Confirm & capture (payments-gated): booking here
    # leaves the deposit merely held, and the pay page then asks for it again.
    if lead.status == Lead.Status.ENGAGED:
        return _transition_refused(request, ENGAGED_BOOK_REFUSED)
    if not lead.can_transition(Lead.Status.BOOKED):
        return _transition_refused(request, "Only new or quoted leads can be booked.")
    if not lead.reservations.exists():
        return _transition_refused(request, "Add at least one trip before booking.")
    if not services.has_live_trip(lead):
        return _transition_refused(request, services.NO_LIVE_TRIP)
    if lead.farm_in_requests.filter(status=FarmInRequest.Status.PENDING).exists():
        return _transition_refused(request, "Use Accept on the GNet request")
    try:
        services.book_lead(lead)
    except services.BookLeadError as exc:
        return _transition_refused(request, str(exc))
    if _wants_json(request):
        return JsonResponse({"ok": True, "status": lead.status})
    messages.success(request, "Order booked.")
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_reissue_quote(request, pk: int) -> HttpResponse:
    """Reissue an expired quote (APC-25) — fresh expiry + restarted touch-points, no re-send."""
    lead = get_object_or_404(Lead, pk=pk)
    try:
        expiry = services.reissue_quote(lead)
    except services.ReissueQuoteError as exc:
        messages.error(request, str(exc))
        return redirect("lead_detail", pk=pk)
    messages.success(request, f"Quote reissued — now expires {expiry:%b %-d, %Y}.")
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_send_quote(request, pk: int) -> JsonResponse:
    """Create/refresh the deposit plan, transition the lead, stamp the send/expiry, and
    deliver the public quote-page link on the requested channels. Returns the send result
    as JSON. ``channels`` (repeated POST field) selects "email"/"sms"; defaults to both."""
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=pk)
    base_url = request.build_absolute_uri("/")[:-1]
    raw = request.POST.getlist("channels") or ["email", "sms"]
    channels = {c for c in raw if c in {"email", "sms"}} or {"email", "sms"}
    result = services.send_quote(lead, base_url=base_url, channels=channels)
    return JsonResponse(result.as_dict(), status=result.http_status)


class _LinkExpired(Exception):
    """The token is genuine but its order's link has run out (`Lead.link_expired`)."""


def _expiring_link(*, as_json: bool = False):
    """Every public quote and pay view: once the order's link has expired (31 days after
    its final trip, or after the last send of it), answer the expired page instead, or for
    the pay page's own calls the error line its script shows. 410, and nothing about the
    order: a forwarded link must stop showing the trips. Forged tokens still 404."""

    def decorate(view):
        @wraps(view)
        def wrapped(request, token: str, *args, **kwargs):
            try:
                return view(request, token, *args, **kwargs)
            except _LinkExpired:
                if as_json:
                    return JsonResponse({"ok": False, "error": services.LINK_EXPIRED}, status=410)
                return render(
                    request,
                    "public/link_expired.html",
                    {
                        "company_phone": settings.COMPANY_PHONE,
                        "company_email": settings.COMPANY_EMAIL,
                    },
                    status=410,
                )

        return wrapped

    return decorate


@_expiring_link()
def quote_deposit_success(request, token: str) -> HttpResponse:
    """The landing page after a successful confirm. Also the `return_url` for a 3-D Secure
    challenge — Stripe appends `?payment_intent=…&redirect_status=succeeded`, and the
    `complete/` POST never ran, so reconcile it here. Idempotent against the webhook."""
    lead = _lead_from_token(token)
    plan = getattr(lead, "payment", None)

    pi_id = request.GET.get("payment_intent")
    if plan is not None and pi_id and request.GET.get("redirect_status") == "succeeded":
        charge = plan.charges.filter(stripe_payment_intent_id=pi_id).first()
        if charge is not None and charge.status != charge.Status.SUCCEEDED:
            from apps.payments.models import Charge

            try:
                # A 3-D Secure customer never runs the inline `complete` POST, so this
                # redirect is their only inline path — and a manual-capture deposit lands
                # here as `requires_capture`, which `record_payment` refuses (APC-26).
                if charge.kind == Charge.Kind.DEPOSIT:
                    payment_services.record_authorization(plan, pi_id)
                else:
                    payment_services.record_payment(plan, pi_id, kind=charge.kind)
            except payment_services.PaymentError:
                pass

    balance_amount = payment_services.remaining_balance(lead) if plan is not None else ZERO
    paid_in_full = plan is not None and balance_amount <= ZERO
    due = plan.balance_due_date if plan else None
    return render(
        request,
        "public/deposit_success.html",
        {
            "quote_no": lead.quote_no,
            "deposit_amount": plan.deposit_amount if plan else None,
            "paid_in_full": paid_in_full,
            "deposit_paid": plan is not None and plan.deposit_status == plan.DepositStatus.PAID,
            "balance_due": due,
            "balance_soon": due is not None and due <= plan._today() and balance_amount > ZERO,
            "balance_amount": balance_amount,
        },
    )


def _quote_page_context(lead: Lead, token: str, *, error: str = "") -> dict:
    plan = getattr(lead, "payment", None)
    is_expired = _quote_is_expired(lead)
    # A booked order is paid for, not quoted: its button follows what the pay page asks for.
    pay_kind, _ = payment_services.pay_state(lead)
    owes_on_booking = lead.status == Lead.Status.BOOKED and pay_kind is not None
    is_active = (lead.status == Lead.Status.QUOTED and not lead.quote_expired) or owes_on_booking
    # LimoAnywhere history (APC-146): paid and closed there, so no Book, Pay or terms here.
    closed = HISTORY_CLOSED_CUSTOMER if lead.imported_history else ""
    # The order's own greeters: their lines below, and `quote_total`, read this one fetch.
    prefetch_related_objects([lead], ORDER_GREETERS)
    return {
        "lead": lead,
        "token": token,
        "quote_no": lead.quote_no,
        "reservations": lead.reservations.select_related("vehicle").prefetch_related(
            Prefetch("stops", queryset=Stop.objects.select_related("airline").order_by("sequence")),
            "extras",
            "greeters",
            "named_passengers",
        ),
        "billing_contact": lead.effective_billing_contact,
        # The trip the expiry is counted from (`compute_quote_expiry`): "valid until" reads
        # in its pickup zone.
        "expiry_trip": lead.reservations.order_by(
            F("pickup_date").asc(nulls_last=True), "pickup_time", "pk"
        ).first(),
        "plan": plan,
        "deposit_pct": plan.deposit_pct if plan else None,
        "deposit_amount": plan.deposit_amount if plan else None,
        # Live, so the per-trip lines on the page always sum to it (spec 2026-10-25 §3); the
        # plan's snapshot stays the deposit basis (`deposit_amount` above).
        "quote_total": lead.quote_total,
        # Each its own line after the trips, so the lines add up to `quote_total`.
        "order_greeters": order_greeters_shown(lead),
        "is_active": is_active and not closed,
        "is_expired": is_expired,
        "is_booked": lead.status == Lead.Status.BOOKED and not owes_on_booking,
        "is_booking": lead.status == Lead.Status.BOOKED,
        "pay_button": "Pay deposit" if pay_kind == "deposit" else "Pay balance",
        "closed": closed,
        # APC-105: no deposit and no pay step; Book accepts the terms and books.
        "on_account": lead.on_account,
        "error": error,
    }


def _quote_page_opens(lead: Lead) -> bool:
    """Whether `quote_page` shows this order rather than 404ing: QUOTED, BOOKED, and a
    quote that went out and then EXPIRED, which says so."""
    if lead.status == Lead.Status.EXPIRED:
        return lead.quote_sent_at is not None
    return lead.status in (Lead.Status.QUOTED, Lead.Status.BOOKED)


def _quote_is_expired(lead: Lead) -> bool:
    """What the customer reads as "expired": a live quote past its valid-until date, or an
    order closed because its trips have passed."""
    if lead.status == Lead.Status.EXPIRED:
        return True
    return lead.status == Lead.Status.QUOTED and lead.quote_expired


@require_GET
@_expiring_link()
def quote_page(request, token: str) -> HttpResponse:
    """The customer-facing quote page a `send_quote` link points to. Forged/stale
    tokens 404; NEW, LOST and DUPLICATE leads (never quoted / dead) 404 too
    (`_quote_page_opens`)."""
    lead = _lead_from_token(token)
    if not _quote_page_opens(lead):
        raise Http404

    if lead.status == Lead.Status.QUOTED:
        if lead.quote_expired:
            already_notified = Notification.objects.filter(
                lead=lead, kind=Notification.Kind.QUOTE_EXPIRED
            ).exists()
            if not already_notified:
                Notification.notify(
                    lead,
                    Notification.Kind.QUOTE_EXPIRED,
                    title=f"Quote {lead.quote_no} expired",
                    detail="The customer opened an expired quote link.",
                )
        else:
            first_view = lead.quote_viewed_at is None
            lead.quote_view_count += 1
            lead.quote_last_viewed_at = timezone.now()
            fields = ["quote_view_count", "quote_last_viewed_at", "updated_at"]
            if first_view:
                lead.quote_viewed_at = lead.quote_last_viewed_at
                fields.append("quote_viewed_at")
            lead.save(update_fields=fields)
            if first_view:
                events.emit("quote_viewed", lead)

    return render(request, "public/quote.html", _quote_page_context(lead, token))


def _lead_from_token(token: str) -> Lead:
    try:
        lead = services.read_deposit_token(token)
    except (BadSignature, Lead.DoesNotExist):
        raise Http404 from None
    if lead.status == Lead.Status.DRAFT:
        raise Http404
    if lead.link_expired:
        raise _LinkExpired
    return lead


def _hold_was_released(lead: Lead) -> bool:
    """True once an authorization on this quote lapsed without ever being captured."""
    from apps.payments.models import Charge

    plan = getattr(lead, "payment", None)
    if plan is None:
        return False
    return plan.charges.filter(kind=Charge.Kind.DEPOSIT, status=Charge.Status.EXPIRED).exists()


@require_http_methods(["GET", "POST"])
@_expiring_link()
def quote_terms(request, token: str) -> HttpResponse:
    """APC-93 — the customer accepts the T&Cs by link (staff and phone bookings never see
    the pay page). Stamps exactly what the pay page's checkbox stamps, then re-evaluates the
    order's tasks so `contract_signed` closes at once rather than on the next cron tick."""
    from apps.reservations.services import trip_sheet_context
    from apps.tasks import services as task_services

    lead = _lead_from_token(token)
    accepted = lead.accepted_terms_at is not None
    # Only a booked order that never reached the pay page accepts here; a quote accepts on
    # the pay page, and pre-accepting here would hide that page's checkbox. A LimoAnywhere
    # history order (APC-146) accepts nothing: it is closed.
    can_accept = lead.status == Lead.Status.BOOKED and not accepted and not lead.imported_history
    error = False
    if request.method == "POST" and can_accept:
        if request.POST.get("accept") == "on":
            with transaction.atomic():
                services.accept_terms(lead)
                task_services.evaluate_lead(lead)
            return redirect("quote_terms", token=token)
        error = True
    sheets = []
    if can_accept:
        trips = lead.reservations.select_related("vehicle", "service_type").order_by(
            "pickup_date", "pickup_time", "pk"
        )
        sheets = [trip_sheet_context(r) for r in trips if not r.is_cancelled]
    return render(
        request,
        "public/terms_accept.html",
        {
            "quote_no": lead.quote_no,
            "contact_name": lead.contact.name,
            "sheets": sheets,
            "accepted": accepted,
            "accepted_on": lead.terms_accepted_on,
            "nothing_to_accept": not accepted and not can_accept,
            "error": error,
            "closed": HISTORY_CLOSED_CUSTOMER if lead.imported_history else "",
        },
        status=400 if request.method == "POST" and lead.imported_history else 200,
    )


@require_POST
@_expiring_link()
def quote_book_on_account(request, token: str) -> HttpResponse:
    """APC-105: an order billed to an account books from its quote page with no pay step.
    The terms checkbox is still the contract (APC-55), stamped exactly as the pay page
    stamps it. Only a live quote billed to an account; anything else 404s."""
    from apps.tasks import services as task_services

    lead = _lead_from_token(token)
    with transaction.atomic():
        # Locked: staff switching the order back to card mid-request must not leave it
        # booked with no deposit asked for.
        lead = Lead.objects.select_for_update().get(pk=lead.pk)
        if (
            not lead.on_account
            or lead.status != Lead.Status.QUOTED
            or lead.quote_expired
            or lead.imported_history
        ):
            raise Http404
        if lead.accepted_terms_at is None and request.POST.get("accept") != "on":
            return render(
                request,
                "public/quote.html",
                _quote_page_context(
                    lead, token, error="Please agree to the terms and conditions first."
                ),
            )
        services.accept_terms(lead)
        services.book_lead(lead)
        task_services.evaluate_lead(lead)
    return redirect("quote_page", token=token)


@require_GET
@_expiring_link()
def quote_pay(request, token: str) -> HttpResponse:
    """The customer pay page — deposit or balance, whichever is owed."""
    lead = _lead_from_token(token)
    kind, amount = payment_services.pay_state(lead)
    hold = payment_reports.authorized_hold(lead)
    return render(
        request,
        "public/pay.html",
        {
            "token": token,
            "quote_no": lead.quote_no,
            "lead": lead,
            # A pay link also goes out on a New order, whose quote page 404s.
            "has_quote_page": _quote_page_opens(lead),
            "pay_kind": kind,
            "amount": amount,
            "amount_cents": int(amount * 100),
            "is_expired": _quote_is_expired(lead),
            "is_closed": lead.is_closed,
            "closed": HISTORY_CLOSED_CUSTOMER if lead.imported_history else "",
            "on_account": lead.on_account,
            # ENGAGED has nothing to pay (`pay_state`) but is emphatically NOT paid —
            # the money is only held (APC-26). Without this the page falls through to
            # "paid in full", which is false and invites a chargeback.
            "is_engaged": lead.status == Lead.Status.ENGAGED,
            "held_amount": hold["authorized_held"],
            # A previous authorization on this quote was released by the issuer before we
            # confirmed (APC-26) — the page has to say so before asking for another.
            "hold_released": _hold_was_released(lead),
            "needs_terms": kind == "deposit" and lead.accepted_terms_at is None,
            # A booked order's deposit is captured as it lands: no hold to promise (PAY-11).
            "charged_now": kind == "deposit" and lead.status == Lead.Status.BOOKED,
            "trip_charge": payment_services.open_trip_link(lead.payment)
            if kind == "trip"
            else None,
            "stripe_pk": settings.STRIPE_PUBLISHABLE_KEY,
            "success_url": request.build_absolute_uri(
                reverse("quote_deposit_success", args=[token])
            ),
        },
    )


@require_POST
@_expiring_link(as_json=True)
def quote_pay_intent(request, token: str) -> JsonResponse:
    """Mint (or reuse) the PaymentIntent for whatever is owed. Token-keyed; CSRF still on."""
    lead = _lead_from_token(token)
    if lead.imported_history:
        return JsonResponse({"ok": False, "error": HISTORY_CLOSED_CUSTOMER}, status=400)
    kind, amount = payment_services.pay_state(lead)
    if kind is None:
        return JsonResponse(
            {"ok": False, "error": "There is nothing to pay on this quote."}, status=400
        )
    # The terms checkbox is the contract (APC-55). Enforced here, not just by the disabled
    # button: no deposit is opened for a customer who hasn't accepted.
    if kind == "deposit" and lead.accepted_terms_at is None:
        if request.POST.get("accept_terms") != "1":
            return JsonResponse(
                {"ok": False, "error": "Please agree to the terms and conditions first."},
                status=400,
            )
        services.accept_terms(lead)
    plan = payment_services.ensure_plan(lead)
    try:
        if kind == "trip":
            link = payment_services.open_trip_link(plan)
            if link is None:  # charged from the office between the page load and this click
                return JsonResponse(
                    {"ok": False, "error": "There is nothing to pay on this quote."}, status=400
                )
            _, secret = payment_services.open_intent_for(
                plan, kind=kind, amount=amount, reservation=link.reservation
            )
        else:
            _, secret = payment_services.open_intent_for(plan, kind=kind, amount=amount)
    except stripe.error.StripeError:
        logger.exception("pay page: Stripe refused the intent for lead %s", lead.pk)
        return JsonResponse(
            {"ok": False, "error": "We couldn't start the payment. Please try again."}, status=502
        )
    return JsonResponse({"ok": True, "client_secret": secret, "amount": str(amount)})


@require_POST
@_expiring_link(as_json=True)
def quote_pay_complete(request, token: str) -> JsonResponse:
    """Reconcile immediately after the customer confirms (the no-redirect path)."""
    lead = _lead_from_token(token)
    if lead.imported_history:
        return JsonResponse({"ok": False, "error": HISTORY_CLOSED_CUSTOMER}, status=400)
    plan = getattr(lead, "payment", None)
    pi_id = (request.POST.get("payment_intent_id") or "").strip()
    if plan is None or not pi_id:
        return JsonResponse({"ok": False, "error": "Missing payment."}, status=400)
    charge = plan.charges.filter(stripe_payment_intent_id=pi_id).first()
    if charge is None:
        # The token identifies the lead; an intent from another lead must not reconcile here.
        return JsonResponse({"ok": False, "error": "Unknown payment."}, status=400)
    from apps.payments.models import Charge

    try:
        # A deposit only authorizes at checkout (APC-26) — the intent is `requires_capture`,
        # not `succeeded`, so reconciling it as a payment would fail. The webhook is the
        # safety net; this is what makes the state flip feel instant.
        if charge.kind == Charge.Kind.DEPOSIT:
            payment_services.record_authorization(plan, pi_id)
        else:
            payment_services.record_payment(plan, pi_id, kind=charge.kind)
    except payment_services.PaymentError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    return JsonResponse({"ok": True})


def _form_errors(form, fallback: str) -> str:
    """The form's errors, each named by the field's label, not its key (LEAD-02)."""
    return (
        "; ".join(
            f"{form[k].label}: {e[0]}" if k in form.fields else e[0] for k, e in form.errors.items()
        )
        or fallback
    )


@login_required
@require_POST
def lead_create(request) -> HttpResponse:
    form = NewLeadForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_errors(form, "Could not create lead."))
        return redirect("lead_list")
    cd = form.cleaned_data
    picked = cd.get("contact_id")
    if picked is not None:
        # The agent explicitly said "this is that customer", so their edits are an
        # intentional profile update. `channel` stays out of it — see apply_booking_edits.
        contact = picked
        warning = contact_services.apply_booking_edits(
            contact,
            name=cd["name"],
            company=cd["company"],
            phone=cd["phone"],
            email=cd["email"],
        )
        if warning:
            messages.warning(request, warning)
    else:
        contact = Contact.objects.match_or_create(
            name=cd["name"],
            company_name=cd["company"],
            phone=cd["phone"],
            email=cd["email"],
            channel=cd["channel"],
        )
    intent = cd.get("intent")
    lead = Lead.objects.create(
        contact=contact,
        channel=cd["channel"],
        assigned_agent=cd["agent"],
        status=Lead.Status.DRAFT if intent in ("booking", "wedding") else Lead.Status.NEW,
        started_by=request.user,
        # A wedding from its first second, so the details card — and the way back into
        # Edit details — never depends on the agent finishing a first save.
        intake_payload=blank_payload() if intent == "wedding" else {},
    )
    if intent == "booking":
        # A draft: no welcome touch-points until a trip is saved.
        return redirect("lead_detail", pk=lead.pk)
    if intent == "wedding":
        return redirect(f"{reverse('lead_detail', args=[lead.pk])}?wedding=1")
    events.emit("lead_created", lead)
    return redirect("lead_detail", pk=lead.pk)


@login_required
@require_POST
def lead_change_customer(request, pk: int) -> HttpResponse:
    """Point an untouched order at the picked (or newly entered) customer. A picked
    customer's profile is left alone: unlike `lead_create`, picking is enough."""
    lead = get_object_or_404(Lead, pk=pk)
    if not services.can_discard(lead):
        # Before the form: a refused change must not create or match a contact.
        messages.error(request, services.CHANGE_CUSTOMER_REFUSED)
        return redirect("lead_detail", pk=pk)
    form = ChangeCustomerForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_errors(form, "Could not change the customer."))
        return redirect("lead_detail", pk=pk)
    cd = form.cleaned_data
    contact = cd["contact_id"] or Contact.objects.match_or_create(
        name=cd["name"],
        company_name=cd["company"],
        phone=cd["phone"],
        email=cd["email"],
        channel=lead.channel,
    )
    try:
        services.change_customer(lead, contact)
    except services.LeadStateError as exc:
        messages.error(request, str(exc))
    return redirect("lead_detail", pk=pk)


@login_required
@require_POST
def lead_wedding_save(request, pk: int) -> HttpResponse:
    """Save the office's edits to a wedding's details. Answers only — never the trips.

    No honeypot and no throttle, unlike the public POST — this one is behind auth.
    """
    lead = get_object_or_404(Lead.objects.select_related("contact"), pk=pk)
    form = PortalWeddingForm(request.POST)
    if not form.is_valid():
        messages.error(
            request,
            "; ".join(e[0] for e in form.errors.values()) or "Could not save the details.",
        )
        return redirect(f"{reverse('lead_detail', args=[lead.pk])}?wedding=1")
    public_services.update_wedding_details(lead, form.cleaned_data)
    services.leave_draft(lead)
    return redirect("lead_detail", pk=lead.pk)
