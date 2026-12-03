# ruff: noqa: F401, F811
"""Report export (spec 2026-12-02 §7.2): every row after Show and sort, every column."""

import csv
import io
import re
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.conf import settings
from django.urls import reverse
from openpyxl import load_workbook

from apps.imports.models import ImportRun
from apps.reports.tests.test_report_page import (
    FAKE,
    TODAY,
    _row,
    admin,
    agent,
    fake,
)

pytestmark = pytest.mark.django_db


def _export(**params) -> str:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return reverse("report_export", args=[FAKE]) + (f"?{query}" if query else "")


def _rows(count: int = 3):
    return [
        _row(1, TODAY, problem=True, owed=30),
        _row(2, TODAY, owed=10),
        _row(3, TODAY, problem=True, owed=20),
    ][:count]


def _csv(response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))


def test_csv_carries_every_column_including_detail_only(client, admin, fake):
    fake(_rows())
    resp = client.get(_export(format="csv"))
    assert resp.status_code == 200
    assert resp["Content-Type"].startswith("text/csv")
    assert resp.content.startswith(b"\xef\xbb\xbf")
    table = _csv(resp)
    assert table[0] == ["Order", "Owed", "Status", "Email"]
    assert len(table) == 4
    assert table[1][3].endswith("@example.com")


def test_xlsx_carries_every_column_and_sheet_title(client, admin, fake):
    fake(_rows())
    resp = client.get(_export(format="xlsx"))
    assert resp.status_code == 200
    assert ".xlsx" in resp["Content-Disposition"]
    sheet = load_workbook(io.BytesIO(resp.content))["Test report"]
    assert [c.value for c in sheet[1]] == ["Order", "Owed", "Status", "Email"]
    assert sheet.max_row == 4
    assert sheet.cell(row=2, column=1).value.startswith("Q-")


def test_export_honours_show_and_sort(client, admin, fake):
    fake(_rows())
    table = _csv(client.get(_export(format="csv", show="problem", sort="owed", desc="1")))
    assert [r[1] for r in table[1:]] == ["$30", "$20"]
    table = _csv(client.get(_export(format="csv", show="problem", sort="owed")))
    assert [r[1] for r in table[1:]] == ["$20", "$30"]


def test_export_ignores_page_and_is_not_one_page(client, admin, fake):
    fake([_row(n, TODAY, owed=n) for n in range(1, 61)])
    table = _csv(client.get(_export(format="csv", page="2")))
    assert len(table) == 61


@pytest.mark.parametrize("fmt", ["", "pdf"])
def test_bad_format_is_400(client, admin, fake, fmt):
    fake(_rows())
    assert client.get(_export(format=fmt) if fmt else _export()).status_code == 400


def test_agent_gets_403(client, agent, fake):
    fake(_rows())
    assert client.get(_export(format="csv")).status_code == 403


def test_unknown_report_is_404(client, admin):
    url = reverse("report_export", args=["no-such-report"]) + "?format=csv"
    assert client.get(url).status_code == 404


def test_report_the_user_may_not_see_is_403(client, admin, fake):
    fake(_rows(), allowed=lambda u: False)
    assert client.get(_export(format="csv")).status_code == 403


def test_post_is_not_allowed(client, admin, fake):
    fake(_rows())
    assert client.post(_export(format="csv")).status_code == 405


def test_export_is_logged_with_row_count_and_filters(client, admin, fake):
    fake(_rows())
    client.get(_export(format="csv", show="problem", page="3"))
    run = ImportRun.objects.get()
    assert run.kind == ImportRun.Kind.EXPORT
    assert run.status == ImportRun.Status.APPLIED
    assert run.screen == "reports"
    assert run.user == admin
    assert run.filename.startswith(f"{FAKE}-") and run.filename.endswith(".csv")
    assert run.counts == {"rows": 2}
    assert run.filters["report"] == FAKE
    assert run.filters["show"] == "problem"
    assert "page" not in run.filters
    assert run.applied_at is not None


