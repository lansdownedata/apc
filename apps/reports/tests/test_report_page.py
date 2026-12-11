"""The report page (spec 2026-12-02 §7): one generic page for every registered report, its
state (dates, Show, sort, problems first, page) all in the URL."""

import re
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.leads.models import Lead
from apps.payments.tests.test_balance_report import _order
from apps.reports import registry
from apps.reports.query import ReportQuery
from apps.reports.ranges import picker_config, resolve
from apps.reports.registry import Card, Column, Report, Row

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 2)
FAKE = "test-report"


@pytest.fixture
def admin(client):
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return user


@pytest.fixture
def agent(client):
    user = UserFactory(role=User.Role.AGENT)
    client.force_login(user)
    return user


def _row(
    n: int,
    day: date,
    *,
    problem: bool = False,
    overdue: bool = False,
    owed: int | None = None,
) -> Row:
    return Row(
        id=str(n),
        cells={
            "order": f"Q-{n} · Customer {n}",
            "owed": f"${owed}" if owed is not None else "",
            "status": "Declined" if problem else "Scheduled",
            "email": f"c{n}@example.com",
        },
        sort={"order": n, "owed": owed},
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone="danger" if problem else "quiet",
        status="Declined" if problem else "Scheduled",
        pickup_date=day,
        overdue=overdue,
        url=f"/portal/orders/{n}/",
    )


def _fake(rows: list[Row], **kw) -> Report:
    report = Report(
        key=FAKE,
        title="Test report",
        group="Money",
        question="What is in the test?",
        description="Rows for the page tests.",
        default_preset="n30",
        filters=(("problem", "Needs action"), ("ok", "Scheduled")),
        columns=(
            Column("order", "Order", visible=True),
            Column("owed", "Owed", visible=True),
            Column("status", "Status", visible=True),
            Column("email", "Email"),
        ),
        rows=lambda rng, now: list(rows),
        card=lambda rows, rng, now: Card(
            big=str(len(rows)),
            big_label="test rows",
            stat_value=str(sum(r.problem for r in rows)),
            stat_text="need action",
            tone="danger",
            next="",
            visual={"kind": "split"},
            rows=rows[:3],
        ),
    )
    return replace(report, **kw)


@pytest.fixture
def fake(monkeypatch):
    """Put a report with fixed rows in the registry; returns a setter for its rows."""

    def install(rows: list[Row], **kw) -> Report:
        report = _fake(rows, **kw)
        monkeypatch.setitem(registry._REPORTS, FAKE, report)
        return report

    return install


def _url(key: str = FAKE, **params) -> str:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return reverse("report_detail", args=[key]) + (f"?{query}" if query else "")


# --- access ---


def test_agent_gets_403(client, agent):
    assert client.get(_url("unpaid-balances")).status_code == 403


def test_signed_out_is_sent_to_sign_in(client):
    resp = client.get(_url("unpaid-balances"))
    assert resp.status_code == 302
    assert "login" in resp["Location"]


def test_unknown_key_is_404(client, admin):
    assert client.get(_url("no-such-report")).status_code == 404


def test_report_the_user_may_not_see_is_403(client, admin, fake):
    fake([], allowed=lambda u: False)
    assert client.get(_url()).status_code == 403


@pytest.mark.parametrize(
    "key",
    [
        "unpaid-balances",
        "unpaid-deposits",
        "missing-po",
        "missing-driver-details",
        "sales-to-date",
        "sales-by-month",
        "sales-by-year",
        "affiliate-revenue",
    ],
)
def test_every_registered_report_renders_empty(client, admin, key):
    resp = client.get(_url(key))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert registry.get(key).title in body
    assert "Nothing here." in body
    assert "No rows match these dates and filters." in body


# --- the query ---


def test_default_preset_applied(client, admin):
    resp = client.get(_url("unpaid-balances"))
    query = resp.context["query"]
    assert query.range.preset == "n60"
    assert query.show == "all" and query.sort == "" and query.problems_first
    assert query.page == 1
    assert "Next 60 days" in resp.content.decode()


