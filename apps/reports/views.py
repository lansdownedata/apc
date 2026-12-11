"""The Reports area (spec 2026-12-02 §7, §11). Every page here is generic over the registry:
nothing in a view or template is written for one report."""

import json
from dataclasses import replace
from datetime import date
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.permissions import owner_admin_required

from . import dashboard, exports, ranges, registry, sales
from .format import as_of, split
from .models import DashboardCard
from .query import ALL, ReportQuery
from .registry import Report, Row

PAGE_SIZE = 50


@login_required
@owner_admin_required
def reports_dashboard(request: HttpRequest) -> HttpResponse:
    """The Reports home (spec §6): the shared grid of cards, each for its own saved dates."""
    now = timezone.now()
    cards = dashboard.cards_for(request.user, now)
    return render(
        request,
        "reports/dashboard.html",
        {
            "nav": "reports",
            "page_title": "Reports",
            "cards": cards,
            "as_of": as_of(now),
            "dashboard_config": {
                "layout": [{"key": c["report"].key, "size": c["size"]} for c in cards],
                "catalog": dashboard.catalog(request.user),
                "layout_url": reverse("reports_layout"),
            },
        },
    )


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


@login_required
@owner_admin_required
@require_POST
def reports_layout(request: HttpRequest) -> JsonResponse:
    """Done in edit mode: the whole layout, `[{"key", "size"}, ...]` in order, as JSON."""
    try:
        items = json.loads(request.body or b"")
    except ValueError:
        return _error("That layout didn't come through. Try again.")
    try:
        dashboard.save_layout(request.user, items)
    except dashboard.LayoutError as e:
        return _error(str(e))
    except IntegrityError:
        # Another admin added the same card at the same moment; nothing was saved.
        return _error("Someone else changed the dashboard just now. Reload and try again.", 409)
    return JsonResponse({"ok": True})


@login_required
@owner_admin_required
@require_POST
def reports_card_range(request: HttpRequest, key: str) -> JsonResponse:
    """A card's dates, saved for every admin: `preset`, or `start` and `end` (ISO dates)."""
    report = registry.get(key)
    entry = DashboardCard.objects.filter(report_key=key).first()
    if report is None or entry is None:
        raise Http404
    if not report.allowed(request.user):
        raise PermissionDenied
    preset = request.POST.get("preset", "")
    if preset:
        if preset not in report.presets or preset not in ranges.PRESETS:
            return _error("Pick one of the date ranges.")
        entry.range_preset, entry.range_start, entry.range_end = preset, None, None
    else:
        try:
            start = date.fromisoformat(request.POST.get("start", ""))
            end = date.fromisoformat(request.POST.get("end", ""))
        except ValueError:
            return _error("Pick a start and an end date.")
        if start > end:
            return _error("The start date has to come before the end date.")
        entry.range_preset, entry.range_start, entry.range_end = "", start, end
    entry.save(update_fields=["range_preset", "range_start", "range_end"])
    return JsonResponse({"ok": True})


@login_required
@owner_admin_required
@require_POST
def reports_toggle(request: HttpRequest, key: str) -> JsonResponse:
    """The report page's "Add to dashboard": adds the card at the end, large, on the
    report's default dates; or takes it off."""
    report = registry.get(key)
    if report is None:
        raise Http404
    if not report.allowed(request.user):
        raise PermissionDenied
    entry = DashboardCard.objects.filter(report_key=key).first()
    if entry is not None:
        entry.delete()
        return JsonResponse({"ok": True, "on_dashboard": False})
    position = dashboard.next_position()
    try:
        with transaction.atomic():
            DashboardCard.objects.create(
                report_key=key, position=position, size=DashboardCard.Size.L
            )
    except IntegrityError:
        pass  # Another admin added it at the same moment: it is on the dashboard.
    on = DashboardCard.objects.filter(report_key=key).exists()
    return JsonResponse({"ok": True, "on_dashboard": on})


def _switch_groups(user, current: Report) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for report in registry.visible_to(user):
        groups.setdefault(report.group, []).append(
            {
                "title": report.title,
                "url": reverse("report_detail", args=[report.key]),
                "current": report.key == current.key,
            }
        )
    return [{"group": name, "reports": items} for name, items in groups.items()]


