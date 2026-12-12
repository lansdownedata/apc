"""The trip editor is its own component, so every screen that lists trips can open it.

It used to live inside `quoteWorkspace()` and read ~45 of that component's members, which
meant the only page that could edit a trip was the quote. The order page had to link back
to the quote to change a pickup time, and the dispatch drawer could not offer it at all.

`reservationEditor()` now owns the modal and listens on the window, so a trip line opens it
with `$dispatch("reservation-edit", {id})` from whatever scope it happens to sit in.
"""

from decimal import Decimal
from pathlib import Path

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory, StopFactory

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parents[3]
APP_JS = (ROOT / "static" / "js" / "app.js").read_text()
EDITOR = (ROOT / "templates" / "leads" / "_reservation_editor.html").read_text()
GREETER_FORM = (ROOT / "templates" / "reservations" / "_greeter_form.html").read_text()
TRIP_LINE = (ROOT / "templates" / "components" / "trip_line.html").read_text()


def _order() -> Lead:
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(lead=lead, rate=Decimal("500"), hours=1, min_hours=0)
    StopFactory(reservation=trip, sequence=0, address="Dulles International")
    StopFactory(reservation=trip, sequence=1, address="The Hay-Adams")
    return lead


@pytest.fixture
def agent(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))


# --- the component stands on its own ------------------------------------------------


def test_the_editor_is_its_own_alpine_component():
    assert "function reservationEditor(" in APP_JS
    assert "window.reservationEditor = reservationEditor" in APP_JS


def test_the_editor_partial_carries_its_own_scope():
    """It used to have no x-data at all and borrow the workspace's."""
    assert "reservationEditor(" in EDITOR


def test_the_editor_opens_from_anywhere_on_the_page():
    """A window event, the same way the dispatch drawer is opened."""
    assert "reservation-edit" in APP_JS
    assert "reservation-new" in APP_JS
    assert "$dispatch('reservation-edit'" in TRIP_LINE


def test_the_workspace_no_longer_owns_the_editor():
    workspace = APP_JS[
        APP_JS.index("function quoteWorkspace(") : APP_JS.index("function reservationEditor(")
    ]
    for moved in ("blankReservation(", "saveReservation(", "applyCostPrice(", "verifyPill("):
        assert moved not in workspace, moved


# --- both screens can edit a trip ---------------------------------------------------


def _body(client, url) -> str:
    return client.get(url).content.decode()


def test_the_order_page_can_edit_a_trip_in_place(client, agent):
    lead = _order()
    body = _body(client, reverse("order_detail", args=[lead.pk]))
    assert "reservationEditor(" in body
    assert "$dispatch('reservation-edit'" in body
    # and no longer bounces back to the quote to do it
    assert f"{reverse('lead_detail', args=[lead.pk])}?edit=" not in body


def test_the_quote_workspace_still_edits_a_trip(client, agent):
    lead = _order()
    body = _body(client, reverse("lead_detail", args=[lead.pk]))
    assert "reservationEditor(" in body
    assert "$dispatch('reservation-edit'" in body


def test_the_order_page_can_add_a_trip(client, agent):
    body = _body(client, reverse("order_detail", args=[_order().pk]))
    assert "$dispatch('reservation-new')" in body


def test_each_vehicle_in_a_set_is_editable_from_the_order_page(client, agent):
    """A linked set expands to its coaches; each one is its own trip."""
    import uuid

    lead = LeadFactory(status=Lead.Status.BOOKED)
    key = uuid.uuid4()
    members = []
    for _ in range(3):
        trip = ReservationFactory(
            lead=lead, rate=Decimal("500"), hours=1, min_hours=0, group_key=key
        )
        StopFactory(reservation=trip, sequence=0, address="Dulles International")
        StopFactory(reservation=trip, sequence=1, address="The Hay-Adams")
        members.append(trip)
    body = _body(client, reverse("order_detail", args=[lead.pk]))
    for trip in members:
        assert f"$dispatch('reservation-edit', {{ id: {trip.pk} }})" in body, trip.pk


def test_both_screens_offer_one_copy_of_the_editor():
    """Two copies on one page would collide on the Tom Select ids inside it."""
    order_page = (ROOT / "templates" / "orders" / "order_detail.html").read_text()
    workspace = (ROOT / "templates" / "leads" / "lead_detail.html").read_text()
    for page in (order_page, workspace):
        assert page.count('include "leads/_reservation_editor.html"') == 1


# --- saving stays on the page you saved from ----------------------------------------


def test_saving_returns_to_the_page_it_was_opened_from(client, agent):
    """It used to navigate to the quote, which threw an ops user off their order."""
    assert "window.location = r.url" not in APP_JS
    assert "location.reload()" in APP_JS