def test_query_params_round_trip(fake):
    report = fake([])
    params = {"preset": "n7", "show": "problem", "sort": "owed", "desc": "1", "page": "1"}
    query = ReportQuery.from_params(report, params, TODAY)
    assert (query.show, query.sort, query.desc, query.problems_first) == (
        "problem",
        "owed",
        True,
        False,
    )
    assert query.params() == {"preset": "n7", "show": "problem", "sort": "owed", "desc": "1"}
    assert ReportQuery.from_params(report, query.params(), TODAY) == query


def test_copy_link_round_trips(client, admin, fake):
    report = fake([])
    resp = client.get(_url(preset="n7", show="problem", sort="owed", desc="1", page="1"))
    link = resp.context["copy_link"]
    parts = urlsplit(link)
    assert parts.path == reverse("report_detail", args=[FAKE])
    params = dict(parse_qsl(parts.query))
    today = timezone.localdate()
    assert ReportQuery.from_params(report, params, today) == resp.context["query"]
    assert params == {"preset": "n7", "show": "problem", "sort": "owed", "desc": "1"}


def test_custom_range_and_problems_off_round_trip(fake):
    report = fake([])
    params = {"start": "2026-11-01", "end": "2026-11-30", "problems": "0", "page": "3"}
    query = ReportQuery.from_params(report, params, TODAY)
    assert not query.problems_first and query.sort == "" and query.page == 3
    assert query.params() == params
    assert ReportQuery.from_params(report, query.params(), TODAY) == query


def test_column_sort_turns_problems_first_off(fake):
    report = fake([])
    query = ReportQuery.from_params(report, {"sort": "owed"}, TODAY)
    assert query.sort == "owed" and not query.problems_first and not query.desc
    assert "problems" not in query.params()


def test_unknown_sort_show_and_page_fall_back(fake):
    report = fake([])
    params = {"sort": "email", "show": "nope", "page": "x", "desc": "1"}
    query = ReportQuery.from_params(report, params, TODAY)
    # `email` is a detail-only column: not sortable from the table.
    assert (query.sort, query.desc, query.show, query.page) == ("", False, "all", 1)
    assert query.problems_first
    assert ReportQuery.from_params(report, {"page": "-4"}, TODAY).page == 1


def test_show_filters_by_tag(fake):
    report = fake([])
    rows = [_row(1, TODAY, problem=True), _row(2, TODAY), _row(3, TODAY, problem=True)]
    query = ReportQuery.from_params(report, {"show": "problem"}, TODAY)
    assert [r.id for r in query.apply(rows)] == ["1", "3"]
    query = ReportQuery.from_params(report, {"show": "ok"}, TODAY)
    assert [r.id for r in query.apply(rows)] == ["2"]


def test_default_keeps_the_report_order(fake):
    report = fake([])
    rows = [_row(3, TODAY, problem=True), _row(1, TODAY - timedelta(days=1)), _row(2, TODAY)]
    query = ReportQuery.from_params(report, {}, TODAY)
    assert [r.id for r in query.apply(rows)] == ["3", "1", "2"]


def test_problems_first_off_orders_overdue_then_pickup(fake):
    report = fake([])
    rows = [
        _row(1, TODAY + timedelta(days=1), problem=True),
        _row(2, TODAY + timedelta(days=5)),
        _row(3, TODAY - timedelta(days=2), overdue=True),
        _row(4, TODAY),
    ]
    query = ReportQuery.from_params(report, {"problems": "0"}, TODAY)
    assert [r.id for r in query.apply(rows)] == ["3", "4", "1", "2"]


def test_column_sort_puts_missing_values_last_both_ways(fake):
    report = fake([])
    rows = [_row(1, TODAY, owed=20), _row(2, TODAY), _row(3, TODAY, owed=5), _row(4, TODAY)]
    asc = ReportQuery.from_params(report, {"sort": "owed"}, TODAY)
    assert [r.id for r in asc.apply(rows)] == ["3", "1", "2", "4"]
    desc = ReportQuery.from_params(report, {"sort": "owed", "desc": "1"}, TODAY)
    assert [r.id for r in desc.apply(rows)] == ["1", "3", "2", "4"]