def test_import_history_renders_with_a_reports_run(client, admin, fake):
    fake(_rows())
    client.get(_export(format="xlsx"))
    resp = client.get(reverse("import_history"))
    assert resp.status_code == 200
    assert "Exported 3 rows of Test report" in resp.content.decode()
    assert client.get(reverse("import_history"), {"screen": "reports"}).status_code == 200


def test_export_links_carry_the_pages_query_not_page(client, admin, fake):
    fake(_rows())
    html = client.get(
        reverse("report_detail", args=[FAKE]),
        {"preset": "n7", "show": "problem", "sort": "owed", "desc": "1", "page": "1"},
    ).content.decode()
    for fmt in ("xlsx", "csv"):
        hrefs = [
            h.replace("&amp;", "&")
            for h in _hrefs(html)
            if urlsplit(h.replace("&amp;", "&")).path == reverse("report_export", args=[FAKE])
            and f"format={fmt}" in h
        ]
        assert len(hrefs) == 1
        params = dict(parse_qsl(urlsplit(hrefs[0]).query))
        assert params["format"] == fmt
        assert params["preset"] == "n7"
        assert params["show"] == "problem"
        assert params["sort"] == "owed"
        assert params["desc"] == "1"
        assert "page" not in params


def _hrefs(html: str) -> list[str]:
    return re.findall(r'href="([^"]+)"', html)


def test_csv_neutralises_formula_cells(client, admin, fake):
    rows = [_row(1, TODAY, owed=5)]
    rows[0].cells["order"] = '=HYPERLINK("http://evil","x")'
    rows[0].cells["email"] = "@SUM(1)"
    fake(rows)
    table = _csv(client.get(_export(format="csv")))
    assert table[1][0] == '\'=HYPERLINK("http://evil","x")'
    assert table[1][3] == "'@SUM(1)"
    assert table[1][1] == "$5"


def test_reports_xlsx_has_one_sheet(client, admin, fake):
    fake(_rows())
    wb = load_workbook(io.BytesIO(client.get(_export(format="xlsx")).content))
    assert wb.sheetnames == ["Test report"]


def test_history_names_the_report(client, admin, fake):
    fake(_rows())
    client.get(_export(format="csv"))
    assert (
        "Exported 3 rows of Test report" in client.get(reverse("import_history")).content.decode()
    )
    ImportRun.objects.update(filters={"report": "gone-report"})
    assert (
        "Exported 3 rows of gone-report" in client.get(reverse("import_history")).content.decode()
    )


# --- export states on the page (spec 2026-12-02 §7.2) ---

APP_JS = (settings.BASE_DIR / "static" / "js" / "app.js").read_text()


def _component(name: str) -> str:
    start = APP_JS.index(f"function {name}()")
    return APP_JS[start : APP_JS.index(f"window.{name} = {name};", start)]


def test_export_links_fetch_with_a_loading_state_and_keep_their_hrefs(client, admin, fake):
    fake(_rows())
    html = client.get(reverse("report_detail", args=[FAKE])).content.decode()
    links = re.findall(r'<a href="([^"]+)"[^>]*@click\.prevent="exportFile\(\$el\.href\)', html)
    assert len(links) == 2
    assert all("format=" in h for h in links)
    assert ':disabled="exporting"' in html
    assert ':aria-busy="exporting.toString()"' in html
    assert "ti-loader-2 animate-spin" in html


def test_export_fetches_the_file_and_toasts_a_failure():
    js = _component("reportDetail")
    assert "async exportFile(" in js
    assert "await fetch(" in js
    assert ".blob()" in js
    assert "Content-Disposition" in js
    assert "URL.createObjectURL(" in js and "URL.revokeObjectURL(" in js
    assert 'Alpine.store("toast").push({ type: "danger", title: "Could not export the report"' in js
    assert "this.exporting = false" in js
