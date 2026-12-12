"""Report export (spec 2026-12-02 §7.2): .xlsx or .csv of every row in the view, every column,
the cells exactly as the table and drawer show them. Each export is logged as an ImportRun."""

import csv
import io
from dataclasses import replace

import tablib
from django.utils import timezone

from apps.imports.models import ImportRun
from apps.imports.xlsx import SheetSpec, write_workbook

from .query import ReportQuery
from .registry import Report, Row

FORMATS = ("xlsx", "csv")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV = "text/csv; charset=utf-8"
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
SHEET_TITLE_LIMIT = 31  # Excel's cap on a sheet name


def _csv_safe(value: str) -> str:
    """A cell Excel would read as a formula gets a leading apostrophe, so it stays text."""
    return f"'{value}" if value.startswith(FORMULA_STARTS) else value


def render_table(
    title: str, headers: list[str], table: list[list[str]], fmt: str
) -> tuple[bytes, str]:
    """(content, content type) of one sheet of text in either of `FORMATS`."""
    if fmt == "xlsx":
        dataset = tablib.Dataset(*table, headers=headers)
        spec = SheetSpec(sheet=title[:SHEET_TITLE_LIMIT], columns=(), accepted=(), rules=())
        return write_workbook(spec, dataset), XLSX
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    writer.writerows([[_csv_safe(v) for v in row] for row in table])
    return ("\ufeff" + out.getvalue()).encode("utf-8"), CSV  # BOM: Excel


def build(
    report: Report, query: ReportQuery, rows: list[Row], fmt: str, user
) -> tuple[bytes, str, str]:
    """(content, filename, content type); `rows` are already filtered and sorted."""
    headers = [c.label for c in report.columns]
    table = [[row.cells.get(c.key, "") for c in report.columns] for row in rows]
    content, content_type = render_table(report.title, headers, table, fmt)
    now = timezone.now()
    filename = f"{report.key}-{timezone.localdate(now):%Y-%m-%d}.{fmt}"
    ImportRun.objects.create(
        kind=ImportRun.Kind.EXPORT,
        status=ImportRun.Status.APPLIED,
        screen=ImportRun.Screen.REPORTS,
        user=user,
        filename=filename,
        filters={"report": report.key, **replace(query, page=1).params()},
        counts={"rows": len(rows)},
        applied_at=now,
    )
    return content, filename, content_type
