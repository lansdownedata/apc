"""Import, export and history endpoints (APC-141, spec §4.5, §9, §10). Owner-admin only,
except trips imported into an order (APC-144), which any staff user who can add a trip may run."""

from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.permissions import owner_admin_required
from apps.core.clock import staff_clock
from apps.leads.models import Lead
from apps.reports import registry

from . import la_import, la_match, la_parse, services, trips
from .models import ImportRun
from .screens import SCREENS, get_screen
from .xlsx import NOT_XLSX

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PAGE_SIZE = 50
NEED_XLSX = "Choose a .xlsx file to upload."


# How an export's filters read on the history page (spec §4.3).
FILTER_LABELS = {
    "scope": {"customers": "Customers", "all": "All contacts"},
    "status": {"active": "Active", "inactive": "Archived", "all": "All"},
}


def _xlsx(content: bytes, filename: str) -> HttpResponse:
    """A workbook download; the name is quoted (or RFC 5987-encoded) whatever was uploaded."""
    response = HttpResponse(content, content_type=XLSX)
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response


def _plural(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def _result(run: ImportRun) -> str:
    """The history page's Result cell: what an import did (or would do), or what an export
    pulled and through which filters — "Exported 1,204 contacts — Customers, search 'acme'"."""
    if run.kind == ImportRun.Kind.EXPORT:
        noun = SCREENS[run.screen].noun.removesuffix("s") if run.screen in SCREENS else "row"
        if run.screen == ImportRun.Screen.PIPELINE:
            noun = "lead"
        text = f"Exported {_plural(run.counts.get('rows', 0), noun)}"
        if run.screen == ImportRun.Screen.REPORTS:
            key = run.filters.get("report", "")
            report = registry.get(key)
            return f"{text} of {report.title if report else key}"
        parts = [
            labels.get(run.filters[key], run.filters[key])
            for key, labels in FILTER_LABELS.items()
            if run.filters.get(key)
        ]
        if run.filters.get("q"):
            parts.append(f"search '{run.filters['q']}'")
        return f"{text} — {', '.join(parts)}" if parts else text
    if run.status == ImportRun.Status.FAILED:
        return run.error
    if run.screen == ImportRun.Screen.TRIPS:
        return _trips_result(run)
    if run.screen == ImportRun.Screen.LA_TRIPS:
        return _la_result(run)
    counts = run.counts if run.status == ImportRun.Status.APPLIED else run.preview_counts
    parts = [f"{counts.get(k, 0):,} {k}" for k in ("new", "updated") if counts.get(k)]
    if counts.get("errors"):
        parts.append(_plural(counts["errors"], "error"))
    return " · ".join(parts) or "No changes"


def _trips_result(run: ImportRun) -> str:
    """ "3 trips added to APC-100123 · 1 error", or what the preview found."""
    order = f" to {run.lead.quote_no}" if run.lead_id else ""
    if run.status in (ImportRun.Status.APPLIED, ImportRun.Status.APPLYING):
        text = f"{_plural(run.counts.get('added', 0), 'trip')} added{order}"
        errors = run.counts.get("errors", 0)
    else:
        text = f"{_plural(run.preview_counts.get('ready', 0), 'trip')} ready{order}"
        errors = run.preview_counts.get("errors", 0)
    return f"{text} · {_plural(errors, 'error')}" if errors else text


def _la_result(run: ImportRun) -> str:
    """ "2,712 trips in 1,250 orders imported · 3 errors", or what the preview found."""
    if run.status == ImportRun.Status.UNDONE:
        return "Undone"
    if run.status == ImportRun.Status.UNDOING:
        return "Undo started, not finished"
    applied = run.status in (ImportRun.Status.APPLIED, ImportRun.Status.APPLYING)
    counts = run.counts if run.status == ImportRun.Status.APPLIED else run.preview_counts
    if run.status == ImportRun.Status.APPLYING:
        added = sum(1 for r in run.rows if r["outcome"] == "added")
        return f"{_plural(added, 'trip')} imported so far"
    verb = "imported" if applied else "ready"
    trips_text = _plural(counts.get("trips", 0), "trip")
    text = f"{trips_text} in {_plural(counts.get('orders', 0), 'order')} {verb}"
    errors = counts.get("error", 0)
    return f"{text} · {_plural(errors, 'error')}" if errors else text


def _chip(run: ImportRun) -> str:
    """A status chip only when the run did not apply (spec §9.2)."""
    if run.status == ImportRun.Status.FAILED:
        return "Failed"
    if run.status == ImportRun.Status.PREVIEWED:
        return "Expired" if run.is_expired else "Preview — not applied"
    if run.status == ImportRun.Status.APPLYING:
        return "Partly added"
    return ""


def _cell(row: dict, column: str) -> str:
    """A new row's value for `column`, from its changes (a new row lists every set cell)."""
    return next((new for name, _old, new in row.get("changes", []) if name == column), "")


@login_required
@owner_admin_required
@require_GET
def history(request: HttpRequest) -> HttpResponse:
    # The import screens, plus the two that only export: Reports (spec 2026-12-02) and the
    # pipeline's list.
    screens = [(slug, screen.noun.title()) for slug, screen in SCREENS.items()]
    screens.append((ImportRun.Screen.REPORTS.value, ImportRun.Screen.REPORTS.label))
    screens.append((ImportRun.Screen.PIPELINE.value, ImportRun.Screen.PIPELINE.label))
    screens.append((ImportRun.Screen.TRIPS.value, ImportRun.Screen.TRIPS.label))
    screens.append((ImportRun.Screen.LA_TRIPS.value, ImportRun.Screen.LA_TRIPS.label))
    screen_filter = request.GET.get("screen", "")
    # The Result reads counts, never rows or the lookups a trip import stores.
    runs = ImportRun.objects.select_related("user", "lead").defer("rows", "lookups")
    if screen_filter in dict(screens):
        runs = runs.filter(screen=screen_filter)
    else:
        screen_filter = ""
    page_obj = Paginator(runs, PAGE_SIZE).get_page(request.GET.get("page"))
    for run in page_obj.object_list:
        run.result, run.chip = _result(run), _chip(run)
    return render(
        request,
        "imports/history.html",
        {
            "page_obj": page_obj,
            "runs": page_obj.object_list,
            "screen_filter": screen_filter,
            "screens": screens,
            "nav": screen_filter or "contacts",
            "page_title": "Import history",
        },
    )


@login_required
@owner_admin_required
@require_GET
def template(request: HttpRequest, screen: str) -> HttpResponse:
    found = get_screen(screen)
    return _xlsx(services.template_bytes(found), f"{found.slug}-template.xlsx")


@login_required
@owner_admin_required
@require_GET
def export(request: HttpRequest, screen: str) -> HttpResponse:
    found = get_screen(screen)
    run, content = services.export_rows(found, request.GET, request.user)
    return _xlsx(content, run.filename)


@login_required
@owner_admin_required
@require_POST
def upload(request: HttpRequest, screen: str) -> JsonResponse:
    """Spec §4.5 step 2. Every upload is a run: a file refused before it is read (not .xlsx,
    too big) is kept as FAILED without storing it; with no file at all there is nothing to log."""
    found = get_screen(screen)
    return _receive(request, found.slug, services.preview)


def _receive(request: HttpRequest, screen: str, preview, lead: Lead | None = None) -> JsonResponse:
    """Store the uploaded file as a run and `preview(run)` it; JSON for the upload modal."""
    file = request.FILES.get("file")
    if file is None:
        return JsonResponse({"ok": False, "error": NEED_XLSX}, status=400)
    fields = {
        "kind": ImportRun.Kind.IMPORT,
        "screen": screen,
        "user": request.user,
        "filename": file.name[:255],
        "lead": lead,
    }
    refused = ""
    if not file.name.lower().endswith(".xlsx"):
        refused = NOT_XLSX
    elif file.size > services.MAX_BYTES:
        refused = services.TOO_BIG
    if refused:
        ImportRun.objects.create(**fields, status=ImportRun.Status.FAILED, error=refused)
        return JsonResponse({"ok": False, "error": refused}, status=400)
    run = ImportRun.objects.create(**fields, status=ImportRun.Status.PREVIEWED, file=file)
    preview(run)
    if run.status == ImportRun.Status.FAILED:
        return JsonResponse({"ok": False, "error": run.error}, status=400)
    return JsonResponse({"ok": True, "url": reverse("import_run", args=[run.pk])})


def _import_run_or_404(pk: int) -> ImportRun:
    return get_object_or_404(ImportRun, pk=pk, kind=ImportRun.Kind.IMPORT)


def _only_owner_admins_unless_trips(request: HttpRequest, run: ImportRun) -> None:
    """A trip import is open to the staff who can add trips; every other run is admin-only."""
    if run.screen != ImportRun.Screen.TRIPS and not request.user.is_owner_admin:
        raise PermissionDenied


@login_required
@require_GET
def run_detail(request: HttpRequest, pk: int) -> HttpResponse:
    run = _import_run_or_404(pk)
    _only_owner_admins_unless_trips(request, run)
    if run.screen == ImportRun.Screen.TRIPS:
        return _trip_run(request, run)
    if run.screen == ImportRun.Screen.LA_TRIPS:
        return _la_run(request, run)
    # A run that failed (even during apply, after a preview) shows its error alone.
    rows = [] if run.status == ImportRun.Status.FAILED else run.rows
    new = [
        r | {"email": _cell(r, "Email"), "phone": _cell(r, "Phone")}
        for r in rows
        if r["outcome"] == "new"
    ]
    updated = [r for r in rows if r["outcome"] == "updated"]
    return render(
        request,
        "imports/run_detail.html",
        {
            "run": run,
            "counts": run.counts if run.status == ImportRun.Status.APPLIED else run.preview_counts,
            "screen": get_screen(run.screen),
            "errors": [r for r in rows if r["outcome"] == "error"],
            "warnings": [r for r in rows if r.get("warnings")],
            "new": new,
            "updated": updated,
            "unchanged": [r for r in rows if r["outcome"] == "unchanged"],
            "applicable": len(new) + len(updated),
            "differs_count": sum(1 for r in rows if r.get("differs")),
            "expired": run.is_expired,
            "nav": run.screen,
            "page_title": "Import",
        },
    )


@login_required
@owner_admin_required
@require_POST
def confirm(request: HttpRequest, pk: int) -> HttpResponse:
    if _import_run_or_404(pk).screen in (ImportRun.Screen.TRIPS, ImportRun.Screen.LA_TRIPS):
        raise Http404("Trip imports apply from their own page")
    try:
        run = services.apply(pk, user=request.user)
    except services.ApplyRefused as refused:
        messages.error(request, str(refused))
    else:
        if run.status == ImportRun.Status.APPLIED:
            messages.success(
                request, f"Applied: {run.counts['new']} new · {run.counts['updated']} updated."
            )
        else:
            messages.error(request, run.error)
    return redirect("import_run", pk=pk)


@login_required
@require_GET
def errors(request: HttpRequest, pk: int) -> HttpResponse:
    run = _import_run_or_404(pk)
    _only_owner_admins_unless_trips(request, run)
    if run.screen == ImportRun.Screen.LA_TRIPS:
        raise Http404("The LimoAnywhere import lists its errors on its page")
    if not any(row["outcome"] == "error" for row in run.rows):
        raise Http404("No error rows")
    stem = run.filename.rsplit(".", 1)[0] if "." in run.filename else run.filename
    build = trips.error_rows if run.screen == ImportRun.Screen.TRIPS else services.error_rows
    return _xlsx(build(run), f"{stem}-errors.xlsx")


# ---- trips into an order (APC-144) --------------------------------------------------------


@login_required
@require_GET
def trips_template(request: HttpRequest) -> HttpResponse:
    return _xlsx(trips.template_bytes(), "trips-template.xlsx")


@login_required
@require_POST
def trips_upload(request: HttpRequest, lead_pk: int) -> JsonResponse:
    lead = get_object_or_404(Lead, pk=lead_pk)
    if closed := trips.order_closed(lead):
        return JsonResponse({"ok": False, "error": closed}, status=400)
    return _receive(request, ImportRun.Screen.TRIPS, trips.start_preview, lead=lead)


def _trip_run_or_404(pk: int) -> ImportRun:
    return get_object_or_404(
        ImportRun, pk=pk, kind=ImportRun.Kind.IMPORT, screen=ImportRun.Screen.TRIPS
    )


@login_required
@require_POST
def trips_resolve(request: HttpRequest, pk: int) -> JsonResponse:
    """One batch of address lookups; the run page calls it until nothing is pending."""
    run = _trip_run_or_404(pk)
    return JsonResponse(trips.resolve_batch(run.pk))


@login_required
@require_POST
def trips_apply(request: HttpRequest, pk: int) -> JsonResponse:
    """One batch of trips added; the run page calls it until done."""
    run = _trip_run_or_404(pk)
    try:
        return JsonResponse(trips.apply_batch(run.pk, user=request.user))
    except services.ApplyRefused as refused:
        return JsonResponse({"error": str(refused)}, status=400)


def _money(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def _trip_line(row: dict) -> dict:
    """What the run page shows for a ready or added row: when (trip-local, with its zone),
    the route and the vehicle."""
    trip = row["trip"]
    day, at = date.fromisoformat(trip["date"]), time.fromisoformat(trip["time"])
    zone = datetime.combine(day, at, ZoneInfo(row["zone"])).tzname()
    stops = row["payload"]["stops"]
    return row | {
        "day": day,
        "clock": f"{staff_clock(at)} {zone}",
        "route": [stop["name"] or stop["address"] for stop in stops],
        "vehicle": trip["vehicle_name"],
        "type": trip["trip_type"].title(),
    }


def _trip_run(request: HttpRequest, run: ImportRun) -> HttpResponse:
    rows = [] if run.status == ImportRun.Status.FAILED else run.rows
    lead = run.lead
    ready = [_trip_line(r) for r in rows if r["outcome"] == "ready"]
    added = [_trip_line(r) for r in rows if r["outcome"] == "added"]
    adds = sum((Decimal(r["total"]) for r in ready), Decimal("0.00"))
    before = lead.quote_total if lead is not None else Decimal("0.00")
    back = None
    if lead is not None:
        name = "order_detail" if lead.status == Lead.Status.BOOKED else "lead_detail"
        back = reverse(name, args=[lead.pk])
    count = _plural(len(ready), "trip")
    return render(
        request,
        "imports/trip_run.html",
        {
            "run": run,
            "lead": lead,
            "back": back,
            "errors": [
                r | {"when": f"{r['values'].get('Date', '')} {r['values'].get('Pickup time', '')}"}
                for r in rows
                if r["outcome"] == "error"
            ],
            "ready": ready,
            "added": added,
            "sections": [("Ready", ready), ("Added", added)],
            "pending": sum(1 for r in rows if r["outcome"] == "pending"),
            "expired": run.is_expired,
            "closed": trips.ORDER_CLOSED if lead is None else trips.order_closed(lead),
            "confirm_title": f"Add {count}?",
            "confirm_message": (
                f"Adds {count}, order total goes from {_money(before)} to {_money(before + adds)}."
            ),
            "nav": "leads",
            "page_title": "Import trips",
        },
    )


# ---- LimoAnywhere trip backfill (APC-146) --------------------------------------------------

LA_NEED_CSV = "{name} isn't a .csv file. Export the report from LimoAnywhere as CSV."
LA_TOO_BIG = "{name} is over 5 MB. Export at most 10,000 trips at a time."
LA_RUNS = 20


@login_required
@owner_admin_required
def la_upload(request: HttpRequest) -> HttpResponse:
    """Settings > LimoAnywhere import: upload both exports (owner-admin only), or open an
    earlier run. Every upload with both files is a run, previewed straight away."""
    if request.method == "POST":
        trip_report = request.FILES.get("trip_report")
        address_report = request.FILES.get("address_report")
        if trip_report is None or address_report is None:
            messages.error(request, la_import.NEED_BOTH)
            return redirect("la_import")
        run = ImportRun.objects.create(
            kind=ImportRun.Kind.IMPORT,
            screen=ImportRun.Screen.LA_TRIPS,
            user=request.user,
            filename=f"{trip_report.name} + {address_report.name}"[:255],
            status=ImportRun.Status.PREVIEWED,
        )
        refused = ""
        for file in (trip_report, address_report):
            if not file.name.lower().endswith(".csv"):
                refused = LA_NEED_CSV.format(name=file.name)
            elif file.size > la_parse.MAX_BYTES:
                refused = LA_TOO_BIG.format(name=file.name)
        if refused:
            la_import._fail(run, refused)
        else:
            la_import.start_preview(run, trip_report.read(), address_report.read())
        return redirect("import_run", pk=run.pk)
    runs = (
        ImportRun.objects.filter(kind=ImportRun.Kind.IMPORT, screen=ImportRun.Screen.LA_TRIPS)
        .select_related("user")
        .defer("rows", "lookups")[:LA_RUNS]
    )
    for run in runs:
        run.result, run.chip = _result(run), _chip(run)
    return render(
        request,
        "imports/la_upload.html",
        {"runs": runs, "nav": "settings", "page_title": "LimoAnywhere import"},
    )


def _la_entries(mapping: dict, kind: str, *, all_rows: bool = True) -> list[dict]:
    rows = sorted(mapping[kind].values(), key=lambda e: e["id"])
    if not all_rows:
        rows = [e for e in rows if e["state"] != "matched"]
    return [e | {"field": f"{kind}-{e['id']}"} for e in rows]


def _la_run(request: HttpRequest, run: ImportRun) -> HttpResponse:
    failed = run.status == ImportRun.Status.FAILED
    mapping = run.filters.get("mapping") if not failed else None
    counts = run.counts if run.status == ImportRun.Status.APPLIED else run.preview_counts
    previewed = run.status == ImportRun.Status.PREVIEWED
    unresolved = la_match.unresolved(mapping) if mapping else []
    sections = []
    if mapping and previewed:
        customers = _la_entries(mapping, "customers", all_rows=False)
        sections = [
            ("customers", "Customers", customers),
            ("vendors", "Affiliates", _la_entries(mapping, "vendors")),
            ("vehicles", "Vehicle types", _la_entries(mapping, "vehicles")),
            ("services", "Service types", _la_entries(mapping, "services")),
        ]
    matched_customers = (
        sum(1 for e in mapping["customers"].values() if e["state"] == "matched") if mapping else 0
    )
    orders = run.lookups.get("orders", []) if not failed else []
    made = sum(1 for o in orders if o.get("lead") and not o.get("attached"))
    to_go = [r for r in run.rows if r["outcome"] == "new"] if not failed else []
    # A greeter the preview found no order for is listed with the errors, not imported.
    greeter_errors = (counts or {}).get("greeter_errors", []) if previewed else []
    unmatched = {e["conf"] for e in greeter_errors}
    to_go = [r for r in to_go if r["conf"] not in unmatched]
    greeters_to_go = sum(1 for r in to_go if la_match.is_greeter(mapping, r))
    trips_to_go = len(to_go) - greeters_to_go
    # Groups with a trip become orders; a group of greeters only attaches to existing ones.
    rows_by_conf = {r["conf"]: r for r in to_go}
    orders_to_go = sum(
        1
        for o in orders
        if not o.get("lead")
        and any(
            c in rows_by_conf and not la_match.is_greeter(mapping, rows_by_conf[c])
            for c in o["confs"]
        )
    )
    apply_text = " and ".join(
        _plural(n, noun) for n, noun in ((trips_to_go, "trip"), (greeters_to_go, "greeter")) if n
    ) or _plural(0, "trip")
    attaching = (counts or {}).get("greeters_attached", 0)
    # Stored as ISO text in the run's counts; dates here so the page reads "Nov 20, 2026".
    largest = [
        o | {"first": date.fromisoformat(o["first"]), "last": date.fromisoformat(o["last"])}
        for o in (counts or {}).get("largest", [])
    ]
    trip_lists = {
        key: [t | {"date": date.fromisoformat(t["date"])} for t in (counts or {}).get(key, [])]
        for key in ("payment_needed", "unpaid_past", "pay_no_vendor")
    }
    return render(
        request,
        "imports/la_run.html",
        {
            "run": run,
            "counts": counts,
            "largest": largest,
            **trip_lists,
            "errors": (
                [r for r in run.rows if r["outcome"] == "error"] + greeter_errors
                if not failed
                else []
            ),
            "sections": sections,
            "matched_customers": matched_customers,
            "unresolved": unresolved,
            "expired": run.is_expired,
            "can_apply": run.status == ImportRun.Status.APPLYING
            or (previewed and not unresolved and not run.is_expired and to_go),
            "can_undo": run.status
            in (ImportRun.Status.APPLIED, ImportRun.Status.APPLYING, ImportRun.Status.UNDOING),
            "orders_made": made,
            "apply_text": f"Import {apply_text}",
            "confirm_title": f"Import {apply_text}?",
            "confirm_message": (
                f"Creates {_plural(orders_to_go, 'order')}. "
                "Past orders come in as history; future ones become live booked orders."
                + (
                    f" Attaches {_plural(attaching, 'greeter')} to existing orders."
                    if attaching and previewed
                    else ""
                )
            ),
            "nav": "settings",
            "page_title": "LimoAnywhere import",
        },
    )


def _la_run_or_404(pk: int) -> ImportRun:
    return get_object_or_404(
        ImportRun, pk=pk, kind=ImportRun.Kind.IMPORT, screen=ImportRun.Screen.LA_TRIPS
    )


@login_required
@owner_admin_required
@require_POST
def la_mapping(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the preview's decisions; they stay until the run is imported."""
    run = _la_run_or_404(pk)
    if run.status != ImportRun.Status.PREVIEWED or run.is_expired:
        messages.error(request, services.EXPIRED if run.is_expired else services.ALREADY_APPLIED)
        return redirect("import_run", pk=pk)
    run.filters = {"mapping": la_match.apply_choices(run.filters["mapping"], request.POST)}
    # Which rows are greeters follows the vehicle choices, so the counts are read again.
    run.preview_counts = la_import.summary(run)
    run.save(update_fields=["filters", "preview_counts", "updated_at"])
    messages.success(request, "Choices saved.")
    return redirect("import_run", pk=pk)


@login_required
@owner_admin_required
@require_POST
def la_apply(request: HttpRequest, pk: int) -> JsonResponse:
    """One batch of orders; the run page calls it until done."""
    run = _la_run_or_404(pk)
    try:
        return JsonResponse(la_import.apply_batch(run.pk, user=request.user))
    except services.ApplyRefused as refused:
        return JsonResponse({"error": str(refused)}, status=400)


@login_required
@owner_admin_required
@require_POST
def la_undo(request: HttpRequest, pk: int) -> JsonResponse:
    """One step of an undo; the run page calls it until done."""
    run = _la_run_or_404(pk)
    try:
        return JsonResponse(la_import.undo_batch(run.pk, user=request.user))
    except services.ApplyRefused as refused:
        return JsonResponse({"error": str(refused)}, status=400)


LA_PAID_BAD = "Enter an amount from $0 up to the order's total."


@login_required
@owner_admin_required
@require_POST
def la_paid_outside(request: HttpRequest, lead_pk: int) -> HttpResponse:
    """Correct what an imported order paid in LimoAnywhere. Lead is audited, so the change
    is logged as this person's, with the old and new amounts."""
    from decimal import InvalidOperation

    lead = get_object_or_404(Lead.objects.real(), pk=lead_pk, imported_run__isnull=False)
    try:
        amount = Decimal((request.POST.get("amount") or "").replace(",", "").strip())
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount < 0 or amount > lead.quote_total:
        messages.error(request, LA_PAID_BAD)
    else:
        la_import.set_paid_outside(lead, amount.quantize(Decimal("0.01")))
        messages.success(request, "Saved.")
    return redirect("lead_detail", pk=lead.pk)