def _detail(report: Report, row: Row) -> dict:
    return {
        "id": row.id,
        "url": row.url,
        "tone": row.tone,
        "status": row.status,
        "cells": [{"label": c.label, "value": row.cells.get(c.key, "")} for c in report.columns],
    }


@login_required
@owner_admin_required
def report_detail(request: HttpRequest, key: str) -> HttpResponse:
    report = registry.get(key)
    if report is None:
        raise Http404
    if not report.allowed(request.user):
        raise PermissionDenied
    now = timezone.now()
    today = timezone.localdate(now)
    query = ReportQuery.from_params(report, request.GET, today)
    with sales.one_pass():
        rows = report.rows(query.range, now)
        card = report.card(rows, query.range, now)
    page_obj = Paginator(query.apply(rows), PAGE_SIZE).get_page(query.page)
    query = replace(query, page=page_obj.number)

    path = reverse("report_detail", args=[report.key])

    def link(**changes) -> str:
        params = replace(query, **changes).params()
        return f"{path}?{urlencode(params)}" if params else path

    visible = [c for c in report.columns if c.visible]
    headers = []
    for column in visible:
        on = query.sort == column.key
        headers.append(
            {
                "key": column.key,
                "label": column.label,
                "numeric": column.numeric,
                "aria_sort": ("descending" if query.desc else "ascending") if on else "none",
                "href": link(
                    sort=column.key, desc=on and not query.desc, problems_first=False, page=1
                ),
            }
        )
    chips = []
    if report.filters:
        for value, label in ((ALL, "All"), *report.filters):
            chips.append(
                {"label": label, "on": query.show == value, "href": link(show=value, page=1)}
            )
    table = [
        {"row": row, "cells": [(*split(row.cells.get(c.key, "")), c.numeric) for c in visible]}
        for row in page_obj.object_list
    ]
    year_nav = None
    if report.dates == "year":
        year = query.range.end.year
        year_nav = {
            "label": str(year),
            "previous_year": year - 1,
            "next_year": year + 1,
            "previous": link(range=ranges.year_range(year - 1), page=1),
            "next": link(range=ranges.year_range(year + 1), page=1),
        }
    # Charts that answer the page's question draw on it too (number, then chart, then rows).
    on_page = (card.visual or {}).get("kind") in dashboard.PAGE_VISUALS
    visual = dashboard.visual_for(card.visual) if on_page else None
    export_params = replace(query, page=1).params()
    export_path = reverse("report_export", args=[report.key])
    export_links = {
        fmt: f"{export_path}?{urlencode({'format': fmt, **export_params})}"
        for fmt in exports.FORMATS
    }
    return render(
        request,
        "reports/report.html",
        {
            "nav": "reports",
            "page_title": report.title,
            "report": report,
            "query": query,
            "card": card,
            "page_obj": page_obj,
            "table": table,
            "headers": headers,
            "chips": chips,
            "problems_link": link(
                problems_first=not query.problems_first, sort="", desc=False, page=1
            ),
            "copy_link": link(),
            "export_links": export_links,
            "previous_link": (
                link(page=page_obj.previous_page_number()) if page_obj.has_previous() else ""
            ),
            "next_link": link(page=page_obj.next_page_number()) if page_obj.has_next() else "",
            "detail_rows": [_detail(report, row) for row in page_obj.object_list],
            "switch_groups": _switch_groups(request.user, report),
            "as_of": as_of(now),
            "range_picker": ranges.picker_config(
                query.range, today, "page", presets=report.presets
            ),
            "year_nav": year_nav,
            "visual": visual,
            "on_dashboard": DashboardCard.objects.filter(report_key=report.key).exists(),
        },
    )


@login_required
@owner_admin_required
@require_GET
def report_export(request: HttpRequest, key: str) -> HttpResponse:
    """Every row of the view (Show and sort applied, never one page) as .xlsx or .csv."""
    report = registry.get(key)
    if report is None:
        raise Http404
    if not report.allowed(request.user):
        raise PermissionDenied
    fmt = request.GET.get("format", "")
    if fmt not in exports.FORMATS:
        return HttpResponseBadRequest("format must be xlsx or csv")
    now = timezone.now()
    query = ReportQuery.from_params(report, request.GET, timezone.localdate(now))
    rows = query.apply(report.rows(query.range, now))
    content, filename, content_type = exports.build(report, query, rows, fmt, request.user)
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response