def test_a_trip_saved_from_the_order_page_is_still_saved(client, agent):
    lead = _order()
    trip = lead.reservations.first()
    resp = client.post(
        reverse("reservation_save"),
        data={
            "lead_id": lead.pk,
            "id": trip.pk,
            "tripType": "transfer",
            "pax": 9,
            "rate": "725",
            "stops": [{"address": "Dulles International"}, {"address": "The Watergate"}],
        },
        content_type="application/json",
    )
    assert resp.status_code in (200, 302)
    trip.refresh_from_db()
    assert trip.passengers == 9
    assert trip.rate == Decimal("725")


# --- overtime hours and extras (spec 2026-10-25 §3, APC-100) ----------------------------


def test_the_editor_offers_the_five_extra_buttons_and_an_overtime_box(agent, client):
    body = client.get(reverse("lead_detail", args=[_order().pk])).content.decode()

    assert "data-overtime-hours" in body
    assert "addExtra(kind)" in body
    for label in ("Cleaning fee", "Tolls", "Parking", "Credit", "Custom"):
        assert label in APP_JS, label
    assert "cleaningFee" in body


def test_editor_prefills_the_trips_type_fee(rf):
    """APC-95: "+ Cleaning fee" pre-fills the fee of the vehicle type on the trip being
    edited, not one global number. The editor is page-wide (several trips, or none on the
    dispatch board), so each vehicle carries its fee and the line reads the draft's."""
    from apps.leads.factories import VehicleTypeFactory
    from apps.reservations.editor import editor_context

    coach = VehicleTypeFactory(name="Coach", cleaning_fee=Decimal("500"))
    sedan = VehicleTypeFactory(name="Sedan", cleaning_fee=Decimal("0"))
    trip = ReservationFactory(vehicle=coach)

    ctx = editor_context(rf.get("/"), trip.lead, [trip])

    fees = {v["id"]: v["cleaningFee"] for v in ctx["vehicles_json"]}
    assert fees[coach.pk] == 500.0
    assert fees[sedan.pk] == 0.0
    assert ctx["reservations_json"][0]["vehicle"] == coach.pk
    add_extra = APP_JS[APP_JS.index("addExtra(kind) {") :][:400]
    assert "this.draft.vehicle" in add_extra and "cleaningFee" in add_extra


def test_the_extras_block_uses_no_native_select():
    start = EDITOR.index("Extras")
    block = EDITOR[start : EDITOR.index("Subtotal", start)]
    assert "<select" not in block


def test_the_js_mirrors_round_the_rate_to_cents_like_python():
    """1100 / 6 = 183.333…; Python quantizes the rate first, so 2 h of overtime is 366.66,
    not 366.67. The mirror must do the same (review finding 7)."""
    body = APP_JS[APP_JS.index("resDiscountedRate(r) {") :][:300]
    assert "this.cents(" in body
    assert "Math.round((Number(n) || 0) * 100) / 100" in APP_JS


def test_a_blank_extra_row_is_dropped_before_the_save_posts():
    body = APP_JS[APP_JS.index("postReservation() {") :][:900]
    assert "d.extras = (d.extras || []).filter((x) => Number(x.amount) > 0);" in body


def test_editor_has_one_international_trip_box_for_the_whole_route():
    assert EDITOR.count('x-model="draft.international"') == 1
    assert "International trip" in EDITOR


def test_a_new_trip_starts_us_only():
    assert "international: false" in APP_JS


def test_stop_search_follows_the_trip_box():
    assert (
        "geocodeSearch(this.acUrl, q, null, null, undefined, !!this.draft.international)" in APP_JS
    )
    assert 'if (intl) url += "&intl=1";' in APP_JS