def test_column_without_a_sort_value_sorts_by_its_text(fake):
    report = fake([])
    rows = [_row(1, TODAY, problem=True), _row(2, TODAY), _row(3, TODAY, problem=True)]
    query = ReportQuery.from_params(report, {"sort": "status"}, TODAY)
    assert [r.id for r in query.apply(rows)] == ["1", "3", "2"]


# --- the page ---


def test_overdue_rows_come_first_and_are_marked(client, admin, fake):
    today = timezone.localdate()
    fake(
        [
            _row(1, today - timedelta(days=3), overdue=True),
            _row(2, today + timedelta(days=1), problem=True),
        ]
    )
    resp = client.get(_url(problems="0"))
    rows = resp.context["page_obj"].object_list
    assert [r.id for r in rows] == ["1", "2"]
    body = resp.content.decode()
    assert body.count(">Overdue<") == 1


def test_fifty_one_rows_make_two_pages(client, admin, fake):
    today = timezone.localdate()
    fake([_row(n, today) for n in range(1, 52)])
    first = client.get(_url())
    body = first.content.decode()
    assert len(first.context["page_obj"].object_list) == 50
    assert "Showing 1 to 50 of 51" in body
    assert "page=2" in first.context["next_link"]
    assert first.context["previous_link"] == ""

    second = client.get(_url(page="2"))
    assert [r.id for r in second.context["page_obj"].object_list] == ["51"]
    assert "Showing 51 to 51 of 51" in second.content.decode()
    assert second.context["next_link"] == ""
    assert "page=" not in second.context["previous_link"]

    clamped = client.get(_url(page="9"))
    assert clamped.context["page_obj"].number == 2
    assert "page=2" in clamped.context["copy_link"]


def test_sort_headers_carry_aria_sort_and_links(client, admin, fake):
    fake([_row(1, timezone.localdate(), owed=4)])
    resp = client.get(_url(sort="owed", show="problem", page="1"))
    headers = {h["key"]: h for h in resp.context["headers"]}
    assert set(headers) == {"order", "owed", "status"}
    assert headers["owed"]["aria_sort"] == "ascending"
    assert headers["order"]["aria_sort"] == "none"
    # Clicking the sorted column again flips it; the Show filter stays, the page resets.
    flip = dict(parse_qsl(urlsplit(headers["owed"]["href"]).query))
    assert flip == {"preset": "n30", "show": "problem", "sort": "owed", "desc": "1"}
    body = resp.content.decode()
    assert 'aria-sort="ascending"' in body
    assert body.count('aria-sort="none"') == 2


def test_problems_toggle_clears_the_sort(client, admin, fake):
    fake([])
    resp = client.get(_url(sort="owed", desc="1"))
    assert not resp.context["query"].problems_first
    toggle = dict(parse_qsl(urlsplit(resp.context["problems_link"]).query))
    assert toggle == {"preset": "n30"}


def test_show_chips_and_the_summary(client, admin, fake):
    today = timezone.localdate()
    fake([_row(1, today, problem=True), _row(2, today), _row(3, today, problem=True)])
    resp = client.get(_url(show="ok"))
    chips = resp.context["chips"]
    assert [(c["label"], c["on"]) for c in chips] == [
        ("All", False),
        ("Needs action", False),
        ("Scheduled", True),
    ]
    assert [r.id for r in resp.context["page_obj"].object_list] == ["2"]
    # The summary counts every row in the dates, before the Show filter.
    assert resp.context["card"].big == "3"
    assert resp.context["card"].stat_value == "2"


def test_report_with_no_filters_shows_no_chips(client, admin):
    resp = client.get(_url("unpaid-deposits"))
    assert resp.context["chips"] == []


def test_detail_panel_data_has_every_column(client, admin, fake):
    fake([_row(7, timezone.localdate(), owed=12)])
    resp = client.get(_url())
    body = resp.content.decode()
    assert 'id="report-rows"' in body
    data = resp.context["detail_rows"]
    assert data == [
        {
            "id": "7",
            "url": "/portal/orders/7/",
            "tone": "quiet",
            "status": "Scheduled",
            "cells": [
                {"label": "Order", "value": "Q-7 · Customer 7"},
                {"label": "Owed", "value": "$12"},
                {"label": "Status", "value": "Scheduled"},
                {"label": "Email", "value": "c7@example.com"},
            ],
        }
    ]


