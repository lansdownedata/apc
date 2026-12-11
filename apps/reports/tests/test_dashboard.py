"""The Reports dashboard (spec 2026-12-02 §6): one shared grid of cards, each with its own
saved size, position and dates, edited in place and saved for every admin."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing.tests.test_missing_po_report import _group
from apps.billing.tests.test_missing_po_report import _order as po_order
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import PaymentPlan
from apps.payments.tests.test_balance_report import _order
from apps.reports import dashboard, registry
from apps.reports.models import DashboardCard
from apps.reports.registry import Card, Column, Report, Row
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

DEFAULT = [
    ("unpaid-balances", "L"),
    ("missing-po", "L"),
    ("missing-driver-details", "L"),
    ("unpaid-deposits", "L"),
    # Revenue (APC-145, migration 0003): after the first four.
    ("sales-to-date", "L"),
    ("sales-by-month", "L"),
    ("sales-by-year", "L"),
    ("affiliate-revenue", "L"),
]
# The cards whose large body lists rows (the revenue cards draw a chart instead).
ROW_CARDS = ["unpaid-balances", "missing-po", "missing-driver-details", "unpaid-deposits"]
# 2:14 PM EST on Dec 2.
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
FAKE = "test-card"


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


def _layout() -> list[tuple[str, str]]:
    return list(DashboardCard.objects.order_by("position").values_list("report_key", "size"))


def _post_json(client, name: str, payload, *args):
    return client.post(
        reverse(name, args=args), data=json.dumps(payload), content_type="application/json"
    )


def _row(n: int, *, problem: bool = True) -> Row:
    return Row(
        id=str(n),
        cells={"order": f"Q-{n} · Customer {n}", "pickup": "Dec 3, 7:30 AM EST"},
        sort={"order": n},
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone="danger" if problem else "quiet",
        status="Declined" if problem else "Scheduled",
        pickup_date=date(2026, 12, 3),
        overdue=False,
        url=f"/portal/orders/{n}/",
    )


@pytest.fixture
def fake(monkeypatch):
    """Register a report whose card carries the given visual, and put it on the dashboard."""

    def install(visual: dict, rows: list[Row] | None = None, **kw) -> Report:
        report = Report(
            key=FAKE,
            title="Test card",
            group="Money",
            question="What is on the test card?",
            description="Fixed card for the dashboard tests.",
            default_preset="n30",
            filters=(),
            columns=(
                Column("order", "Order", visible=True),
                Column("pickup", "Pickup", visible=True),
            ),
            rows=lambda rng, now: list(rows or []),
            card=lambda r, rng, now: Card(
                big="$6,410",
                big_label="owed on 2 card orders",
                stat_value="$3,345",
                stat_text="needs action, on 1 order",
                tone="danger",
                next="Q-1042 · Dec 7 · Declined",
                visual=visual,
                rows=r[:3],
            ),
        )
        report = replace(report, **kw)
        monkeypatch.setitem(registry._REPORTS, FAKE, report)
        DashboardCard.objects.all().delete()
        DashboardCard.objects.create(report_key=FAKE, position=0, size="L")
        return report

    return install


def _days(owed: list[int], needs: list[int], *, has_data: bool = True) -> dict:
    labels = ["Nov 26", "Nov 27", "Nov 28", "Nov 29", "Nov 30", "Dec 1", "Today"]
    days = [
        {
            "day": date(2026, 11, 26) + timedelta(days=i),
            "label": labels[i],
            "owed": Decimal(owed[i]),
            "needs_action": Decimal(needs[i]),
            "has_data": has_data or i == 6,
        }
        for i in range(7)
    ]
    return {"kind": "days", "days": days, "max": max(Decimal(o) for o in owed)}


# --- the default layout ---


def test_default_layout_is_seeded_by_the_migration():
    assert _layout() == DEFAULT
    assert set(DashboardCard.objects.values_list("range_preset", flat=True)) == {""}


def test_cards_follow_the_saved_order_with_spans():
    cards = dashboard.cards_for(UserFactory(role=User.Role.OWNER_ADMIN), NOW)
    assert [c["report"].key for c in cards] == [k for k, _ in DEFAULT]
    assert {c["span"] for c in cards} == {6}
    assert all(isinstance(c["card"], Card) for c in cards)


def test_spans_per_size():
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    sizes = ["S", "M", "L", "XL"] * 2
    for card, size in zip(DashboardCard.objects.order_by("position"), sizes, strict=True):
        card.size = size
        card.save(update_fields=["size"])
    assert [c["span"] for c in dashboard.cards_for(user, NOW)] == [3, 4, 6, 12] * 2


def test_card_range_is_preset_then_custom_then_report_default():
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    DashboardCard.objects.filter(report_key="unpaid-balances").update(range_preset="n7")
    DashboardCard.objects.filter(report_key="missing-po").update(
        range_start=date(2026, 12, 5), range_end=date(2026, 12, 20)
    )
    by_key = {c["report"].key: c["range"] for c in dashboard.cards_for(user, NOW)}
    assert by_key["unpaid-balances"].preset == "n7"
    assert (by_key["unpaid-balances"].start, by_key["unpaid-balances"].end) == (
        date(2026, 12, 2),
        date(2026, 12, 9),
    )
    assert by_key["missing-po"].preset == "custom"
    assert (by_key["missing-po"].start, by_key["missing-po"].end) == (
        date(2026, 12, 5),
        date(2026, 12, 20),
    )
    assert by_key["missing-driver-details"].preset == "n7"  # the report's default
    assert by_key["unpaid-deposits"].preset == "n30"
    assert by_key["sales-to-date"].preset == "ytd"


def test_unknown_saved_key_is_skipped(client, admin):
    DashboardCard.objects.create(report_key="retired-report", position=9, size="L")
    keys = [c["report"].key for c in dashboard.cards_for(admin, NOW)]
    assert "retired-report" not in keys and len(keys) == len(DEFAULT)
    assert client.get(reverse("reports_dashboard")).status_code == 200


def test_report_the_user_may_not_see_is_skipped(admin, fake):
    fake({"kind": "buckets", "buckets": []}, allowed=lambda u: False)
    assert dashboard.cards_for(admin, NOW) == []


# --- the page ---


def test_empty_database_renders_every_card_with_zeros(client, admin):
    resp = client.get(reverse("reports_dashboard"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert resp.context["nav"] == "reports"
    for key, _ in DEFAULT:
        assert registry.get(key).title in body
    assert "$0" in body
    assert "Nothing in these dates." in body
    assert "Open the full report" in body


def test_card_links_carry_the_cards_dates(client, admin):
    DashboardCard.objects.filter(report_key="missing-po").update(range_preset="n7")
    DashboardCard.objects.filter(report_key="unpaid-deposits").update(
        range_start=date(2026, 12, 5), range_end=date(2026, 12, 20)
    )
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert f'href="{reverse("report_detail", args=["missing-po"])}?preset=n7"' in body
    assert (
        f'href="{reverse("report_detail", args=["unpaid-deposits"])}'
        '?start=2026-12-05&amp;end=2026-12-20"'
    ) in body
    assert "Dec 5 to Dec 20" in body


def test_card_pickers_post_to_the_cards_range_endpoint(client, admin):
    resp = client.get(reverse("reports_dashboard"))
    body = resp.content.decode()
    url = reverse("reports_card_range", args=["missing-po"])
    assert "rangePicker('range-card-missing-po')" in body
    config = json.loads(
        body.split('<script id="range-card-missing-po" type="application/json">')[1].split(
            "</script>"
        )[0]
    )
    assert (config["mode"], config["url"]) == ("post", url)


def test_small_card_shows_next_line_and_large_card_shows_rows(client, admin, fake):
    """Both bodies render (a resize in edit mode previews at once); the size hides one."""
    fake({"kind": "buckets", "buckets": []}, rows=[_row(1), _row(2, problem=False)])
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert 'href="/portal/orders/1/"' in body and 'href="/portal/orders/2/"' in body
    assert '<div data-part="next" x-show="!largeOf(key)" style="display: none"' in body
    assert '<div data-part="large" x-show="largeOf(key)" class=' in body
    DashboardCard.objects.filter(report_key=FAKE).update(size="S")
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert "Q-1042 · Dec 7 · Declined" in body
    assert '<div data-part="next" x-show="!largeOf(key)" class=' in body
    assert '<div data-part="large" x-show="largeOf(key)" style="display: none"' in body


def test_days_visual_readout_and_no_data_days(client, admin, fake):
    visual = _days([0, 0, 0, 0, 0, 6410, 6410], [0, 0, 0, 0, 0, 3345, 3345], has_data=False)
    visual["days"][5]["has_data"] = True
    fake(visual)
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert "Dec 1: $6,410 owed, $3,345 needs action" in body
    assert "Today: $6,410 owed, $3,345 needs action" in body
    assert 'title="No data yet"' in body
    assert "Nov 26: No data yet" in body


def test_days_visual_bar_heights_are_relative_to_the_max(admin, fake):
    fake(_days([1000, 2000, 2000, 2000, 2000, 2000, 2000], [0, 0, 0, 0, 0, 0, 500]))
    bars = dashboard.cards_for(admin, NOW)[0]["visual"]["days"]
    assert (bars[0]["scheduled_pct"], bars[0]["action_pct"]) == (50, 0)
    assert (bars[6]["scheduled_pct"], bars[6]["action_pct"]) == (75, 25)


def test_days_visual_with_zero_max_renders(client, admin, fake):
    fake(_days([0] * 7, [0] * 7))
    resp = client.get(reverse("reports_dashboard"))
    assert resp.status_code == 200
    bars = dashboard.cards_for(admin, NOW)[0]["visual"]["days"]
    assert {(b["scheduled_pct"], b["action_pct"]) for b in bars} == {(0, 0)}


def test_split_visual_with_zero_total_renders(client, admin, fake):
    zero = {"label": "Trips done", "amount": Decimal("0"), "orders": 0}
    fake({"kind": "split", "a": zero, "b": {**zero, "label": "Upcoming"}})
    resp = client.get(reverse("reports_dashboard"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Trips done: $0 on 0 orders" in body
    visual = dashboard.cards_for(admin, NOW)[0]["visual"]
    assert (visual["a"]["pct"], visual["b"]["pct"]) == (0, 0)


def test_split_visual_shares(admin, fake):
    fake(
        {
            "kind": "split",
            "a": {"label": "Trips done", "amount": Decimal("3480"), "orders": 1},
            "b": {"label": "Upcoming", "amount": Decimal("1160"), "orders": 2},
        }
    )
    visual = dashboard.cards_for(admin, NOW)[0]["visual"]
    assert (visual["a"]["pct"], visual["b"]["pct"]) == (75, 25)
    assert visual["a"]["text"] == "Trips done: $3,480 on 1 order"
    assert visual["b"]["text"] == "Upcoming: $1,160 on 2 orders"


def test_buckets_visual_tiles_go_quiet_when_empty(client, admin, fake):
    fake(
        {
            "kind": "buckets",
            "buckets": [
                {"label": "Under 24 hours", "value": 0, "tone": "danger"},
                {"label": "24 to 48 hours", "value": 2, "tone": "warn"},
                {"label": "Later", "value": "$0", "tone": "quiet"},
            ],
        }
    )
    tiles = dashboard.cards_for(admin, NOW)[0]["visual"]["buckets"]
    assert [t["tone"] for t in tiles] == ["quiet", "warn", "quiet"]
    assert "24 to 48 hours" in client.get(reverse("reports_dashboard")).content.decode()


def test_every_card_removed_shows_the_empty_state(client, admin):
    DashboardCard.objects.all().delete()
    resp = client.get(reverse("reports_dashboard"))
    assert resp.status_code == 200
    assert "No cards on the dashboard yet." in resp.content.decode()


def test_dashboard_config_lists_layout_and_catalog(client, admin):
    resp = client.get(reverse("reports_dashboard"))
    config = resp.context["dashboard_config"]
    assert config["layout"] == [{"key": k, "size": s} for k, s in DEFAULT]
    assert config["layout_url"] == reverse("reports_layout")
    groups = {g["group"]: [r["key"] for r in g["reports"]] for g in config["catalog"]}
    assert groups == {
        "Money": ["unpaid-balances", "unpaid-deposits"],
        "Billing": ["missing-po"],
        "Dispatch": ["missing-driver-details"],
        "Sales": ["sales-to-date", "sales-by-month", "sales-by-year", "affiliate-revenue"],
    }
    assert 'id="reports-dashboard"' in resp.content.decode()


def _deposit_order(days_out: int) -> Lead:
    """A booked order with no deposit paid: $400, so $200 due at the default 50%."""
    lead = LeadFactory(status=Lead.Status.BOOKED)
    TransferReservationFactory(
        lead=lead,
        rate=Decimal("400.00"),
        pickup_date=timezone.localdate() + timedelta(days=days_out),
    )
    PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal("400.00"),
        deposit_status=PaymentPlan.DepositStatus.UNSENT,
    )
    return lead


def _po_order(days_out: int) -> Lead:
    status = Reservation._meta.get_field("trip_status").default
    lead = po_order((0, "500.00", status), group=_group())
    for trip in lead.made:
        trip.pickup_date = timezone.localdate() + timedelta(days=days_out)
        trip.save(update_fields=["pickup_date"])
    return lead


def _driverless_trip(days_out: int) -> Reservation:
    trip = TransferReservationFactory(
        lead=LeadFactory(status=Lead.Status.BOOKED),
        pickup_date=timezone.localdate() + timedelta(days=days_out),
        pickup_timezone="America/New_York",
        trip_status=Reservation.TripStatus.ASSIGNED,
    )
    AssignmentFactory(reservation=trip, status=Assignment.Status.CONFIRMED)
    return trip


def test_query_count_is_constant(client, admin):
    """Orders feeding every card: a balance, a deposit, a missing PO and a driverless trip."""
    made = 0

    def count(total: int) -> int:
        nonlocal made
        while made < total:
            _order(timezone.localdate() + timedelta(days=10))
            _deposit_order(10)
            _po_order(10)
            _driverless_trip(3)
            made += 1
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(reverse("reports_dashboard"))
        assert resp.status_code == 200
        assert {c["report"].key: len(c["card"].rows) for c in resp.context["cards"]} == {
            key: 3 if key in ROW_CARDS else 0 for key, _ in DEFAULT
        }
        return len(ctx.captured_queries)

    # The first page load creates the dispatch alert settings row; count from the second.
    client.get(reverse("reports_dashboard"))
    assert count(3) == count(12)


# --- card rows (spec 6.3: amount and pickup date in the middle) ---


def _card(user, key: str) -> dict:
    return next(c for c in dashboard.cards_for(user, timezone.now()) if c["report"].key == key)


def _day(days_out: int) -> str:
    day = timezone.localdate() + timedelta(days=days_out)
    return f"{day:%b} {day.day}"


def test_balance_card_rows_show_the_owed_amount_and_pickup_date(admin):
    lead = _order(timezone.localdate() + timedelta(days=10))
    (row,) = _card(admin, "unpaid-balances")["rows"]
    assert (row["primary"], row["detail"]) == (lead.quote_no, f"$1,200 · {_day(10)}")


def test_deposit_card_rows_show_the_deposit_due_and_pickup_date(admin):
    lead = _deposit_order(10)
    (row,) = _card(admin, "unpaid-deposits")["rows"]
    assert (row["primary"], row["detail"]) == (lead.quote_no, f"$200 · {_day(10)}")


def test_missing_po_card_rows_show_the_amount_once(admin):
    lead = _po_order(10)
    (row,) = _card(admin, "missing-po")["rows"]
    assert row["primary"] == lead.quote_no
    assert "$" not in row["rest"]
    assert row["detail"] == f"$500 · {_day(10)}"


def test_driver_card_rows_keep_affiliate_and_pickup_time(admin):
    trip = _driverless_trip(3)
    (row,) = _card(admin, "missing-driver-details")["rows"]
    assert row["primary"] == trip.assignments.get().vendor.name
    assert row["detail"].startswith(_day(3))


def test_days_readout_stays_on_the_focused_bar(client, admin):
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert '@mouseleave="on = focused ?? 6"' in body
    assert '@blur="focused = null; on = 6"' in body


# --- saving the layout ---


def test_layout_save_replaces_order_and_sizes_and_keeps_dates(client, admin):
    DashboardCard.objects.filter(report_key="missing-po").update(range_preset="n7")
    DashboardCard.objects.filter(report_key="unpaid-deposits").update(
        range_start=date(2026, 12, 5), range_end=date(2026, 12, 20)
    )
    resp = _post_json(
        client,
        "reports_layout",
        [
            {"key": "unpaid-deposits", "size": "XL"},
            {"key": "missing-po", "size": "S"},
            {"key": "unpaid-balances", "size": "M"},
        ],
    )
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    assert _layout() == [("unpaid-deposits", "XL"), ("missing-po", "S"), ("unpaid-balances", "M")]
    assert DashboardCard.objects.get(report_key="missing-po").range_preset == "n7"
    deposits = DashboardCard.objects.get(report_key="unpaid-deposits")
    assert (deposits.range_start, deposits.range_end) == (date(2026, 12, 5), date(2026, 12, 20))


def test_layout_save_can_empty_the_dashboard(client, admin):
    assert _post_json(client, "reports_layout", []).status_code == 200
    assert _layout() == []


@pytest.mark.parametrize(
    "payload",
    [
        [{"key": "missing-po", "size": "XXL"}],
        [{"key": "retired-report", "size": "L"}],
        [{"key": "missing-po", "size": "L"}, {"key": "missing-po", "size": "S"}],
        [{"key": "missing-po"}],
        {"key": "missing-po", "size": "L"},
        ["missing-po"],
        [{"key": ["missing-po"], "size": "L"}],
        [{"key": "missing-po", "size": ["L"]}],
        [{"key": {"a": 1}, "size": "L"}],
    ],
)
def test_layout_save_refuses_bad_input(client, admin, payload):
    resp = _post_json(client, "reports_layout", payload)
    assert resp.status_code == 400
    assert resp.json()["error"]
    assert _layout() == DEFAULT


def test_layout_error_copy_is_plain(client, admin):
    resp = _post_json(client, "reports_layout", [{"key": "retired-report", "size": "L"}])
    assert resp.json() == {"error": "That report isn't available."}


def test_layout_save_race_on_a_new_card_is_a_409(client, admin, monkeypatch):
    from django.db import IntegrityError

    DashboardCard.objects.filter(report_key="missing-po").delete()

    def taken(**kw):
        raise IntegrityError("Duplicate entry")

    monkeypatch.setattr(DashboardCard.objects, "create", taken)
    resp = _post_json(client, "reports_layout", [{"key": "missing-po", "size": "L"}])
    assert resp.status_code == 409
    assert resp.json()["error"]


def test_layout_save_refuses_a_body_that_is_not_json(client, admin):
    resp = client.post(reverse("reports_layout"), data="nope", content_type="application/json")
    assert resp.status_code == 400
    assert _layout() == DEFAULT


def test_layout_save_keeps_cards_this_admin_cannot_see(client, admin, monkeypatch):
    hidden = replace(registry.get("missing-po"), key="hidden-report", allowed=lambda u: False)
    monkeypatch.setitem(registry._REPORTS, "hidden-report", hidden)
    DashboardCard.objects.create(report_key="hidden-report", position=4, size="S")
    resp = _post_json(client, "reports_layout", [{"key": "missing-po", "size": "L"}])
    assert resp.status_code == 200
    assert _layout() == [("missing-po", "L"), ("hidden-report", "S")]
    resp = _post_json(client, "reports_layout", [{"key": "hidden-report", "size": "L"}])
    assert resp.status_code == 400


# --- a card's dates ---


def _range(client, key: str, **data):
    return client.post(reverse("reports_card_range", args=[key]), data=data)


def test_card_range_saves_a_preset(client, admin):
    DashboardCard.objects.filter(report_key="missing-po").update(
        range_start=date(2026, 12, 5), range_end=date(2026, 12, 20)
    )
    resp = _range(client, "missing-po", preset="next_month")
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    card = DashboardCard.objects.get(report_key="missing-po")
    assert (card.range_preset, card.range_start, card.range_end) == ("next_month", None, None)


def test_card_range_saves_custom_dates(client, admin):
    DashboardCard.objects.filter(report_key="missing-po").update(range_preset="n7")
    resp = _range(client, "missing-po", start="2026-12-05", end="2026-12-20")
    assert resp.status_code == 200
    card = DashboardCard.objects.get(report_key="missing-po")
    assert (card.range_preset, card.range_start, card.range_end) == (
        "",
        date(2026, 12, 5),
        date(2026, 12, 20),
    )


@pytest.mark.parametrize(
    "data",
    [
        {"preset": "n90"},
        {"start": "2026-12-20", "end": "2026-12-05"},
        {"start": "2026-12-05"},
        {"start": "soon", "end": "2026-12-05"},
        {},
    ],
)
def test_card_range_refuses_bad_input(client, admin, data):
    resp = _range(client, "missing-po", **data)
    assert resp.status_code == 400
    assert resp.json()["error"]
    card = DashboardCard.objects.get(report_key="missing-po")
    assert (card.range_preset, card.range_start, card.range_end) == ("", None, None)


def test_card_range_for_a_card_not_on_the_dashboard_is_404(client, admin):
    DashboardCard.objects.filter(report_key="missing-po").delete()
    assert _range(client, "missing-po", preset="n7").status_code == 404
    assert _range(client, "retired-report", preset="n7").status_code == 404


# --- the report page's toggle ---


def test_toggle_removes_then_adds_at_the_end(client, admin):
    url = reverse("reports_toggle", args=["missing-po"])
    resp = client.post(url)
    assert resp.json() == {"ok": True, "on_dashboard": False}
    assert "missing-po" not in dict(_layout())
    resp = client.post(url)
    assert resp.json() == {"ok": True, "on_dashboard": True}
    assert _layout()[-1] == ("missing-po", "L")
    card = DashboardCard.objects.get(report_key="missing-po")
    assert (card.range_preset, card.range_start, card.range_end) == ("", None, None)


def test_toggle_when_another_admin_just_added_it(client, admin, monkeypatch):
    DashboardCard.objects.filter(report_key="missing-po").delete()
    real = dashboard.next_position

    def racing() -> int:
        # The other admin's request lands between our check and our insert.
        DashboardCard.objects.create(report_key="missing-po", position=99, size="S")
        return real()

    monkeypatch.setattr(dashboard, "next_position", racing)
    resp = client.post(reverse("reports_toggle", args=["missing-po"]))
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "on_dashboard": True}
    assert DashboardCard.objects.filter(report_key="missing-po").count() == 1


def test_card_range_and_toggle_refuse_a_report_the_admin_cannot_see(client, admin, fake):
    fake({"kind": "buckets", "buckets": []}, allowed=lambda u: False)
    assert _range(client, FAKE, preset="n7").status_code == 403
    assert client.post(reverse("reports_toggle", args=[FAKE])).status_code == 403
    assert DashboardCard.objects.filter(report_key=FAKE).exists()


def test_toggle_unknown_report_is_404(client, admin):
    assert client.post(reverse("reports_toggle", args=["retired-report"])).status_code == 404


def test_report_page_shows_the_toggle(client, admin):
    url = reverse("report_detail", args=["missing-po"])
    body = client.get(url).content.decode()
    assert reverse("reports_toggle", args=["missing-po"]) in body
    assert "On the dashboard" in body
    DashboardCard.objects.filter(report_key="missing-po").delete()
    assert 'data-on="false"' in client.get(url).content.decode()


def _js_component(name: str) -> str:
    js = (settings.BASE_DIR / "static" / "js" / "app.js").read_text()
    start = js.index(f"function {name}(")
    return js[start : js.index(f"window.{name} = {name};", start)]


def test_report_page_toggle_asks_before_removing_the_card():
    js = _js_component("reportDashboardToggle")
    assert 'Alpine.store("modal").confirm({' in js
    assert "Remove this card from the dashboard for every admin?" in js
    # Adding needs no confirm: the send runs straight away when the card is off.
    assert "if (!this.on) return this.send();" in js


def test_edit_mode_remove_is_a_draft_change_with_no_confirm():
    js = _js_component("reportsDashboard")
    remove = js[js.index("    remove(key) {") : js.index("    add(key) {")]
    assert "confirm" not in remove


# --- access ---


def test_every_endpoint_refuses_agents(client, agent):
    assert client.get(reverse("reports_dashboard")).status_code == 403
    assert _post_json(client, "reports_layout", []).status_code == 403
    assert _range(client, "missing-po", preset="n7").status_code == 403
    assert client.post(reverse("reports_toggle", args=["missing-po"])).status_code == 403
    assert _layout() == DEFAULT


def test_endpoints_take_post_only(client, admin):
    assert client.get(reverse("reports_layout")).status_code == 405
    assert client.get(reverse("reports_card_range", args=["missing-po"])).status_code == 405
    assert client.get(reverse("reports_toggle", args=["missing-po"])).status_code == 405


# --- the revenue visuals (spec 2026-12-09) ---


def test_ranked_visual_bars_are_shares_of_the_largest(admin, fake):
    fake(
        {
            "kind": "ranked",
            "items": [
                {"label": "Acme", "value": Decimal("400"), "note": "4 trips · 80%", "url": "/a/"},
                {"label": "Dana", "value": Decimal("100"), "note": "1 trip · 20%", "url": "/d/"},
            ],
            "empty": "No trips in these dates.",
        }
    )
    visual = dashboard.cards_for(admin, NOW)[0]["visual"]
    assert visual["replaces_rows"] is True
    assert [(i["text"], i["pct"]) for i in visual["items"]] == [("$400", 100.0), ("$100", 25.0)]


def test_pairs_visual_scales_both_series_to_one_max(admin, fake):
    fake(
        {
            "kind": "pairs",
            "series": ("2026", "2025"),
            "groups": [
                {"label": "Jan", "a": Decimal("200"), "b": Decimal("100")},
                {"label": "Feb", "a": Decimal("0"), "b": Decimal("50")},
            ],
        }
    )
    visual = dashboard.cards_for(admin, NOW)[0]["visual"]
    assert [(g["a_pct"], g["b_pct"]) for g in visual["groups"]] == [(100.0, 50.0), (0.0, 25.0)]
    assert visual["groups"][0]["title"] == "Jan: 2026 $200, 2025 $100"
    assert visual["replaces_rows"]
    assert {"pairs", "bars"} == dashboard.PAGE_VISUALS


def test_bars_visual_and_zero_max(client, admin, fake):
    fake(
        {
            "kind": "bars",
            "bars": [
                {"label": "2025", "value": Decimal("0"), "current": False},
                {"label": "2026", "value": Decimal("0"), "current": True},
            ],
        }
    )
    visual = dashboard.cards_for(admin, NOW)[0]["visual"]
    assert [b["pct"] for b in visual["bars"]] == [0.0, 0.0]
    assert visual["bars"][1]["title"] == "2026: $0"
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert "Nothing in these dates." not in body
    assert '<table class="sr-only">' in body


def test_card_without_a_range_shows_no_picker(client, admin, fake):
    fake({}, dates="none", default_preset="all", presets=("all",))
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert 'data-picker="range"' not in body


def test_card_shows_its_trend(client, admin, fake):
    report = fake({})
    card = report.card([], None, NOW)
    monkeypatched = replace(card, trend="−8%", trend_label="vs same days last year")
    registry._REPORTS[FAKE] = replace(report, card=lambda r, rng, now: monkeypatched)
    body = client.get(reverse("reports_dashboard")).content.decode()
    assert "−8%" in body and "vs same days last year" in body


def test_revenue_cards_follow_an_edited_layout():
    """0003 appends after whatever is there, keeping an admin's own order and sizes."""
    import importlib

    from django.apps import apps as django_apps

    migration = importlib.import_module("apps.reports.migrations.0003_revenue_cards")
    DashboardCard.objects.filter(report_key__in=migration.REVENUE).delete()
    DashboardCard.objects.filter(report_key="missing-po").update(position=7, size="S")
    migration.seed(django_apps, None)
    assert _layout()[-5:] == [
        ("missing-po", "S"),
        ("sales-to-date", "L"),
        ("sales-by-month", "L"),
        ("sales-by-year", "L"),
        ("affiliate-revenue", "L"),
    ]
    migration.seed(django_apps, None)
    assert DashboardCard.objects.count() == len(DEFAULT)