_INTL_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const calls = [];
const ctx = {
  calls,
  geocodeSearch: (url, q, lat, lon, signal, intl) => {
    calls.push({ q, intl });
    return Promise.resolve([{ display_name: q + (intl ? " (world)" : " (us)") }]);
  },
  rankByProximity: (rs) => rs,
  Alpine: { store: () => ({ open: false }) },
};
vm.createContext(ctx);
const ed = vm.runInContext(fs.readFileSync(0, "utf8") + `
  const ed = reservationEditor({ acUrl: "/ac/" });
  ed.draft = { international: false, stops: [{ address: "Heathrow" }, { address: "The Ritz" }] };
  ed.editorOpen = true; ed.step = 3;  // results only open a list on the Route step
  ed;
`, ctx);
ed.searchStop(0);
setTimeout(() => {
  ed.draft.international = true;
  ed.onInternationalChanged();
  setTimeout(() => process.stdout.write(JSON.stringify({ calls, open: ed.stopRow(0) })), 20);
}, 20);
"""


def test_ticking_international_reruns_the_open_stop_search_worldwide():
    """Type "Heathrow", see only US matches, tick the box: the list refreshes worldwide
    without retyping. A stop with no open list (an address already chosen) is left alone."""
    import json
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    start = APP_JS.index("function reservationEditor(")
    source = APP_JS[start : APP_JS.index("window.reservationEditor = reservationEditor;", start)]
    result = subprocess.run(
        ["node", "-e", _INTL_HARNESS], input=source, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["calls"] == [
        {"q": "Heathrow", "intl": False},
        {"q": "Heathrow", "intl": True},
    ]
    assert out["open"]["open"] is True
    assert out["open"]["list"] == [{"display_name": "Heathrow (world)"}]


# --- the route step (APC-143, option D) ----------------------------------------------


def _route_step() -> str:
    start = EDITOR.index('data-step="3"')
    return EDITOR[start : EDITOR.index('data-step="4"')]


def test_the_route_step_is_one_folding_row_per_stop():
    step = _route_step()
    assert "data-stop-row" in step
    assert 'x-show="openStop === i"' in step, "fields stay in the DOM: Tom Select, flatpickr"
    assert '@focusout="stopFocusOut(i, $event)"' in step
    assert "toggleStop(i)" in step
    assert "Address missing" in step and "stopMissing(i)" in step
    assert "stopLabel(" not in step


def test_a_middle_rows_label_is_its_type_menu_and_the_ends_are_locked():
    step = _route_step()
    assert 'aria-haspopup="menu"' in step and "toggleTypeMenu(i)" in step
    assert "ti-lock" in step
    menu = step[step.index("data-stop-type-menu") :]
    assert step.rindex('<template x-teleport="body">') < step.index("data-stop-type-menu")
    assert 'role="menuitemradio"' in menu and "setStopType(typeMenu, t)" in menu
    assert "closeTypeMenu(true)" in menu
    assert "<select" not in step.replace('include "components/searchable_select.html"', "")


def test_the_open_row_footer_moves_adds_and_removes():
    step = _route_step()
    for hook in ("moveStop(i, -1)", "moveStop(i, 1)", "insertStopAt(", "removeStop(i)"):
        assert hook in step
    assert "'Add stop before' : 'Add stop after'" in step
    assert ':data-stop-flight="i"' in step


def test_the_type_menu_sits_above_the_editor():
    css = (ROOT / "static" / "css" / "app.css").read_text()
    assert ".stop-menu" in css
    rule = css[css.index("body > .stop-menu") :]
    assert "position: fixed" in rule[: rule.index("}")]


# --- greeters in the editor (greeter add-on, Task 3) -------------------------------------


def test_the_editor_has_a_greeter_block_under_the_extras():
    start = EDITOR.index("data-greeters")
    block = EDITOR[start : EDITOR.index("Subtotal", start)]
    assert EDITOR.index("addExtra(kind)") < start
    assert "<select" not in block
    assert '{% include "reservations/_greeter_form.html"' in block
    assert "<phone-input" in GREETER_FORM
    assert "<select" not in GREETER_FORM
    assert "data-add-greeter" in block


def test_the_greeter_total_mirror_and_remove_confirm():
    assert "greeterTotal(g) {" in APP_JS
    body = APP_JS[APP_JS.index("resTotal(r) {") :][:300]
    assert "this.resGreeters(r)" in body
    remove = APP_JS[APP_JS.index("removeGreeter(i) {") :][:600]
    assert 'Alpine.store("modal").confirm' in remove
    assert "this.draft.greeters" in APP_JS


def test_the_editor_context_carries_greeters(rf):
    from apps.reservations.editor import editor_context
    from apps.reservations.factories import GreeterFactory

    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, first_name="Ana")

    ctx = editor_context(rf.get("/"), trip.lead, [trip])

    assert ctx["reservations_json"][0]["greeters"][0]["firstName"] == "Ana"


def test_the_greeter_preview_rounds_half_up_and_rows_key_on_a_uid():
    body = APP_JS[APP_JS.index("function greeterTotalOf(g) {") :][:400]
    assert "Math.floor((units + 50) / 100) / 100" in body
    assert "this.atRate" not in body
    assert ':key="g.uid"' in EDITOR
    assert "delete g.uid" in APP_JS
    assert "greeter prices" in APP_JS


# --- the order-level greeter form (final review M1, M7) ----------------------------------

MODAL = (ROOT / "templates" / "components" / "modal.html").read_text()
ORDER_GREETERS = (ROOT / "templates" / "reservations" / "_order_greeters.html").read_text()

_ZONE_HARNESS = r"""
let src = "";
process.stdin.on("data", (d) => (src += d));
process.stdin.on("end", () => {
  const exported = "; return { greeterZoneOf, greeterZoneLabel };";
  const { greeterZoneOf, greeterZoneLabel } = new Function(src + exported)();
  const zones = { "2026-06-02": "America/New_York", "2026-06-05": "America/Los_Angeles" };
  const ny = "America/New_York";
  const add = (day) => ({ serviceDate: day, timezone: "", zones, fallbackZone: ny });
  const edit = { serviceDate: "2026-06-05", timezone: "America/Chicago", zones, fallbackZone: ny };
  process.stdout.write(JSON.stringify({
    la: [greeterZoneOf(add("2026-06-05")), greeterZoneLabel(add("2026-06-05"))],
    other: [greeterZoneOf(add("2026-06-09")), greeterZoneLabel(add("2026-01-09"))],
    edit: [greeterZoneOf(edit), greeterZoneLabel(edit)],
    none: greeterZoneLabel({ serviceDate: "", timezone: "", zones: {}, fallbackZone: "" }),
  }));
});
"""


def test_the_greeter_form_names_the_zone_it_meets_in():
    """Edit: the greeter's own stored zone. Add: the live trip's on the chosen day, else the
    order's first; as the abbreviation on that day (EDT in June, EST in January)."""
    import json
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    start = APP_JS.index("function greeterZoneOf(")
    source = APP_JS[start : APP_JS.index("function greeterForm(", start)]
    result = subprocess.run(
        ["node", "-e", _ZONE_HARNESS], input=source, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "la": ["America/Los_Angeles", "PDT"],
        "other": ["America/New_York", "EST"],
        "edit": ["America/Chicago", "CDT"],
        "none": "",
    }