def test_cells_split_into_primary_and_muted_lines(client, admin, fake):
    fake([_row(7, timezone.localdate())])
    body = client.get(_url()).content.decode()
    assert ">Q-7<" in body
    assert ">Customer 7<" in body


def test_as_of_is_in_the_business_zone(client, admin):
    resp = client.get(_url("unpaid-balances"))
    as_of = resp.context["as_of"]
    assert re.fullmatch(r"\d{2}:\d{2} [A-Z]{3,4}", as_of)
    assert as_of.endswith(timezone.localtime().tzname())
    assert f"As of {as_of}" in resp.content.decode()


def test_switch_menu_lists_every_visible_report(client, admin):
    body = client.get(_url("unpaid-balances")).content.decode()
    for key in ("unpaid-deposits", "missing-po", "missing-driver-details"):
        assert reverse("report_detail", args=[key]) in body


def test_query_count_is_constant(client, admin):
    def count(total: int) -> int:
        while Lead.objects.count() < total:
            _order(timezone.localdate() + timedelta(days=10))
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(_url("unpaid-balances"))
        assert resp.context["page_obj"].paginator.count == total
        return len(ctx.captured_queries)

    assert count(3) == count(12)


# --- navigation ---


def test_nav_shows_reports_only_to_admins(client):
    link = f'href="{reverse("reports_dashboard")}"'
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    assert link in client.get(reverse("dashboard")).content.decode()
    client.force_login(UserFactory(role=User.Role.AGENT))
    assert link not in client.get(reverse("dashboard")).content.decode()


def test_nav_marks_reports_active(client, admin):
    resp = client.get(_url("unpaid-balances"))
    assert resp.context["nav"] == "reports"


def test_reports_home_refuses_agents_and_opens_for_admins(client):
    client.force_login(UserFactory(role=User.Role.AGENT))
    assert client.get(reverse("reports_dashboard")).status_code == 403
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    assert client.get(reverse("reports_dashboard")).status_code == 200


def test_picker_config_names_its_own_json_id(client, admin):
    rng = resolve({"preset": "n7"}, "n7", TODAY)
    config = picker_config(rng, TODAY, "card-3", mode="post", url="/x/")
    assert (config["id"], config["mode"], config["url"]) == ("range-card-3", "post", "/x/")
    assert picker_config(rng, TODAY, "page")["mode"] == "navigate"
    body = client.get(_url("unpaid-balances")).content.decode()
    assert '<script id="range-page" type="application/json">' in body
    assert "rangePicker('range-page')" in body


def test_detail_panel_is_a_labelled_dialog_and_rows_are_labelled(client, admin, fake):
    fake([_row(7, timezone.localdate())])
    body = client.get(_url()).content.decode()
    assert 'role="dialog"' in body and 'aria-modal="true"' in body
    assert 'aria-labelledby="report-detail-title"' in body
    assert 'id="report-detail-title"' in body
    assert 'aria-label="Open details for Q-7"' in body
    assert 'role="menu"' not in body.split('id="switch-report"')[1][:200]


# --- report hooks for the revenue reports (spec 2026-12-09) ---


def test_problems_toggle_can_be_hidden(client, admin, fake):
    report = fake([_row(1, TODAY)], problems_toggle=False)
    body = client.get(_url()).content.decode()
    assert "Problems first" not in body
    query = ReportQuery.from_params(report, {"problems": "0"}, TODAY)
    assert query.problems_first and query.params() == {"preset": "n30"}


def test_year_reports_step_by_year_instead_of_a_range_picker(client, admin, fake):
    fake([], dates="year", default_preset="ytd", presets=("ytd", "year"))
    resp = client.get(_url(year="2025"))
    body = resp.content.decode()
    assert resp.context["query"].range.label == "2025"
    assert 'data-picker="range"' not in body
    nav = resp.context["year_nav"]
    assert nav["label"] == "2025"
    assert dict(parse_qsl(urlsplit(nav["previous"]).query)) == {"year": "2024"}
    assert dict(parse_qsl(urlsplit(nav["next"]).query)) == {"year": "2026"}
    assert 'aria-label="Previous year, 2024"' in body
    assert 'aria-label="Next year, 2026"' in body


