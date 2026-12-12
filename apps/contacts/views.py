"""Contacts directory — customer list with lifetime value, trips, and last activity."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError
from django.db.models import (
    Count,
    DecimalField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_POST

from apps.addresses.models import Address
from apps.addresses.smart_address import apply_posted_address
from apps.audit.children import track_address
from apps.billing import selectors as billing_selectors
from apps.core.choices import Channel
from apps.core.templatetags.phone_filters import phone_display
from apps.customers import staff_access as customer_access
from apps.leads.models import Lead
from apps.messaging.models import Message
from apps.payments.models import PaymentPlan
from apps.planners import selectors as planner_selectors
from apps.reservations.greeters import ORDER_GREETERS
from apps.tasks import schedule as task_schedule

from . import selectors, services
from .models import Company, Contact, ContactPhone

# Type-ahead results the modal shows at once — more than this is a search, not a pick.
SEARCH_LIMIT = 8


def _search_row(contact: Contact, leads: int) -> dict[str, object]:
    """One type-ahead row: exactly the fields the modal fills in, plus a trust signal."""
    return {
        "id": contact.pk,
        "name": contact.name,
        "company": contact.company.name if contact.company else "",
        "phone": contact.phone or "",
        "email": contact.email or "",
        "leads": leads,
    }


# Sentinel so contacts with no activity sort last (None isn't orderable against datetimes).
_NO_ACTIVITY = datetime.min.replace(tzinfo=UTC)
_LTV_FIELD = DecimalField(max_digits=12, decimal_places=2)
# A contact's leads, drafts left out, as an aggregate filter on the `leads` join.
_REAL_LEAD = ~Q(leads__status=Lead.Status.DRAFT)


def _imported_trips(**lead_filter):
    """Trips of booked orders imported from LimoAnywhere that have no payment plan: their
    booked totals stand in for the plan total lifetime value sums (APC-146)."""
    from apps.reservations.models import Reservation

    return Reservation.objects.filter(
        lead__status=Lead.Status.BOOKED,
        lead__imported_run__isnull=False,
        lead__payment__isnull=True,
        booked_total__isnull=False,
        **lead_filter,
    )


def _imported_greeters(**lead_filter):
    """The order-level greeters of those same orders, refunded ones left out: their booked
    totals count beside the trips'. A trip-level greeter is inside its trip's booked total
    already. (A plan order's greeters are in its plan's `quote_total`.)"""
    from apps.reservations.models import Greeter, Reservation

    return Greeter.objects.filter(
        reservation__isnull=True,
        lead__status=Lead.Status.BOOKED,
        lead__imported_run__isnull=False,
        lead__payment__isnull=True,
        **lead_filter,
    ).exclude(revenue_status=Reservation.RevenueStatus.REVERSED)


def _imported_ltv(**lead_filter):
    """`_imported_trips` and `_imported_greeters` summed per contact, as a correlated
    subquery each, added together."""

    def per_contact(rows):
        sums = rows.values("lead__contact").annotate(total=Sum("booked_total")).values("total")
        return Coalesce(
            Subquery(sums, output_field=_LTV_FIELD), Value(Decimal("0.00"), output_field=_LTV_FIELD)
        )

    return per_contact(_imported_trips(**lead_filter)) + per_contact(
        _imported_greeters(**lead_filter)
    )


def _imported_ltv_total(**lead_filter) -> Decimal:
    """Two aggregates: the trips', then the order greeters'."""
    trips = _imported_trips(**lead_filter).aggregate(total=Sum("booked_total"))["total"]
    greeters = _imported_greeters(**lead_filter).aggregate(total=Sum("booked_total"))["total"]
    return (trips or Decimal("0.00")) + (greeters or Decimal("0.00"))


@login_required
def contact_list(request: HttpRequest) -> HttpResponse:
    """Directory of contacts with SQL-computed LTV (booked plans only), trip count,
    and last-activity (latest lead or message). LTV uses a correlated Subquery so the
    trips Count join never multiplies the summed plan totals."""
    booked_ltv = (
        PaymentPlan.objects.filter(lead__contact=OuterRef("pk"), lead__status=Lead.Status.BOOKED)
        .values("lead__contact")
        .annotate(total=Sum("quote_total"))
        .values("total")
    )

    # The row set (scope + search) is the selector's, shared with the Excel export. `trips`
    # is guarded by distinct=True and LTV by its Subquery, so the annotations never
    # multiply rows.
    scope = selectors.clean_scope(request.GET.get("scope", "customers"))
    query = request.GET.get("q", "").strip()
    # A draft's lead row counts for nothing: `_REAL_LEAD` keeps it out of each aggregate on
    # the same join, so excluding it adds no query and no row.
    contacts = selectors.directory(scope, query).annotate(
        trips=Count("leads__reservations", distinct=True, filter=_REAL_LEAD),
        lifetime_value=Coalesce(
            Subquery(booked_ltv, output_field=_LTV_FIELD),
            Value(Decimal("0.00"), output_field=_LTV_FIELD),
        )
        + _imported_ltv(lead__contact=OuterRef("pk")),
        last_lead_at=Max("leads__updated_at", filter=_REAL_LEAD),
        last_message_at=Max("conversation__messages__created_at"),
        latest_lead_id=Max("leads__id", filter=_REAL_LEAD),
    )

    rows = list(contacts)
    for c in rows:
        stamps = [d for d in (c.last_lead_at, c.last_message_at) if d is not None]
        c.last_activity = max(stamps) if stamps else None
    rows.sort(key=lambda c: c.last_activity or _NO_ACTIVITY, reverse=True)

    total_ltv = sum((c.lifetime_value for c in rows), Decimal("0.00"))
    company_names = [(co.name, co.name) for co in Company.objects.order_by("name")]

    return render(
        request,
        "contacts/contact_list.html",
        {
            "nav": "contacts",
            "page_title": "Contacts",
            "contacts": rows,
            "total_contacts": len(rows),
            "total_ltv": total_ltv,
            "q": query,
            "scope": scope,
            "export_count": len(rows),
            "export_query": urlencode({"scope": scope, "q": query}),
            "scope_tabs": [("customers", "Customers"), ("all", "All contacts")],
            "channels": Channel.choices,
            "company_names": company_names,
        },
    )


@login_required
@require_GET
def contact_search(request: HttpRequest) -> JsonResponse:
    """Customer lookup for the New booking / New lead modal.

    `?q=` feeds the type-ahead dropdown. `?phone=&email=` answers "does this already
    exist?" for the inline hint — that arm goes through `find_match` so the E.164-vs-raw
    rules stay on the server instead of being re-implemented in the browser.
    """
    rows = (
        Contact.objects.search(request.GET.get("q", ""))
        .select_related("company")
        .annotate(lead_count=Count("leads", distinct=True, filter=_REAL_LEAD))
        .order_by("name")[:SEARCH_LIMIT]
    )
    match = Contact.objects.find_match(
        phone=request.GET.get("phone", ""), email=request.GET.get("email", "")
    )
    return JsonResponse(
        {
            "results": [_search_row(c, c.lead_count) for c in rows],
            "match": _search_row(match, match.leads.real().count()) if match else None,
        }
    )


@login_required
@require_POST
def contact_create(request: HttpRequest) -> HttpResponse:
    """Add-contact modal target — dedupes by phone/email and resolves the company
    name string to a Company FK via `match_or_create`."""
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, "Name is required.")
        return redirect("contact_list")
    contact = Contact.objects.match_or_create(
        name=name,
        company_name=request.POST.get("company", ""),
        phone=request.POST.get("phone", ""),
        email=request.POST.get("email", ""),
        channel=request.POST.get("channel", Channel.WEBSITE),
    )
    messages.success(request, f"Contact {contact.name} saved.")
    return redirect("contact_detail", pk=contact.pk)


# Leads still in play, for the header's "Open quotes" and the table's Open filter.
OPEN_STATUSES = (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED)
# The profile's order table shows this many; the directory is where you go for more.
PROFILE_ORDER_LIMIT = 25


def _contact_stats(contact: Contact, leads: list[Lead]) -> dict[str, object]:
    """Header numbers: lifetime value (the directory's booked-plan rule), booked orders,
    trips, and what is still open. `leads` is every lead, already carrying trip_count."""
    ltv = PaymentPlan.objects.filter(
        lead__contact=contact, lead__status=Lead.Status.BOOKED
    ).aggregate(total=Sum("quote_total"))["total"] or Decimal("0.00")
    if any(lead.imported_run_id for lead in leads):  # only then is there more to read
        ltv += _imported_ltv_total(lead__contact=contact)
    open_leads = [lead for lead in leads if lead.status in OPEN_STATUSES]
    return {
        "ltv": ltv,
        "orders": sum(lead.status == Lead.Status.BOOKED for lead in leads),
        "trips": sum(lead.trip_count for lead in leads),
        "open_quotes": len(open_leads),
        "open_value": sum((lead.quote_total for lead in open_leads), Decimal("0.00")),
    }


def _phones_payload(contact: Contact) -> list[dict[str, object]]:
    """Every number on file, texting first — the profile's Alpine state."""
    return [
        {
            "id": p.pk,
            "number": p.number,
            "display": phone_display(p.number),
            "label": p.label,
            "label_display": p.get_label_display(),
            "texting": p.texting,
        }
        for p in contact.phones.all()
    ]


@login_required
def contact_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """The customer profile — header stats, phone numbers, details, messages, orders."""
    contact = get_object_or_404(
        Contact.objects.select_related(
            "company", "customer_account__invited_by", "customer_account__revoked_by"
        ),
        pk=pk,
    )
    leads = list(
        contact.leads.real()
        .select_related("payment")
        .prefetch_related("reservations", ORDER_GREETERS)
        .annotate(trip_count=Count("reservations"))
        .order_by("-id")
    )
    for lead in leads:
        lead.is_open = lead.status in OPEN_STATUSES
    latest_message = (
        Message.objects.filter(conversation__contact=contact)
        .select_related("conversation")
        .order_by("-created_at")
        .first()
    )
    company_names = [(co.name, co.name) for co in Company.objects.order_by("name")]
    return render(
        request,
        "contacts/contact_detail.html",
        {
            "nav": "contacts",
            "page_title": contact.name,
            "contact": contact,
            "stats": _contact_stats(contact, leads),
            "leads": leads[:PROFILE_ORDER_LIMIT],
            "lead_total": len(leads),
            "latest_message": latest_message,
            # The New-lead modal opens already linked to this customer.
            "preset_contact": _search_row(contact, len(leads)),
            "phones": _phones_payload(contact),
            "phone_labels": ContactPhone.Label.choices,
            "channels": Channel.choices,
            "company_names": company_names,
            "primary_addr_url": reverse("contact_address_update", args=[contact.pk, "primary"]),
            "billing_addr_url": reverse("contact_address_update", args=[contact.pk, "billing"]),
            "ac_url": reverse("integrations:geocode_autocomplete"),
            # Cards and terms accounts — built in one selector so the profile and the
            # billing screen (Phase 6) can never disagree about what a customer owes.
            **billing_selectors.billing_context(contact),
            "planner_access": planner_selectors.access_for(contact),
            "customer_access": customer_access.access_for(contact),
        },
    )


def _phone_result(contact: Contact, action) -> JsonResponse:
    """Run one phone change and answer with the whole list, or the reason it can't."""
    try:
        action()
    except services.PhoneError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    contact.refresh_from_db()
    return JsonResponse({"ok": True, "phones": _phones_payload(contact)})


def _label(request: HttpRequest) -> str:
    label = request.POST.get("label", "")
    return label if label in ContactPhone.Label.values else ContactPhone.Label.MOBILE


@login_required
@require_POST
def contact_phone_add(request: HttpRequest, pk: int) -> JsonResponse:
    contact = get_object_or_404(Contact, pk=pk)
    return _phone_result(
        contact,
        lambda: services.add_phone(
            contact,
            request.POST.get("number", ""),
            label=_label(request),
            texting=request.POST.get("texting") == "true",
        ),
    )


@login_required
@require_POST
def contact_phone_update(request: HttpRequest, pk: int, phone_pk: int) -> JsonResponse:
    row = get_object_or_404(ContactPhone.objects.select_related("contact"), pk=phone_pk, contact=pk)
    return _phone_result(
        row.contact,
        lambda: services.update_phone(
            row, number=request.POST.get("number", ""), label=_label(request)
        ),
    )


@login_required
@require_POST
def contact_phone_texting(request: HttpRequest, pk: int, phone_pk: int) -> JsonResponse:
    row = get_object_or_404(ContactPhone.objects.select_related("contact"), pk=phone_pk, contact=pk)
    return _phone_result(row.contact, lambda: services.use_for_texting(row))


@login_required
@require_POST
def contact_phone_delete(request: HttpRequest, pk: int, phone_pk: int) -> JsonResponse:
    row = get_object_or_404(ContactPhone.objects.select_related("contact"), pk=phone_pk, contact=pk)
    return _phone_result(row.contact, lambda: services.remove_phone(row))


@login_required
@require_POST
def contact_update(request: HttpRequest, pk: int) -> HttpResponse:
    """Partial-field autosave for the contact profile — validates email, resolves company.

    Phone numbers are not here: they have their own endpoints (`contact_phone_*`).
    """
    contact = get_object_or_404(Contact, pk=pk)
    if "name" in request.POST and not request.POST.get("name", "").strip():
        return JsonResponse({"ok": False, "error": "Name cannot be blank."}, status=400)
    if "email" in request.POST:
        email = request.POST.get("email", "").strip()
        if email:
            try:
                validate_email(email)
            except ValidationError:
                return JsonResponse(
                    {"ok": False, "error": "Enter a valid email address."}, status=400
                )
    fields = []
    for f in ("name", "notes"):
        if f in request.POST:
            setattr(contact, f, request.POST.get(f, "").strip())
            fields.append(f)
    if "email" in request.POST:
        contact.email = request.POST.get("email", "").strip()
        fields.append("email")
    if "channel" in request.POST and request.POST["channel"] in Channel.values:
        contact.channel = request.POST["channel"]
        fields.append("channel")
    company_was = contact.company_id
    if "company" in request.POST:
        contact.company = Company.objects.get_or_create_by_name(request.POST.get("company", ""))
        fields.append("company")
    if "billing_same_as_primary" in request.POST:
        contact.billing_same_as_primary = request.POST["billing_same_as_primary"] == "true"
        fields.append("billing_same_as_primary")
    if fields:
        try:
            contact.save(update_fields=[*fields, "updated_at"])
        except IntegrityError:
            return JsonResponse(
                {"ok": False, "error": "That email is already used by another contact."},
                status=400,
            )
    if contact.company_id != company_was:
        from apps.tasks import services as task_services

        task_services.refresh_farm_in_for_contact(contact)  # APC-92
    return JsonResponse({"ok": True})


@login_required
def company_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Editable company profile — rolled-up LTV/orders/trips across its contacts."""
    company = get_object_or_404(Company.objects.select_related("billing_contact"), pk=pk)
    members = list(company.contacts.select_related("company").order_by("name"))
    ltv = PaymentPlan.objects.filter(
        lead__contact__company=company, lead__status=Lead.Status.BOOKED
    ).aggregate(total=Sum("quote_total"))["total"] or Decimal("0.00")
    ltv += _imported_ltv_total(lead__contact__company=company)
    orders = Lead.objects.filter(contact__company=company, status=Lead.Status.BOOKED).count()
    theirs = Lead.objects.real().filter(contact__company=company)
    trips = theirs.aggregate(n=Count("reservations"))["n"] or 0
    leads = list(theirs.select_related("contact").order_by("-id")[:10])
    return render(
        request,
        "contacts/company_detail.html",
        {
            "nav": "contacts",
            "page_title": company.name,
            "company": company,
            "farm_in_summary": task_schedule.farm_in_summary(),
            "members": members,
            "leads": leads,
            "stats": {"ltv": ltv, "orders": orders, "trips": trips},
            "contacts_for_billing": [(c.pk, c.name) for c in members],
        },
    )


@login_required
@require_POST
def company_update(request: HttpRequest, pk: int) -> HttpResponse:
    """Partial-field autosave for the company profile."""
    company = get_object_or_404(Company, pk=pk)
    fields = []
    if "name" in request.POST and request.POST.get("name", "").strip():
        company.name = request.POST["name"].strip()
        fields.append("name")
    if "notes" in request.POST:
        company.notes = request.POST.get("notes", "").strip()
        fields.append("notes")
    if "billing_contact" in request.POST:
        val = (request.POST.get("billing_contact") or "").strip()
        if val:
            try:
                pk_val = int(val)
            except ValueError:
                return JsonResponse(
                    {"ok": False, "error": "Select a valid billing contact."},
                    status=400,
                )
            if not Contact.objects.filter(pk=pk_val).exists():
                return JsonResponse(
                    {"ok": False, "error": "Select a valid billing contact."},
                    status=400,
                )
            company.billing_contact_id = pk_val
        else:
            company.billing_contact_id = None
        fields.append("billing_contact")
    if "gnet_grid_id" in request.POST:
        grid_id = request.POST.get("gnet_grid_id", "").strip() or None
        if grid_id and Company.objects.filter(gnet_grid_id=grid_id).exclude(pk=company.pk).exists():
            return JsonResponse(
                {"ok": False, "error": "That griddID belongs to another company."}, status=400
            )
        company.gnet_grid_id = grid_id
        fields.append("gnet_grid_id")
    flag_changed = False
    if "is_affiliate_account" in request.POST:
        flag = request.POST.get("is_affiliate_account") in ("1", "true", "on")
        flag_changed = flag != company.is_affiliate_account
        company.is_affiliate_account = flag
        fields.append("is_affiliate_account")
    if fields:
        try:
            company.save(update_fields=[*fields, "updated_at"])
        except IntegrityError:
            return JsonResponse(
                {"ok": False, "error": "A company with that name already exists."},
                status=400,
            )
    if flag_changed:
        # APC-92: the company's booked orders move to (or off) the farm-in payment clock.
        from apps.leads.models import Lead
        from apps.tasks import services as task_services

        task_services.refresh_farm_in(
            Lead.objects.filter(contact__company=company, status=Lead.Status.BOOKED)
        )
    return JsonResponse({"ok": True})


@login_required
@require_POST
def contact_address_update(request: HttpRequest, pk: int, slot: str) -> HttpResponse:
    """Lazy per-slot address-update endpoint. Lazily creates the slot's Address
    on first save and writes the posted fields."""
    if slot not in ("primary", "billing"):
        raise Http404("Unknown address slot.")
    contact = get_object_or_404(Contact, pk=pk)
    fk = f"{slot}_address"
    with track_address(contact, slot=fk):
        address = getattr(contact, fk)
        if address is None:
            address = Address.objects.create()
            setattr(contact, fk, address)
            contact.save(update_fields=[fk, "updated_at"])

        apply_posted_address(address, request.POST)
    return JsonResponse({"ok": True, "address_id": address.pk})