def test_the_time_label_reads_the_zone_from_the_form_not_the_page():
    when = GREETER_FORM[GREETER_FORM.index("data-greeter-when") :]
    assert "zone_label" not in GREETER_FORM
    assert "greeterZoneLabel(g)" in when[: when.index("data-flatpickr-time")]
    assert "greeter_zone" not in ORDER_GREETERS


def test_the_add_form_seeds_its_zone_choices_and_the_edit_form_its_own_zone():
    body = APP_JS[APP_JS.index("function orderGreeters(cfg) {") :]
    seed = body[: body.index("form(item, error, kept)")]
    assert "zones: cfg.defaults.zones" in seed and "fallbackZone: cfg.defaults.timezone" in seed
    assert "timezone: item.timezone" in seed


def test_the_greeter_form_spans_the_modal_and_its_date_and_time_stack_on_a_phone():
    """At 375 px the form sat behind the modal's icon gutter and the date was clipped."""
    form = APP_JS[APP_JS.index("form(item, error, kept) {") :][:900]
    assert "block: true" in form and "wide: true" in form
    assert "$store.modal.block" in MODAL and "$store.modal.wide" in MODAL
    when = GREETER_FORM[GREETER_FORM.index("data-greeter-when") - 60 :][:200]
    assert "grid-cols-1 sm:grid-cols-2" in when


def test_the_modal_renders_its_html_once_whichever_way_it_is_laid_out():
    """Two x-html copies would put two greeter forms in the page; the save reads one."""
    assert MODAL.count("x-html=") == 2
    assert "$store.modal.block ? '' : $store.modal.html" in MODAL
    assert "$store.modal.block ? $store.modal.html : ''" in MODAL


def test_the_order_page_offers_each_days_zone_to_the_add_form(client):
    import json
    from datetime import date, time

    from apps.reservations.greeter_views import order_greeter_context

    lead = LeadFactory(status=Lead.Status.BOOKED)
    days = ((date(2026, 6, 5), "America/Los_Angeles"), (date(2026, 6, 2), "America/New_York"))
    for day, zone in days:
        ReservationFactory(lead=lead, pickup_date=day, pickup_time=time(9, 0), pickup_timezone=zone)
    ReservationFactory(
        lead=lead,
        pickup_date=date(2026, 6, 7),
        pickup_time=time(9, 0),
        pickup_timezone="America/Denver",
        trip_status="cancelled",
    )

    context = order_greeter_context(lead, UserFactory(role=User.Role.OWNER_ADMIN))

    defaults = json.loads(context["greeter_defaults_json"])
    assert defaults["timezone"] == "America/New_York"
    assert defaults["zones"] == {
        "2026-06-02": "America/New_York",
        "2026-06-05": "America/Los_Angeles",
    }


def test_on_a_phone_the_vendor_picker_takes_its_own_row():
    """Vendor names truncated beside the pay box at 375 px; the pay box wraps below."""
    row = GREETER_FORM[GREETER_FORM.index("data-greeter-pay-row") :][:300]
    assert "basis-full sm:basis-0" in row