def test_card_range_refuses_a_preset_the_report_does_not_offer(client, admin):
    resp = client.post(reverse("reports_card_range", args=["unpaid-balances"]), {"preset": "ytd"})
    assert resp.status_code == 400
    resp = client.post(reverse("reports_card_range", args=["sales-to-date"]), {"preset": "n7"})
    assert resp.status_code == 400
    resp = client.post(reverse("reports_card_range", args=["sales-to-date"]), {"preset": "p365"})
    assert resp.status_code == 200
    by_key = {c["report"].key: c for c in dashboard.cards_for(admin, NOW)}
    assert [p["id"] for p in by_key["unpaid-balances"]["picker"]["presets"]][0] == "n7"
    assert [p["id"] for p in by_key["sales-to-date"]["picker"]["presets"]] == [
        "ytd",
        "p365",
        "last_year",
        "all",
    ]
    assert by_key["sales-to-date"]["range"].preset == "p365"


def test_a_saved_preset_the_report_no_longer_offers_falls_back(admin):
    DashboardCard.objects.filter(report_key="unpaid-balances").update(range_preset="ytd")
    by_key = {c["report"].key: c for c in dashboard.cards_for(admin, NOW)}
    assert by_key["unpaid-balances"]["range"].preset == "n60"


def test_the_header_bar_names_the_reports_page(client, admin):
    """The shell's header reads `page_title`; without it Reports said "Lead Manager"."""
    assert client.get(reverse("reports_dashboard")).context["page_title"] == "Reports"
