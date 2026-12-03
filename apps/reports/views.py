"""The Reports area (spec 2026-12-02 §7, §11). Every page here is generic over the registry:
nothing in a view or template is written for one report."""

from dataclasses import replace
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import dateformat, timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET

from apps.accounts.permissions import owner_admin_required

from . import exports, ranges, registry
from .query import ALL, ReportQuery
from .registry import Report, Row

PAGE_SIZE = 50
SEPARATOR = " · "


@login_required
@owner_admin_required
def reports_dashboard(request: HttpRequest) -> HttpResponse:
    """The Reports home. Until the dashboard of cards exists it opens the first report."""
    reports = registry.visible_to(request.user)
    if not reports:
        raise Http404
    return redirect("report_detail", reports[0].key)


def _split(text: str) -> tuple[str, str]:
    """A cell's first part is its main line; the rest shows muted beneath it."""
    primary, _, rest = (text or "").partition(SEPARATOR)
    return primary, rest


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
        {"row": row, "cells": [_split(row.cells.get(c.key, "")) for c in visible]}
        for row in page_obj.object_list
    ]
    local = timezone.localtime(now)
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
            "as_of": f"{dateformat.format(local, 'g:i A')} {local.tzname()}",
            "range_picker": ranges.picker_config(query.range, today, "page"),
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