def test_reports_without_dates_show_no_date_control(client, admin, fake):
    fake([], dates="none", default_preset="all", presets=("all",))
    resp = client.get(_url())
    body = resp.content.decode()
    assert 'data-picker="range"' not in body
    assert resp.context["year_nav"] is None
    assert "Previous year" not in body


def test_range_reports_keep_the_range_picker(client, admin, fake):
    fake([])
    body = client.get(_url()).content.decode()
    assert 'data-picker="range"' in body


def test_last_column_is_a_pill_unless_the_report_says_not(client, admin, fake):
    fake([_row(1, TODAY, problem=True)])
    assert "chip-danger" in client.get(_url()).content.decode()
    fake([_row(1, TODAY, problem=True)], status_pill=False)
    body = client.get(_url()).content.decode()
    assert "chip-danger" not in body
    assert "Declined" in body


def test_numeric_columns_align_right(client, admin, fake):
    report = fake([_row(1, TODAY, owed=40)])
    columns = tuple(
        Column(c.key, c.label, visible=c.visible, numeric=c.key == "owed") for c in report.columns
    )
    fake([_row(1, TODAY, owed=40)], columns=columns)
    resp = client.get(_url())
    assert [h["numeric"] for h in resp.context["headers"]] == [False, True, False]
    assert [numeric for _, _, numeric in resp.context["table"][0]["cells"]] == [
        False,
        True,
        False,
    ]
    assert resp.content.decode().count('data-numeric="1"') == 2


def test_card_trend_shows_beside_the_summary(client, admin, fake):
    fake(
        [],
        card=lambda rows, rng, now: Card(
            big="$48,200",
            big_label="revenue",
            stat_value="$1,205",
            stat_text="per trip",
            tone="ok",
            next="",
            visual={},
            rows=[],
            trend="+12%",
            trend_label="vs same dates last year",
            trend_tone="ok",
        ),
    )
    body = client.get(_url()).content.decode()
    assert "+12%" in body and "vs same dates last year" in body


def test_page_draws_paired_and_bar_charts(client, admin, fake):
    visual = {
        "kind": "bars",
        "bars": [
            {"label": "2025", "value": Decimal("100"), "current": False},
            {"label": "2026", "value": Decimal("50"), "current": True},
        ],
    }
    fake(
        [],
        card=lambda rows, rng, now: Card(
            big="$50",
            big_label="",
            stat_value="",
            stat_text="",
            tone="ok",
            next="",
            visual=visual,
            rows=[],
        ),
    )
    resp = client.get(_url())
    assert resp.context["visual"]["kind"] == "bars"
    body = resp.content.decode()
    assert '<table class="sr-only">' in body


def test_existing_reports_keep_their_forward_presets_and_sales_reports_look_back(client, admin):
    def offered(key: str) -> list[str]:
        resp = client.get(_url(key))
        return [p["id"] for p in resp.context["range_picker"]["presets"]]

    for key in ("unpaid-balances", "unpaid-deposits", "missing-po", "missing-driver-details"):
        assert offered(key) == ["n7", "n30", "n60", "p30n60", "this_month", "next_month"]
    for key in ("sales-to-date", "affiliate-revenue"):
        assert offered(key) == ["ytd", "p365", "last_year", "all"]
    assert client.get(_url("unpaid-balances", preset="ytd")).context["query"].range.preset == (
        "n60"
    )
    assert client.get(_url("sales-to-date", preset="n7")).context["query"].range.preset == "ytd"


def test_the_header_bar_names_the_report(client, admin):
    """The shell's header reads `page_title`; without it a report said "Lead Manager"."""
    assert client.get(_url("unpaid-balances")).context["page_title"] == "Unpaid balances"


def test_the_first_column_keeps_room_for_its_name():
    """Every cell is `max-w-0` so long text truncates instead of widening the table; the
    first column (the affiliate, customer or order a row is about) also gets a floor, else
    it shrinks to its heading and reads "Chesapeake Executiv..." beside empty space."""
    from django.conf import settings

    src = (settings.BASE_DIR / "templates" / "reports" / "_table.html").read_text()
    assert '{% if forloop.first %} min-w-[13rem]{% endif %}' in src
