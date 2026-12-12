"""Contract for the reservation editor's date/time controls.

The customer-facing booking widget picks dates and times with flatpickr, themed in
`static/css/app.css`. The portal editor used native `<input type=date|time>`, which
renders OS chrome (`mm/dd/yyyy`, `--:-- --`) and ignores the theme. These tests pin
the editor to the same picker, and the two shells to the same flatpickr build, so
the portal can't drift back to native controls or to a different version.
"""

import re
from decimal import Decimal
from pathlib import Path

import pytest
from django.urls import reverse

from apps.leads.factories import LeadFactory

ROOT = Path(__file__).resolve().parents[3]
TEMPLATES = ROOT / "templates"
EDITOR = TEMPLATES / "leads" / "_reservation_editor.html"

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent(django_user_model):
    return django_user_model.objects.create_user(username="agent", password="pw")


def test_both_shells_load_the_same_flatpickr_build():
    portal = (TEMPLATES / "base.html").read_text()
    public = (TEMPLATES / "public" / "base_public.html").read_text()
    version = "flatpickr@4.6.13"
    assert version in public, "the public shell is the reference — update this test if it moves"
    assert version in portal, "the portal shell must load the same flatpickr as the public site"
    assert "flatpickr.min.css" in portal and "flatpickr.min.js" in portal


def test_portal_shell_serves_flatpickr_to_authenticated_pages(client, agent):
    client.force_login(agent)
    html = client.get(reverse("dashboard")).content.decode()
    assert "flatpickr.min.js" in html


def test_editor_has_no_native_date_or_time_inputs():
    src = EDITOR.read_text()
    assert 'type="date"' not in src
    assert 'type="time"' not in src


def test_escape_inside_a_picker_leaves_the_editor_open():
    """flatpickr's Escape closes its calendar; the modal must not also take it."""
    assert "fpJustClosed()" in EDITOR.read_text()


def test_editor_overlay_fully_hides_when_closed():
    """One x-show on the container and no transitions.

    With x-show on the children (or x-transition anywhere) Alpine never applies
    `display: none` to the full-screen container, so after closing the editor its
    invisible backdrop swallows the next click anywhere on the page.
    """
    comments = r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}"
    markup = re.sub(comments, "", EDITOR.read_text(), flags=re.S)
    assert markup.count('x-show="editorOpen"') == 1
    assert "x-transition" not in markup


def test_editor_pickers_use_the_shared_flatpickr_hooks(client, agent):
    lead = LeadFactory()
    client.force_login(agent)
    html = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "data-flatpickr" in html
    assert "data-flatpickr-time" in html


# --- the stepped walk-through (order-style booking, task 6) ---------------------------

APP_JS = ROOT / "static" / "js" / "app.js"
STEP_LABELS = ("Type", "When &amp; who", "Route", "Price")


def _editor_html(client, agent) -> str:
    """The rendered editor alone, cut from the quote workspace that includes it."""
    client.force_login(agent)
    html = client.get(reverse("lead_detail", args=[LeadFactory().pk])).content.decode()
    start = html.index('<div x-data="reservationEditor(')
    return html[start : html.index("<!-- /reservation editor -->", start)]


def test_editor_has_four_step_sections(client, agent):
    editor = _editor_html(client, agent)
    for n in range(1, 5):
        assert editor.count(f'data-step="{n}"') == 1, n
        assert f'x-show="step === {n}"' in editor, n


def test_editor_stepper_labels(client, agent):
    editor = _editor_html(client, agent)
    nav = editor[editor.index('aria-label="Trip steps"') :]
    nav = nav[: nav.index("</nav>")]
    positions = [nav.index(f">{label}<") for label in STEP_LABELS]
    assert positions == sorted(positions), "the stepper reads Type, When & who, Route, Price"
    for n in range(1, 5):
        assert f'@click="goTo({n})"' in nav, n


def test_stepper_labels_match_the_components_steps():
    source = APP_JS.read_text()
    for n, label in enumerate(STEP_LABELS, start=1):
        assert f'{{ n: {n}, label: "{label.replace("&amp;", "&")}" }}' in source


def test_editor_keeps_one_outer_x_show_and_no_transition(client, agent):
    editor = _editor_html(client, agent)
    assert editor.count('x-show="editorOpen"') == 1
    assert "x-transition" not in editor


def test_editor_keeps_existing_field_ids(client, agent):
    editor = _editor_html(client, agent)
    for field_id in ("f-res-service", "f-res-vehicle", "f-res-airline"):
        assert f'id="{field_id}"' in editor, field_id
    for model in (
        'x-model="draft.date"',
        'x-model="draft.time"',
        'x-model="draft.dropoffDate"',
        'x-model="draft.dropoffTime"',
        'x-model.number="draft.pax"',
        'x-model.number="draft.quantity"',
        'x-model.number="draft.rate"',
        'x-model.number="draft.hours"',
        'x-model.number="draft.minHours"',
        'x-model.number="draft.gratuityPct"',
        'x-model.number="draft.overtimeHours"',
        'x-model="draft.international"',
        'x-model="s.address"',
    ):
        assert model in editor, model


def test_a_new_trip_saves_only_from_the_last_step(client, agent):
    editor = _editor_html(client, agent)
    assert (
        'x-show="isNew &amp;&amp; step &lt; 4"' in editor or 'x-show="isNew && step < 4"' in editor
    )
    assert "next()" in editor
    assert "Save trip" in editor
    assert "Add to quote" not in editor


def test_escape_on_the_shared_modal_leaves_the_editor_open():
    """The stop prompt is a shared modal over the editor: Escape dismisses it, not the trip."""
    src = EDITOR.read_text()
    handler = src[src.index("@keydown.escape.window=") :][:120]
    assert "$store.modal.open" in handler


def test_stop_prompt_copy_is_in_app_js():
    source = APP_JS.read_text()
    assert "Transfers allow one extra stop. Switch this trip to Hourly?" in source
    assert "Remove extra stops first: a transfer allows one." in source
    assert "Switch to Hourly" in source


# The component's behaviour, run in node against the real source.
_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const calls = { confirm: [], alert: [], toast: [], reload: 0 };
let nextResponse = { ok: true, status: 200, text: "" };
const ctx = {
  calls,
  JSON, Math, Number, String, Date, Promise, Object, Array, isNaN, setTimeout, clearTimeout,
  window: {
    location: { reload: () => { calls.reload += 1; } },
    dispatchEvent: () => {},
  },
  document: { getElementById: () => null },
  getCookie: () => "token",
  localDate: (d) => d.toISOString().slice(0, 10),
  staffClock: (t) => t,
  fetch: (url, init) => {
    calls.posted = init && init.body ? JSON.parse(init.body) : null;
    return Promise.resolve({
    ok: nextResponse.ok, status: nextResponse.status, redirected: false,
    text: () => Promise.resolve(nextResponse.text),
  }); },
  Alpine: { store: (name) => ({
    confirm: (o) => calls.confirm.push(o),
    alert: (o) => calls.alert.push(o),
    push: (o) => calls.toast.push(o),
  }) },
};
vm.createContext(ctx);
const make = vm.runInContext(fs.readFileSync(0, "utf8") + `
  (opts) => {
    const ed = reservationEditor(Object.assign({ saveUrl: "/save/" }, opts));
    ed.$nextTick = (f) => f();
    ed.init();
    return ed;
  };
`, ctx);
const stop = (address) => ({ address, note: "", name: "", time: "", airport: "" });
const out = {};
const scenario = process.argv[1];
(async () => {
  SCENARIO
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stderr.write(String(e.stack)); process.exit(1); });
"""


def _run(scenario: str, helpers: tuple[str, ...] = ()) -> dict:
    """Run `scenario` against the real reservationEditor, plus any named top-level
    functions from app.js it needs (`helpers`), e.g. the shared formatAddressLine."""
    import json
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    source = APP_JS.read_text()
    start = source.index("function reservationEditor(")
    body = source[start : source.index("window.reservationEditor = reservationEditor;", start)]
    for name in helpers:
        at = source.index(f"function {name}(")
        body += "\n" + source[at : source.index(f"window.{name} = {name};", at)]
    result = subprocess.run(
        ["node", "-e", _HARNESS.replace("SCENARIO", scenario)],
        input=body,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# Someone named, so leaving "When & who" doesn't stop to ask (A8) in tests about other things.
_NAMED = [{"name": "Ann", "mobile": "", "lead": False}]


def _trip(**over) -> str:
    import json

    trip = {
        "id": 7,
        "tripType": "transfer",
        "date": "2027-01-10",
        "time": "09:00",
        "vehicle": 3,
        "pax": 2,
        "quantity": 1,
        "rate": 100,
        "hours": "",
        "minHours": 1,
        "extras": [],
        "passengerList": [],
        "stops": [{"address": "A"}, {"address": "B"}],
    }
    trip.update(over)
    return json.dumps(trip)


def test_stop_times_and_the_drop_off_read_the_24_hour_staff_clock():
    """The editor is a staff screen: the times beside Pickup / Drop-off and the derived
    drop-off read `00:15` / `17:35`, never AM/PM (owner feedback, 2026-12-04)."""
    out = _run(
        """
      const ed = make({ vehicles: [] });
      ed.newReservation();
      ed.draft.time = "0:15"; ed.draft.dropoffTime = "17:35"; ed.draft.dropoffDate = "2027-01-10";
      out.pickup = ed.stopTime(0, 3); out.middle = ed.stopTime(1, 3);
      out.dropoff = ed.stopTime(2, 3);
      out.label = ed.dropoffLabel();
      ed.draft.time = "12:00"; out.noon = ed.stopTime(0, 2);
      ed.draft.time = "00:00"; out.midnight = ed.stopTime(0, 2);
      ed.draft.time = "nope"; out.bad = ed.stopTime(0, 2);
    """,
        helpers=("staffClock",),
    )
    assert out["pickup"] == "00:15"
    assert out["middle"] == ""
    assert out["dropoff"] == "17:35"
    assert out["label"].endswith(" · 17:35")
    assert out["noon"] == "12:00"
    assert out["midnight"] == "00:00"
    assert out["bad"] == ""


def test_a_new_trip_walks_from_the_first_step_and_next_checks_each_step():
    out = _run("""
      const ed = make({ vehicles: [] });
      ed.newReservation();
      out.isNew = ed.isNew; out.opened = ed.step;
      out.steps = ed.steps.map((s) => s.label);
      ed.next(); out.afterType = ed.step;
      ed.next(); out.blockedOn = [ed.step, ed.invalidField];
      ed.draft.date = "2027-01-10"; ed.next(); out.thenTime = ed.invalidField;
      ed.draft.time = "09:00"; ed.next(); out.thenVehicle = ed.invalidField;
      ed.draft.passengerList.push({ name: "Ann", mobile: "", lead: false });  // A8 stays quiet
      ed.draft.vehicle = 3; ed.next(); out.route = ed.step;
      ed.next(); out.routeBlocked = [ed.step, ed.invalidField];
      ed.draft.stops[0].address = "Dulles"; ed.next(); out.thenDropoff = ed.invalidField;
      ed.draft.stops[1].address = "The Hay-Adams"; ed.next(); out.price = ed.step;
      out.valid = [1, 2, 3, 4].map((n) => ed.stepValid(n));
      ed.goTo(1); out.back = ed.step;
      ed.draft.date = ""; ed.goTo(4); out.jumpBlocked = [ed.step, ed.invalidField];
    """)
    assert out["isNew"] is True
    assert out["opened"] == 1
    assert out["steps"] == ["Type", "When & who", "Route", "Price"]
    assert out["afterType"] == 2
    assert out["blockedOn"] == [2, "date"]
    assert out["thenTime"] == "time"
    assert out["thenVehicle"] == "vehicle"
    assert out["route"] == 3
    assert out["routeBlocked"] == [3, "pickup"]
    assert out["thenDropoff"] == "dropoff"
    assert out["price"] == 4
    assert out["valid"] == [True, True, True, True]
    assert out["back"] == 1
    assert out["jumpBlocked"] == [2, "date"]


def test_an_existing_trip_opens_on_when_and_who_with_every_step_open():
    out = _run(f"""
      const ed = make({{ reservations: [{_trip(date="", time="", passengerList=_NAMED)}] }});
      ed.editReservation(7);
      out.isNew = ed.isNew; out.opened = ed.step;
      out.reachable = [1, 2, 3, 4].map((n) => ed.stepReachable(n));
      ed.goTo(4); out.jumped = ed.step;
      ed.editReservation(7, null, 4); out.priceFirst = ed.step;
      ed.newReservation(); out.fresh = [ed.step, ed.isNew];
    """)
    assert out["isNew"] is False
    assert out["opened"] == 2
    assert out["reachable"] == [True, True, True, True]
    assert out["jumped"] == 4, "an existing trip moves freely, even with no time set"
    assert out["priceFirst"] == 4
    assert out["fresh"] == [1, True]


def test_a_second_extra_stop_on_a_transfer_asks_to_switch_to_hourly():
    out = _run("""
      const ed = make({ vehicles: [{ id: 3, rate: 100, hourlyMin: 4, transferMin: 1 }] });
      ed.newReservation();
      ed.addStop(); out.first = [ed.draft.stops.length, calls.confirm.length];
      ed.addStop(); out.second = [ed.draft.stops.length, calls.confirm.length];
      const ask = calls.confirm[0];
      out.ask = { title: ask.title, message: ask.message, variant: ask.variant,
                  confirmText: ask.confirmText };
      ask.onConfirm();
      out.confirmed = [ed.draft.tripType, ed.draft.stops.length, ed.draft.minHours];
      ed.addStop(); out.hourlyAdds = [ed.draft.stops.length, calls.confirm.length];
    """)
    assert out["first"] == [3, 0]
    assert out["second"] == [3, 1], "nothing is added until the prompt is answered"
    assert out["ask"] == {
        "title": "Switch to Hourly?",
        "message": "Transfers allow one extra stop. Switch this trip to Hourly?",
        "variant": "gold",
        "confirmText": "Switch to Hourly",
    }
    assert out["confirmed"] == ["hourly", 4, 4], "the switch reprices like the Hourly tile"
    assert out["hourlyAdds"] == [5, 1]


def test_the_transfer_tile_refuses_a_trip_with_two_extra_stops():
    out = _run(f"""
      const ed = make({{ reservations: [
        {_trip(id=7, tripType="hourly", stops=[{"address": a} for a in "ABCD"])},
        {_trip(id=8, tripType="transfer", stops=[{"address": a} for a in "ABCD"])},
      ] }});
      ed.editReservation(7);
      ed.setDraftType("transfer");
      out.hourly = [ed.draft.tripType, calls.alert.map((a) => a.message)];
      ed.editReservation(8);
      ed.setDraftType("hourly"); ed.setDraftType("transfer");
      out.grandfathered = [ed.draft.tripType, calls.alert.length];
      ed.setDraftType("hourly"); ed.addStop(); ed.setDraftType("transfer");
      out.grownPastIt = [ed.draft.tripType, calls.alert.length];
    """)
    assert out["hourly"] == ["hourly", ["Remove extra stops first: a transfer allows one."]]
    assert out["grandfathered"] == ["transfer", 1], "a saved transfer keeps its stops"
    assert out["grownPastIt"] == ["hourly", 2]


def test_a_grandfathered_transfer_is_not_nagged_until_a_stop_is_added():
    out = _run(f"""
      const ed = make({{ reservations: [
        {_trip(id=8, tripType="transfer", stops=[{"address": a} for a in "ABCD"])},
      ] }});
      ed.editReservation(8);
      ed.goTo(3); ed.goTo(4); ed.goTo(2);
      out.quiet = [calls.confirm.length, calls.alert.length, ed.step];
      ed.addStop();
      out.adding = [calls.confirm.length, ed.draft.stops.length];
    """)
    assert out["quiet"] == [0, 0, 2]
    assert out["adding"] == [1, 4]


def test_a_refused_stop_rule_save_goes_to_the_route_step():
    out = _run(f"""
      const ed = make({{ reservations: [{_trip(passengerList=_NAMED)}] }});
      ed.editReservation(7);
      ed.goTo(4);
      nextResponse = {{ ok: false, status: 400,
        text: "Transfers allow one extra stop. Switch the trip to Hourly to add more." }};
      out.saved = await ed.postReservation();
      out.step = ed.step;
      ed.goTo(4);
      nextResponse = {{ ok: false, status: 400,
        text: "Remove extra stops first: a transfer allows one." }};
      await ed.postReservation(); out.again = ed.step;
      ed.goTo(4);
      nextResponse = {{ ok: false, status: 400, text: "drop-off must be after pickup" }};
      await ed.postReservation(); out.schedule = ed.step;
      ed.goTo(4);
      nextResponse = {{ ok: false, status: 400, text: "This trip is locked" }};
      await ed.postReservation(); out.unknown = ed.step;
      out.toasts = calls.toast.map((t) => t.message);
    """)
    assert out["saved"] is False
    assert out["step"] == 3
    assert out["again"] == 3
    assert out["schedule"] == 2
    assert out["unknown"] == 4, "a message no step owns leaves the agent where they are"
    assert (
        out["toasts"][0] == "Transfers allow one extra stop. Switch the trip to Hourly to add more."
    )


# --- browser-pass fixes (I-1, I-2, M-1, M-9) -----------------------------------------------

_VOID = {"input", "img", "br", "hr", "meta", "link", "source", "col", "area", "wbr"}


def _ancestry(html: str) -> dict[str, tuple[dict[str, str], list[dict[str, str]]]]:
    """For each element marked `data-editor-part`, its attributes and its ancestors' (outer
    first). Enough of a DOM to ask what sits inside what."""
    from html.parser import HTMLParser

    found: dict[str, tuple[dict[str, str], list[dict[str, str]]]] = {}

    class Tree(HTMLParser):
        stack: list[dict[str, str]] = []

        def handle_starttag(self, tag, attrs):
            node = {k: v or "" for k, v in attrs}
            if "data-editor-part" in node:
                found[node["data-editor-part"]] = (node, list(self.stack))
            if tag not in _VOID:
                self.stack.append(node)

        def handle_startendtag(self, tag, attrs):
            node = {k: v or "" for k, v in attrs}
            if "data-editor-part" in node:
                found[node["data-editor-part"]] = (node, list(self.stack))

        def handle_endtag(self, tag):
            if tag not in _VOID and self.stack:
                self.stack.pop()

    Tree().feed(html)
    return found


def test_the_panel_fits_its_content_with_the_footer_pinned(client, agent):
    """Feedback A1: a fixed 44rem panel left the short Type step mostly empty. The panel
    now fits its content on sm+ (with a modest floor), capped at 94vh; past that the step
    body scrolls and the footer stays on the panel's bottom edge, outside the body."""
    parts = _ancestry(_editor_html(client, agent))
    panel, _ = parts["panel"]
    body, body_parents = parts["body"]
    footer, footer_parents = parts["footer"]
    panel_classes = panel["class"].split()
    assert not any(c.startswith(("h-", "sm:h-")) for c in panel_classes), panel["class"]
    assert {"max-h-[94vh]", "sm:min-h-96", "flex", "flex-col"} <= set(panel_classes)
    assert {"flex-1", "min-h-0", "overflow-y-auto"} <= set(body["class"].split())
    assert body.get("x-ref") == "stepBody"
    assert "shrink-0" in footer["class"].split()
    assert body not in footer_parents, "the footer is outside the scrolling step body"
    assert panel in footer_parents and panel in body_parents


def test_every_step_lives_inside_the_step_body(client, agent):
    editor = _editor_html(client, agent)
    body_at = editor.index('data-editor-part="body"')
    footer_at = editor.index('data-editor-part="footer"')
    for n in range(1, 5):
        assert body_at < editor.index(f'data-step="{n}"') < footer_at, n


def test_the_service_dropdown_escapes_the_scrolling_body(client, agent):
    """I-2, now without a tall panel: the Service list opens on <body>, so the step body's
    overflow can't clip it, and nothing needs a height floor to make room for it."""
    editor = _editor_html(client, agent)
    body, _ = _ancestry(editor)["body"]
    assert "min-h-96" not in body["class"].split()
    select = editor[editor.rindex("<select", 0, editor.index('id="f-res-service"')) :]
    select = select.split(">", 1)[0]
    assert "data-dropdown-body" in select
    css = (ROOT / "static" / "css" / "app.css").read_text()
    rule = re.search(r"body > \.ts-dropdown\s*\{([^}]*)\}", css)
    assert rule, "a dropdown moved to <body> needs its own rule"
    z = int(re.search(r"z-index:\s*(\d+)", rule.group(1)).group(1))
    assert 58 < z < 70, "above the editor (z-58), below the toasts (z-70)"
    assert "min-width: 0" in rule.group(1), "not 100% of the page wide"
    assert "max-width: none" in rule.group(1), "as wide as its control, not capped at 17rem"


def test_init_tom_selects_moves_a_flagged_dropdown_to_the_body():
    import json
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    source = APP_JS.read_text()
    start = source.index("function initTomSelects(")
    fn = source[start : source.index('document.addEventListener("DOMContentLoaded"', start)]
    script = """
      const made = [];
      global.TomSelect = function (el, options) { made.push(options); el.tomselect = {}; };
      const el = (dataset) => ({ dataset, hasAttribute: () => false });
      const root = { querySelectorAll: () => [el({ search: "off", dropdownBody: "" }), el({})] };
      eval(require("fs").readFileSync(0, "utf8"));
      initTomSelects(root);
      process.stdout.write(JSON.stringify(made.map((o) => o.dropdownParent || null)));
    """
    result = subprocess.run(
        ["node", "-e", script], input=fn, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["body", None]


def test_the_stepper_never_scrolls_vertically(client, agent):
    """M-1: overflow-x:auto forces overflow-y to auto, which drew a sliver of scrollbar."""
    nav, _ = _ancestry(_editor_html(client, agent))["stepper"]
    assert {"overflow-x-auto", "overflow-y-hidden"} <= set(nav["class"].split())


def test_trip_type_tiles_take_the_gold_focus_ring():
    """M-9: the tiles showed the browser's blue outline when focus came back to them."""
    src = EDITOR.read_text()
    for kind in ("transfer", "hourly"):
        tile = src[src.index(f"@click=\"setDraftType('{kind}')\"") :].split(">", 1)[0]
        for cls in ("outline-none", "ring-2", "ring-gold"):
            assert f"focus-visible:{cls}" in tile, (kind, cls)


def test_backdrop_and_escape_go_through_the_discard_guard():
    src = EDITOR.read_text()
    handler = src[src.index("@keydown.escape.window=") :].split('">', 1)[0]
    assert "dismissEditor()" in handler and "$store.modal.open" in handler
    backdrop = src[src.index('class="absolute inset-0 bg-charcoal/55') :].split(">", 1)[0]
    assert '@click="dismissEditor()"' in backdrop


def test_dismissing_a_dirty_new_trip_asks_first():
    out = _run("""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const ed = make({ vehicles: [{ id: 3, rate: 100, hourlyMin: 4, transferMin: 1 }] });

      ed.newReservation();
      ed.dismissEditor(); await tick();
      out.untouched = [ed.editorOpen, calls.confirm.length];

      ed.newReservation();
      ed.draft.stops[0].address = "Dulles";
      ed.dismissEditor(); await tick();
      out.dirty = [ed.editorOpen, calls.confirm.length];
      const ask = calls.confirm[0];
      out.ask = { title: ask.title, variant: ask.variant, confirmText: ask.confirmText };
      if (ask.onCancel) ask.onCancel();
      out.cancelled = ed.editorOpen;
      ed.dismissEditor(); await tick();
      calls.confirm[1].onConfirm();
      out.discarded = ed.editorOpen;
      ed.dismissEditor(); await tick();
      out.closedStaysQuiet = calls.confirm.length;

      ed.newReservation();
      out.fresh = ed.draft.stops[0].address;
      ed.setDraftType("hourly");
      ed.dismissEditor(); await tick();
      out.typeChanged = [ed.editorOpen, calls.confirm.length];
      calls.confirm[2].onConfirm();
    """)
    assert out["untouched"] == [False, 0], "an untouched new trip closes as before"
    assert out["dirty"] == [True, 1]
    assert out["ask"] == {
        "title": "Discard this trip?",
        "variant": "danger",
        "confirmText": "Discard",
    }
    assert out["cancelled"] is True
    assert out["discarded"] is False
    assert out["closedStaysQuiet"] == 2, "an Escape elsewhere on the page asks nothing"
    assert out["fresh"] == ""
    assert out["typeChanged"] == [True, 3]


def test_an_existing_trip_and_a_save_close_without_asking():
    out = _run(f"""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const ed = make({{ reservations: [{_trip()}] }});
      ed.editReservation(7);
      ed.dismissEditor(); await tick();
      out.viewed = [ed.editorOpen, calls.confirm.length];

      ed.editReservation(7);
      ed.draft.pax = 9;
      ed.dismissEditor(); await tick();
      out.edited = [ed.editorOpen, calls.confirm.length];

      ed.newReservation();
      ed.draft.stops[0].address = "Dulles";
      await ed._save(true);
      out.afterSave = [ed.editorOpen, calls.confirm.length, calls.reload];
    """)
    assert out["viewed"] == [False, 0]
    assert out["edited"] == [False, 0], "an existing trip closes as before"
    assert out["afterSave"] == [False, 0, 1], "Save trip closes without the discard prompt"


# --- N-1: the header X goes through the discard guard; Cancel and Save stay direct -------


def _header_x_click() -> str:
    """The header X button's own @click expression, read from the template."""
    src = EDITOR.read_text()
    button = src[: src.index('<i class="ti ti-x text-xl">')]
    button = button[button.rindex("<button") :]
    return re.search(r'@click="([^"]*)"', button).group(1)


def test_the_header_x_calls_the_discard_guard(client, agent):
    editor = _editor_html(client, agent)
    x = editor[: editor.index('<i class="ti ti-x text-xl">')]
    x = x[x.rindex("<button") :]
    assert '@click="dismissEditor()"' in x
    footer = editor[editor.index('data-editor-part="footer"') :]
    cancel = footer[: footer.index(">Cancel<")]
    assert '@click="closeEditor()"' in cancel[cancel.rindex("<button") :], "Cancel stays direct"


def test_the_header_x_asks_only_for_a_dirty_new_trip():
    import json

    click = json.dumps(_header_x_click())
    out = _run(f"""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const pressX = (ed) => new Function("ed", "with (ed) {{ " + {click} + " }}")(ed);
      const ed = make({{
        vehicles: [{{ id: 3, rate: 100, hourlyMin: 4, transferMin: 1 }}],
        reservations: [{_trip()}],
      }});

      ed.newReservation();
      ed.draft.stops[0].address = "Dulles";
      pressX(ed); await tick();
      out.dirty = [ed.editorOpen, calls.confirm.length];
      out.title = calls.confirm.length ? calls.confirm[0].title : "";

      ed.newReservation();
      pressX(ed); await tick();
      out.untouched = [ed.editorOpen, calls.confirm.length];

      ed.editReservation(7);
      ed.draft.pax = 9;
      pressX(ed); await tick();
      out.existing = [ed.editorOpen, calls.confirm.length];
    """)
    assert out["dirty"] == [True, 1], "X on a dirty new trip asks before discarding"
    assert out["title"] == "Discard this trip?"
    assert out["untouched"] == [False, 1], "an untouched new trip closes at once"
    assert out["existing"] == [False, 1], "an existing trip closes at once"


# --- feedback wave A: lead toggle, place names, flight warnings ----------------------------


def _lead_toggle_attrs() -> dict[str, str]:
    """The lead toggle's bound attributes, read from the template."""
    src = EDITOR.read_text()
    at = src.index("data-lead-toggle")
    button = src[src.rindex("<button", 0, at) :].split(">", 1)[0]
    return dict(re.findall(r'(:[\w-]+|@click)="([^"]*)"', button))


def test_the_lead_toggle_is_one_icon_button_with_its_states():
    src = EDITOR.read_text()
    at = src.index("data-lead-toggle")
    button = src[src.rindex("<button", 0, at) :].split("</button>", 1)[0]
    assert "ti ti-check" in button
    for cls in ("focus-visible:ring-gold", "disabled:cursor-not-allowed", "disabled:opacity-40"):
        assert cls in button, cls
    assert "bg-gold" in button and "ring-line" in button, "gold filled / grey outline"
    assert ">Make lead<" not in src and "Needs mobile" not in src and ">Lead</button>" not in src
    assert src.count("data-lead-toggle") == 1


def test_the_lead_toggle_marks_one_lead_and_needs_a_mobile():
    import json

    attrs = json.dumps(_lead_toggle_attrs())
    passengers = [
        {"name": "Ann", "mobile": "202-555-0100", "lead": False},
        {"name": "Bob", "mobile": "202-555-0101", "lead": False},
        {"name": "Cy", "mobile": "", "lead": False},
    ]
    out = _run(f"""
      const attrs = {attrs};
      const ev = (ed, p, expr) =>
        new Function("ed", "p", "with (ed) {{ return (" + expr + "); }}")(ed, p);
      const read = (ed, p) => ({{
        title: ev(ed, p, attrs[":title"]),
        label: ev(ed, p, attrs[":aria-label"]),
        pressed: ev(ed, p, attrs[":aria-pressed"]),
        disabled: ev(ed, p, attrs[":disabled"]),
      }});
      const click = (ed, p) => {{ if (!read(ed, p).disabled) ev(ed, p, attrs["@click"]); }};
      const ed = make({{ reservations: [{_trip(passengerList=passengers)}] }});
      ed.editReservation(7);
      const [a, b, c] = ed.draft.passengerList;
      out.before = [read(ed, a), read(ed, c)];
      click(ed, a); out.first = ed.draft.passengerList.map((x) => x.lead);
      out.lead = read(ed, a);
      click(ed, b); out.moved = ed.draft.passengerList.map((x) => x.lead);
      click(ed, b); out.unmarked = ed.draft.passengerList.map((x) => x.lead);
      click(ed, c); out.noMobile = ed.draft.passengerList.map((x) => x.lead);
    """)
    assert out["before"] == [
        {
            "title": "Make lead passenger",
            "label": "Lead passenger",
            "pressed": "false",
            "disabled": False,
        },
        {
            "title": "Add a mobile to make this passenger the lead",
            "label": "Add a mobile to make this passenger the lead",
            "pressed": "false",
            "disabled": True,
        },
    ]
    assert out["first"] == [True, False, False]
    assert out["lead"] == {
        "title": "Lead passenger: click to unmark",
        "label": "Lead passenger",
        "pressed": "true",
        "disabled": False,
    }
    assert out["moved"] == [False, True, False], "still at most one lead"
    assert out["unmarked"] == [False, False, False]
    assert out["noMobile"] == [False, False, False]


def test_picking_a_place_fills_the_name_without_clobbering_what_staff_typed():
    out = _run(
        """
      const ed = make({ vehicles: [] });
      ed.newReservation();
      const pick = (i, r) => {
        ed._stopResults[i] = { open: true, list: [r], active: 0 };
        ed.chooseStop(i, 0);
        const s = ed.draft.stops[i];
        return [s.name, s.address];
      };
      const hayAdams = { landmark_name: "The Hay-Adams", line1: "800 16th Street Northwest",
        city: "Washington", state: "DC", postal: "20006", latitude: "38.9", longitude: "-77.0" };
      out.poi = pick(0, hayAdams);
      out.poiNoStreet = pick(0, { landmark_name: "Lincoln Memorial", line1: "",
        city: "Washington", state: "DC", postal: "20002" });
      ed.draft.stops[0].name = "Smith wedding";
      out.typed = pick(0, { landmark_name: "The Willard",
        line1: "1401 Pennsylvania Avenue Northwest", city: "Washington", state: "DC",
        postal: "20004" });
      ed.draft.stops[0].name = "";
      out.cleared = pick(0, hayAdams);
      const dulles = { is_airport: true, airport_id: 9, airport_code: "IAD",
        has_scheduled_service: true, landmark_name: "Washington Dulles International Airport",
        line1: "", city: "Dulles", state: "VA", postal: "" };
      out.airport = pick(1, dulles);
      out.airportStreet = pick(1, { ...dulles, line1: "1 Saarinen Circle", postal: "20152" });
      ed.draft.stops[1].name = "Meet at door 4";
      out.airportTyped = pick(1, dulles);
      ed.draft.stops[1].name = "Home";
      out.street = pick(1, { landmark_name: "", line1: "42748 Big Spruce Square",
        city: "Leesburg", state: "VA", postal: "20176" });
      out.shared = ctx.formatAddressLine(hayAdams);
      ed.draft.stops[1].name = "";
      out.otherStop = pick(1, hayAdams);
      ctx.fetch = (url, opts) => {
        out.posted = JSON.parse(opts.body).stops.map((s) => Object.keys(s).includes("autoName"));
        return Promise.resolve({ ok: true, status: 200, redirected: false });
      };
      await ed.postReservation();
    """,
        helpers=("formatAddressLine",),
    )
    assert out["poi"] == ["The Hay-Adams", "800 16th Street Northwest, Washington, DC 20006"]
    assert out["poiNoStreet"] == [
        "Lincoln Memorial",
        "Lincoln Memorial, Washington, DC 20002",
    ], "no street on the result: the address line stays as it was"
    assert out["typed"] == [
        "Smith wedding",
        "1401 Pennsylvania Avenue Northwest, Washington, DC 20004",
    ]
    assert out["cleared"][0] == "The Hay-Adams"
    assert out["airport"] == [
        "IAD - Washington Dulles International Airport",
        "Washington Dulles International Airport, Dulles, VA",
    ], "no street on file: the address keeps the airport's name, never a bare city"
    assert out["airportStreet"] == [
        "IAD - Washington Dulles International Airport",
        "1 Saarinen Circle, Dulles, VA 20152",
    ]
    assert out["airportTyped"] == [
        "Meet at door 4",
        "Washington Dulles International Airport, Dulles, VA",
    ], "a kept typed name: the address keeps the airport's name"
    assert out["street"] == ["Home", "42748 Big Spruce Square, Leesburg, VA 20176"]
    assert out["shared"] == "The Hay-Adams, Washington, DC 20006", "public callers unchanged"
    assert out["otherStop"][0] == "The Hay-Adams"
    assert out["posted"] == [False, False], "the auto-fill marker is never saved"


def test_the_venue_field_asks_for_a_place_name():
    src = EDITOR.read_text()
    assert 'placeholder="Place name or label (optional)"' in src
    assert "Venue name (optional)" not in src


def _airport_stop() -> dict:
    return {
        "address": "Dulles",
        "airport": 9,
        "airportCode": "IAD",
        "hasScheduledService": True,
        "airline": 4,
        "flight": "918",
        "name": "",
        "note": "",
        "time": "",
    }


def test_a_verified_flight_warning_follows_the_pill():
    import json

    stops = [_airport_stop(), {**_airport_stop(), "time": "11:00"}, _airport_stop()]
    out = _run(f"""
      const sent = [];
      ctx.verifyFlight = async (payload) => {{
        sent.push(payload);
        return {{ state: "wrong_direction", label: "UA 918 · Departs IAD 17:35 EDT",
                 warning: "W" + sent.length }};
      }};
      const ed = make({{ reservations: [{_trip(stops=stops)}] }});
      ed.editReservation(7);
      ed.draft.stops[1].direction = "arrival";
      for (const i of [0, 1, 2]) await ed.verifyStop(i);
      out.positions = sent.map((p) => p.position);
      out.times = sent.map((p) => p.time);
      out.warnings = [0, 1, 2].map((i) => ed.verifyPill(i).warning);
      const cleared = [];
      const gone = (fn) => {{ fn(); cleared.push([0, 1, 2].map((i) => !!ed.verifyPill(i))); }};
      gone(() => {{ ed.draft.time = "10:00"; }});
      ed.draft.time = "09:00";
      gone(() => {{ ed.draft.stops[1].time = "12:00"; }});
      ed.draft.stops[1].time = "11:00";
      gone(() => {{ ed.draft.stops[2].airline = 5; }});
      ed.draft.stops[2].airline = 4;
      gone(() => {{ ed.draft.stops[1].direction = "departure"; }});
      ed.draft.stops[1].direction = "arrival";
      gone(() => {{ ed.draft.date = "2027-01-11"; }});
      out.cleared = cleared;
    """)
    # Each stop's type (APC-143); the endpoint words only a pickup or drop-off by it.
    assert out["positions"] == ["pickup", "stop", "dropoff"]
    assert out["times"] == ["09:00", "11:00", "09:00"]
    assert out["warnings"] == ["W1", "W2", "W3"]
    assert out["cleared"] == [
        [False, True, False],  # the pickup time is the ends' time
        [True, False, True],  # a middle stop's own time
        [True, True, False],  # the airline
        [True, False, True],  # the direction
        [False, False, False],  # the date
    ]
    assert json.dumps(out)


def test_a_reopened_trip_shows_its_saved_warning():
    stop = {**_airport_stop(), "pill": {"state": "not_found", "warning": "No UA 918 arriving"}}
    out = _run(f"""
      const ed = make({{ reservations: [{_trip(stops=[stop, {"address": "B"}])}] }});
      ed.editReservation(7);
      out.warning = ed.verifyPill(0).warning;
      out.noPillKey = "pill" in ed.draft.stops[0];
    """)
    assert out == {"warning": "No UA 918 arriving", "noPillKey": False}


def test_the_editor_draws_the_flight_warning_as_a_line(client, agent, settings):
    """Feedback A7: visible under the flight row, amber with an icon, never a blocker."""
    settings.AVIATIONSTACK_API_KEY = "k"
    editor = _editor_html(client, agent)
    at = editor.index("verifyPill(i).warning : ''")
    line = editor[editor.rindex("<p", 0, at) : editor.index("</p>", at)]
    assert 'x-show="verifyPill(i) && verifyPill(i).warning"' in line
    assert "ti-alert-triangle" in line and "text-amber-700" in line
    assert "x-text=\"verifyPill(i) ? verifyPill(i).warning : ''\"" in line
    assert "canNext" not in line and "disabled" not in line
    settings.AVIATIONSTACK_API_KEY = ""
    assert "verifyPill(i).warning" not in _editor_html(client, agent)


# --- A8: leaving "When & who" with nobody named asks first ---------------------------------

_NO_PASSENGERS = {
    "title": "No passengers added",
    "message": (
        "No passengers are named on this trip. Passenger texts will go to the booking "
        "contact. Continue without adding one?"
    ),
    "variant": "gold",
    "confirmText": "Continue",
    "cancelText": "Add passenger",
}

_ON_WHEN_AND_WHO = """
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const ask = (c) => c && { title: c.title, message: c.message, variant: c.variant,
                                confirmText: c.confirmText, cancelText: c.cancelText };
      const ed = make({ vehicles: [{ id: 3, rate: 100, hourlyMin: 4, transferMin: 1 }] });
      ed.newReservation();
      ed.next();
      ed.draft.date = "2027-01-10"; ed.draft.time = "09:00"; ed.draft.vehicle = 3;
"""


def test_leaving_when_and_who_with_nobody_named_asks_first():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.draft.passengerList.push({ name: "", mobile: "202-555-0100", lead: false });
      ed.next(); await tick();
      out.step = ed.step;
      out.ask = ask(calls.confirm[0]);
      out.asked = calls.confirm.length;
    """
    )
    assert out["step"] == 2, "nothing moves until the question is answered"
    assert out["asked"] == 1
    assert out["ask"] == _NO_PASSENGERS


def test_one_named_passenger_never_asks():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.draft.passengerList.push({ name: "Ann", mobile: "", lead: false });
      ed.next(); await tick();
      out.moved = [ed.step, calls.confirm.length];
    """
    )
    assert out["moved"] == [3, 0]


def test_continue_moves_on_and_is_asked_once_per_opening():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.next(); await tick();
      calls.confirm[0].onConfirm();
      out.continued = ed.step;
      ed.goTo(2); out.back = [ed.step, calls.confirm.length];
      ed.next(); await tick();
      out.again = [ed.step, calls.confirm.length];
      ed.closeEditor();
      ed.newReservation(); ed.next();
      ed.draft.date = "2027-01-10"; ed.draft.time = "09:00"; ed.draft.vehicle = 3;
      ed.next(); await tick();
      out.reopened = [ed.step, calls.confirm.length];
    """
    )
    assert out["continued"] == 3
    assert out["back"] == [2, 1], "going back never asks"
    assert out["again"] == [3, 1], "asked once for this trip"
    assert out["reopened"] == [2, 2], "a fresh opening asks again"


def test_add_passenger_stays_on_the_step_with_a_row_to_fill():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.next(); await tick();
      calls.confirm[0].onCancel();
      out.stayed = [ed.step, ed.draft.passengerList.length];
      ed.next(); await tick();
      out.asksAgain = calls.confirm.length;
    """
    )
    assert out["stayed"] == [2, 1]
    assert out["asksAgain"] == 2, "a blank row names nobody, so the question stands"


def test_a_missing_field_on_the_step_wins_over_the_question():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.draft.vehicle = "";
      ed.next(); await tick();
      out.blocked = [ed.step, ed.invalidField, calls.confirm.length];
    """
    )
    assert out["blocked"] == [2, "vehicle", 0]


def test_a_saved_trip_asks_when_jumping_ahead_from_when_and_who():
    out = _run(f"""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const ed = make({{ reservations: [{_trip()}] }});
      ed.editReservation(7);
      ed.goTo(4); await tick();
      out.asked = [ed.step, calls.confirm.length];
      calls.confirm[0].onConfirm();
      out.after = ed.step;
      ed.goTo(1); ed.goTo(2); ed.goTo(3); await tick();
      out.once = [ed.step, calls.confirm.length];
    """)
    assert out["asked"] == [2, 1]
    assert out["after"] == 4
    assert out["once"] == [3, 1]


# --- fix round 1 -----------------------------------------------------------------------------


def test_an_auto_filled_name_leaves_with_its_place():
    """Fix 1: a street or a hand-edited address no longer describes the place the editor
    named, and an airport names the stop itself; a name staff typed stays whatever happens
    to the address."""
    out = _run(
        """
      const ed = make({ vehicles: [] });
      ed.newReservation();
      const s = ed.draft.stops[0];
      const pick = (r) => {
        ed._stopResults[0] = { open: true, list: [r], active: 0 };
        ed.chooseStop(0, 0);
        return [s.name, s.autoName || ""];
      };
      const hayAdams = { landmark_name: "The Hay-Adams", line1: "800 16th Street Northwest",
        city: "Washington", state: "DC", postal: "20006" };
      const street = { landmark_name: "", line1: "42748 Big Spruce Square",
        city: "Leesburg", state: "VA", postal: "20176" };
      const dulles = { is_airport: true, airport_id: 9, airport_code: "IAD",
        has_scheduled_service: true, landmark_name: "Washington Dulles International Airport",
        line1: "", city: "Dulles", state: "VA", postal: "" };
      pick(hayAdams); out.thenStreet = pick(street);
      pick(hayAdams); out.thenAirport = pick(dulles);
      pick(hayAdams); s.address = "800 16th St NW, Suite 2"; ed.onStopAddressInput(s);
      out.thenTyped = [s.name, s.autoName || "", s.airport, s.airportCode];
      s.name = "Smith wedding"; out.typedName = pick(street);
      pick(dulles); ed.onStopAddressInput(s);
      out.typedNameAfterEdit = [s.name, s.airport];
    """,
        helpers=("formatAddressLine",),
    )
    assert out["thenStreet"] == ["", ""]
    assert out["thenAirport"] == ["IAD - Washington Dulles International Airport"] * 2
    assert out["thenTyped"] == ["", "", "", ""]
    assert out["typedName"] == ["Smith wedding", ""]
    assert out["typedNameAfterEdit"] == ["Smith wedding", ""]


def test_typing_in_the_address_goes_through_the_one_handler():
    src = EDITOR.read_text()
    assert '@input="onStopAddressInput(s)"' in src
    assert "@input=\"s.airport = ''; s.airportCode = ''\"" not in src


_RECHECK = """
      const timers = [];
      ctx.setTimeout = (fn, ms) => {
        timers.push({ fn, ms, cleared: false });
        return timers.length;
      };
      ctx.clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].cleared = true; };
      const sent = [];
      const replies = [
        { state: "not_found", warning: "Still checking", recheck_after: 12 },
        { state: "wrong_direction", warning: "W", recheck_after: 12 },
      ];
      ctx.verifyFlight = async (payload) => {
        sent.push(payload);
        return replies[sent.length - 1];
      };
"""


def _airport_trip_json() -> str:
    return _trip(stops=[_airport_stop(), {"address": "B"}])


def test_a_still_checking_pill_re_verifies_once_by_itself():
    out = _run(
        _RECHECK
        + f"""
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      out.first = [ed.verifyPill(0).warning, timers.map((t) => t.ms), !!sent[0].recheck];
      await timers[0].fn();
      out.second = [ed.verifyPill(0).warning, sent.length, sent[1].recheck, timers.length];
    """
    )
    assert out["first"] == ["Still checking", [12000], False]
    assert out["second"] == ["W", 2, True, 1], "one automatic re-verify, never a loop"


def test_the_automatic_re_verify_is_dropped_when_the_flight_changes():
    out = _run(
        _RECHECK
        + f"""
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      ed.draft.stops[0].flight = "919";
      await timers[0].fn();
      out.calls = sent.length;
      out.pill = ed.verifyPill(0);
    """
    )
    assert out == {"calls": 1, "pill": None}


def test_closing_the_editor_cancels_the_automatic_re_verify():
    out = _run(
        _RECHECK
        + f"""
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      ed.closeEditor();
      out.cleared = timers[0].cleared;
      await timers[0].fn();
      out.calls = sent.length;
    """
    )
    assert out == {"cleared": True, "calls": 1}


def test_a_jump_from_when_and_who_asks_before_a_later_step_stops_it():
    """Fix 6: leaving step 2 forwards asks, whatever step the walk then stops on."""
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.draft.passengerList.push({ name: "Ann", mobile: "", lead: false });
      ed.next();
      ed.draft.stops[0].address = "Dulles"; ed.draft.stops[1].address = "The Hay-Adams";
      ed.next();
      out.reached = ed.step;
      ed.goTo(2);
      ed.draft.passengerList[0].name = "";
      ed.draft.stops[0].address = "";
      ed.goTo(4); await tick();
      out.asked = [ed.step, calls.confirm.length];
      calls.confirm[0].onConfirm();
      out.after = [ed.step, ed.invalidField];
    """
    )
    assert out["reached"] == 4
    assert out["asked"] == [2, 1]
    assert out["after"] == [3, "pickup"], "then the walk stops where the route is missing"


# --- fix round 2 -----------------------------------------------------------------------------

_PENDING = (
    '{ state: "not_found", warning: "Still checking", warning_final: "Final", recheck_after: 12 }'
)


def test_a_re_check_with_no_answer_ends_with_the_final_warning():
    """A failed automatic re-check (network, 503) must not leave "Still checking" on
    screen: the pending pill swaps to the final wording the server sent with it."""
    out = _run(
        _RECHECK
        + f"""
      replies[0] = {_PENDING};
      replies[1] = null;
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      await timers[0].fn();
      const pill = ed.verifyPill(0);
      out.after = [pill.warning, "recheck_after" in pill, "warning_final" in pill, sent.length];
      out.timers = timers.length;
    """
    )
    assert out["after"] == ["Final", False, False, 2]
    assert out["timers"] == 1


def test_a_re_check_that_can_no_longer_verify_also_ends_the_wait():
    out = _run(
        _RECHECK
        + f"""
      replies[0] = {_PENDING};
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      ed.draft.stops[0].verifying = true;  // canVerify() is false when the timer fires
      await timers[0].fn();
      out.after = [ed.verifyPill(0).warning, sent.length];
    """
    )
    assert out["after"] == ["Final", 1]


def test_a_manual_verify_cancels_the_pending_re_check():
    out = _run(
        _RECHECK
        + f"""
      replies[0] = {_PENDING};
      replies[1] = {_PENDING};
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      await ed.verifyStop(0);
      out.live = timers.filter((t) => !t.cleared).length;
      out.firstCleared = timers[0].cleared;
      out.manual = sent.map((p) => p.recheck);
    """
    )
    assert out == {"live": 1, "firstCleared": True, "manual": [False, False]}


def test_a_manual_verify_with_no_answer_ends_the_pending_wait():
    """The manual check cancelled the re-check timer; if it then gets nothing back
    (network, 503), "Still checking" must not stay on screen with no timer behind it."""
    out = _run(
        _RECHECK
        + f"""
      replies[0] = {_PENDING};
      replies[1] = null;
      const ed = make({{ reservations: [{_airport_trip_json()}] }});
      ed.editReservation(7);
      await ed.verifyStop(0);
      await ed.verifyStop(0);
      const pill = ed.verifyPill(0);
      out.after = [pill.warning, "recheck_after" in pill, sent.length];
      out.live = timers.filter((t) => !t.cleared).length;
    """
    )
    assert out["after"] == ["Final", False, 2]
    assert out["live"] == 0


# --- fix wave C: route-step suggestions, + Add passenger focus, Escape layering -------------


def _stop_list(editor: str) -> tuple[str, str]:
    """The Route step's suggestion list: the markup between the stop address's `.sa-search`
    and the list's end, and the list's own opening tag."""
    at = editor.index('<div class="sa-search flex-1"')
    block = editor[at : editor.index("data-stop-list", at) + 2000]
    tag_start = block.rindex("<div", 0, block.index("data-stop-list"))
    return block, block[tag_start:].split(">", 1)[0]


def test_the_stop_suggestions_open_on_the_body_above_the_editor(client, agent):
    """I-1: the panel now fits its content, so a list nested in the step body was cut off
    under the last stop. It opens on <body> instead (like the Service dropdown), fixed under
    its input, and only while the editor is open."""
    editor = _editor_html(client, agent)
    block, drop = _stop_list(editor)
    assert '<template x-teleport="body">' in block[: block.index("data-stop-list")]
    assert 'class="sa-drop"' in drop
    show = re.search(r'x-show="([^"]*)"', drop).group(1)
    assert "editorOpen" in show and "step === 3" in show and "stopRow(i).open" in show
    assert "placeStopList($el, i)" in re.search(r'x-effect="([^"]*)"', drop).group(1)
    assert '@scroll.window.capture="placeStopList($el, i)"' in drop, "follows a scrolled body"
    assert '@resize.window="placeStopList($el, i)"' in drop
    assert '@click.outside="closeStopRow(i)"' in drop
    # Fix round 1: the whole list, so dragging its scrollbar keeps focus (and the list) too.
    assert re.search(r"@mousedown\.prevent(\s|$)", drop), "a pick or a scroll keeps focus"
    assert "closest('.sa-item')" not in drop
    assert "choose_expr" not in drop and "chooseStop(i, j)" in block, "a row click still picks"
    stop_input = block[block.index("<input") :].split(">", 1)[0]
    assert ':data-stop-input="i"' in stop_input
    assert '@blur="closeStopRow(i)"' in stop_input
    escape = re.search(r'@keydown\.escape="([^"]*)"', block).group(1)
    assert "stopPropagation()" in escape and "closeStopRow(i)" in escape
    css = (ROOT / "static" / "css" / "app.css").read_text()
    rule = re.search(r"body > \.sa-drop\s*\{([^}]*)\}", css)
    assert rule, "a suggestion list moved to <body> needs its own rule"
    assert "position: fixed" in rule.group(1)
    z = int(re.search(r"z-index:\s*(\d+)", rule.group(1)).group(1))
    assert 58 < z < 70, "above the editor (z-58), below the toasts (z-70)"


def test_the_shared_address_components_keep_their_lists_in_place():
    """The public widget, the customer request form and profile addresses are unchanged."""
    for name in (
        "components/address_autocomplete.html",
        "components/smart_address.html",
        "components/_ac_result_row.html",
        "customers/request.html",
    ):
        assert "x-teleport" not in (TEMPLATES / name).read_text(), name


def test_the_stop_suggestions_sit_under_their_input_or_above_it_when_there_is_no_room():
    out = _run("""
      ctx.window.innerHeight = 800;
      const ed = make({});
      ed.newReservation(); ed.step = 3;
      let rect = { left: 120, top: 400, bottom: 436, width: 380 };
      const input = { getBoundingClientRect: () => rect };
      ed.$root = { querySelector: (sel) => (sel === '[data-stop-input="1"]' ? input : null) };
      const el = { style: {} };
      ed.placeStopList(el, 1);
      out.closed = Object.keys(el.style).length;
      ed._stopResults[1] = { open: true, list: [{}], active: 0 };
      ed.placeStopList(el, 1);
      out.below = Object.assign({}, el.style);
      rect = { left: 120, top: 680, bottom: 716, width: 380 };
      ed.placeStopList(el, 1);
      out.above = Object.assign({}, el.style);
      rect = { left: 120, top: 560, bottom: 596, width: 380 };
      ed.placeStopList(el, 1);
      out.tight = Object.assign({}, el.style);
    """)
    assert out["closed"] == 0, "a closed list is left alone"
    assert out["below"] == {
        "left": "120px",
        "width": "380px",
        "top": "442px",
        "bottom": "",
        "maxHeight": "300px",
    }
    assert out["above"] == {
        "left": "120px",
        "width": "380px",
        "top": "",
        "bottom": "126px",
        "maxHeight": "300px",
    }, "no room below the last stop: it opens upward, still whole"
    assert out["tight"]["top"] == "602px" and out["tight"]["maxHeight"] == "190px"


def test_closing_the_editor_or_changing_step_drops_open_suggestions():
    out = _run(f"""
      const ed = make({{ reservations: [{_trip()}] }});
      ed.editReservation(7); ed.goTo(3);
      ed._stopResults[0] = {{ open: true, list: [{{}}], active: 0 }};
      ed.goTo(2);
      out.afterStep = ed.stopRow(0).open;
      ed.goTo(3);
      ed._stopResults[1] = {{ open: true, list: [{{}}], active: 0 }};
      ed.closeEditor();
      out.afterClose = ed.stopRow(1).open;
    """)
    assert out == {"afterStep": False, "afterClose": False}


def test_add_passenger_focuses_the_new_rows_name():
    """M-1: focus stayed on "+ Add passenger", so each space typed pressed it again."""
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      const focused = [];
      ed.$root = { querySelectorAll: (sel) => sel === 'input[aria-label="Passenger name"]'
        ? ed.draft.passengerList.map((p, k) => ({ value: p.name, focus: () => focused.push(k) }))
        : [] };
      ed.draft.passengerList.push({ name: "", mobile: "", lead: false });
      ed.draft.passengerList.push({ name: "Ann", mobile: "", lead: false });
      ed.addPassenger();
      out.rows = ed.draft.passengerList.length;
      out.focused = focused.slice();
    """
    )
    assert out["rows"] == 3
    assert out["focused"] == [2], "the new row, not the blank one above it"


def _escape_handlers(path: Path) -> dict[str, str]:
    """A layer's window Escape listeners, by phase, read from its template."""
    src = path.read_text()
    found = dict(re.findall(r'@keydown\.escape\.window(\.capture)?="([^"]*)"', src))
    return {"capture": found.get(".capture", ""), "bubble": found[""]}


def test_escape_closes_only_the_top_layer_whatever_order_the_page_put_them_in():
    """M-2: an editor opened from the dispatch drawer closed the drawer too. Every layer
    listens on window and pages include them in different orders (the board puts the
    drawer first, the order page the editor), so each order is played here."""
    import json

    layers = {
        "modal": _escape_handlers(TEMPLATES / "components" / "modal.html"),
        "editor": _escape_handlers(EDITOR),
        "drawer": _escape_handlers(TEMPLATES / "components" / "drawer.html"),
    }
    out = _run(
        f"""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      const LAYERS = {json.dumps(layers)};
      const run = (expr, scope, $event, $store) => new Function(
        "scope", "$event", "$store", "markEscapeLayer", "isTopEscapeLayer", "fpJustClosed",
        "with (scope) {{ " + expr + " }}",
      )(scope, $event, $store, ctx.markEscapeLayer, ctx.isTopEscapeLayer, () => false);
      const play = async (order, setup) => {{
        const modal = {{ open: false, cancel() {{ this.open = false; }} }};
        const ed = make({{ reservations: [{_trip()}],
                           vehicles: [{{ id: 3, rate: 100, hourlyMin: 4, transferMin: 1 }}] }});
        const drawer = ctx.drawer();
        drawer.open = true;
        const scopes = {{ modal: modal, editor: ed, drawer: drawer }};
        setup({{ modal, ed, drawer }});
        const before = calls.confirm.length;
        const $event = {{ key: "Escape" }};
        for (const phase of ["capture", "bubble"])
          for (const name of order)
            if (LAYERS[name][phase]) run(LAYERS[name][phase], scopes[name], $event, {{ modal }});
        await tick();
        return {{ modal: modal.open, editor: ed.editorOpen, drawer: drawer.open,
                  asked: calls.confirm.length - before }};
      }};
      for (const [page, order] of [["board", ["drawer", "editor", "modal"]],
                                   ["order", ["editor", "drawer", "modal"]],
                                   ["modalFirst", ["modal", "editor", "drawer"]]]) {{
        out[page] = {{
          savedTrip: await play(order, ({{ ed }}) => ed.editReservation(7, "/panel/7/")),
          dirtyNewTrip: await play(order, ({{ ed }}) => {{
            ed.newReservation(); ed.draft.stops[0].address = "Dulles"; }}),
          confirmOverEditor: await play(order, ({{ modal, ed }}) => {{
            ed.editReservation(7, "/panel/7/"); modal.open = true; }}),
          confirmOverDrawer: await play(order, ({{ modal }}) => {{ modal.open = true; }}),
          drawerAlone: await play(order, () => {{}}),
        }};
      }}
    """,
        helpers=("drawer", "markEscapeLayer", "isTopEscapeLayer"),
    )
    for page in ("board", "order", "modalFirst"):
        got = out[page]
        closed = {"modal": False, "editor": False, "drawer": True, "asked": 0}
        assert got["savedTrip"] == closed, page
        assert got["dirtyNewTrip"] == {**closed, "editor": True, "asked": 1}, page
        assert got["confirmOverEditor"] == {**closed, "editor": True}, page
        assert got["confirmOverDrawer"] == {**closed, "editor": False}, page
        assert got["drawerAlone"] == {**closed, "drawer": False}, page


# --- fix wave C, round 1: late results, the list's scrollbar, a stale step error ------------


def test_a_late_address_result_never_reopens_the_list_off_the_route_step():
    out = _run(f"""
      const tick = () => new Promise((r) => setTimeout(r, 0));
      let answer;
      ctx.geocodeSearch = () => new Promise((r) => {{ answer = r; }});
      ctx.rankByProximity = (rs) => rs;
      const hits = [{{ display_name: "Dulles" }}];
      const modal = {{ open: false }};
      ctx.Alpine = {{ store: () => ({{ open: modal.open, confirm: (o) => calls.confirm.push(o),
                                       push: () => {{}} }}) }};
      const ed = make({{ reservations: [{_trip(passengerList=_NAMED)}] }});
      ed.editReservation(7); ed.goTo(3);

      ed.draft.stops[0].address = "Dul"; ed.searchStop(0);
      answer(hits); await tick();
      out.onRoute = ed.stopRow(0).open;

      ed.closeStopRow(0); ed.searchStop(0); ed.goTo(2);
      answer(hits); await tick();
      out.afterStepChange = ed.stopRow(0).open;

      ed.goTo(3); ed.searchStop(0); modal.open = true;
      answer(hits); await tick();
      out.underConfirm = ed.stopRow(0).open;
      modal.open = false;

      ed.searchStop(0); ed.draft.stops[0].address = "Dulles Air";
      answer(hits); await tick();
      out.staleQuery = ed.stopRow(0).open;

      ed.searchStop(1); ed.closeEditor();
      answer(hits); await tick();
      out.afterClose = ed.stopRow(1).open;
    """)
    assert out == {
        "onRoute": True,
        "afterStepChange": False,
        "underConfirm": False,
        "staleQuery": False,
        "afterClose": False,
    }


def test_a_step_error_goes_once_its_field_has_a_value():
    out = _run(
        _ON_WHEN_AND_WHO
        + """
      ed.draft.time = "";
      ed.next(); await tick();
      out.shown = ed.invalidField;
      ed.draft.time = "09:00"; ed.onPickupTimeChanged();
      out.afterTime = ed.invalidField;
      ed.draft.date = ""; ed.next(); await tick();
      ed.draft.date = "2027-01-11"; ed.onPickupDateChanged();
      out.afterDate = ed.invalidField;
      ed.draft.vehicle = ""; ed.next(); await tick();
      ed.draft.vehicle = 3; ed.applyVehicleRateCard();
      out.afterVehicle = ed.invalidField;
    """
    )
    assert out == {"shown": "time", "afterTime": "", "afterDate": "", "afterVehicle": ""}


def test_a_picker_that_closes_on_a_value_the_draft_lacks_hands_it_over():
    """Escape on a time picker can leave its default in the box without the input event
    x-model listens for; closing hands the value over, which clears the step error."""
    out = _run("""
      ctx.Event = class { constructor(type) { this.type = type; } };
      const ed = make({});
      const sent = [];
      const el = { value: "", _flatpickr: { config: { onClose: [] } },
                   dispatchEvent: (e) => sent.push(e.type) };
      let model = "";
      ed.onPickerClose(el, () => model);
      const close = () => el._flatpickr.config.onClose.forEach((f) => f());
      close();
      out.unchanged = sent.length;
      el.value = "12:00"; close();
      out.changed = sent.slice();
      model = "12:00"; close();
      out.synced = sent.length;
      ed.onPickerClose({}, () => "");
      out.noPicker = true;
    """)
    assert out == {"unchanged": 0, "changed": ["input"], "synced": 1, "noPicker": True}


def test_the_pickup_pickers_hand_their_value_over_on_close(client, agent):
    editor = _editor_html(client, agent)
    for field in ("draft.date", "draft.time"):
        tag = editor[: editor.index(f'x-model="{field}"')]
        tag = editor[tag.rindex("<input") :].split('class="', 1)[0]  # "=>" holds a ">"
        assert f"onPickerClose($el, () => {field})" in tag, field


def test_add_stop_is_a_real_button():
    src = EDITOR.read_text()
    assert '<button type="button" @click="addStop()" class="btn-ghost' in src
    assert "hover:underline" not in src[src.index('@click="addStop()"') - 40 :][:400]


# --- preset extras are read-only; "Custom" is named by the agent (2026-12-05) ---------------


def test_a_custom_extra_starts_blank_and_a_preset_one_carries_its_name():
    out = _run(
        """
      const ed = make({ vehicles: [], reservations: ["""
        + _trip(passengerList=_NAMED)
        + """] });
      ed.editReservation(7);
      ed.addExtra("tolls"); ed.addExtra("other");
      out.rows = ed.draft.extras.map((x) => [x.kind, x.label]);
      out.chip = ed.extraLabels.other;
    """
    )
    assert out["rows"] == [["tolls", "Tolls"], ["other", ""]]
    assert out["chip"] == "Custom"


def test_saving_with_an_unnamed_custom_extra_stops_on_the_price_step():
    out = _run(
        """
      const ed = make({ vehicles: [], reservations: ["""
        + _trip(passengerList=_NAMED)
        + """] });
      ed.editReservation(7);
      ed.showStep(2);
      ed.addExtra("other"); ed.draft.extras[0].amount = 15;
      await ed._save(true);
      out.stopped = [ed.step, ed.invalidField];
      ed.draft.extras[0].amount = 0; out.zeroIsFine = ed.missingField(4);
    """
    )
    assert out["stopped"] == [4, "extra-label"]
    assert out["zeroIsFine"] == ""


def test_preset_extra_names_are_text_and_only_custom_has_an_input():
    src = EDITOR.read_text()
    block = src[src.index('<template x-for="(x, i) in draft.extras"') :][:2500]
    assert "x-if=\"x.kind === 'other'\"" in block
    assert "x-if=\"x.kind !== 'other'\"" in block
    assert 'placeholder="What is it for?"' in block
    assert ":data-field=\"x.label.trim() ? null : 'extra-label'\"" in block


# --- a pickup set before the flight lands (2026-12-05) ------------------------------------

_LANDS_1530 = (
    '{ state: "verified", direction: "arrival", code: "UA 919", '
    'time_local: "15:30", date_local: "2027-01-10", tz_abbr: "EST" }'
)


def _airport_pickup(pickup_time: str) -> str:
    return (
        """
      const ed = make({ vehicles: [], reservations: ["""
        + _trip(passengerList=_NAMED, time=pickup_time)
        + """] });
      ed.editReservation(7);
      const s = ed.draft.stops[0];
      s.airport = "IAD"; s.airline = "5"; s.flight = "919";
      s.verify = { key: ed.flightKey(0), pill: """
        + _LANDS_1530
        + """ };
    """
    )


def test_a_pickup_before_the_landing_is_flagged_with_the_landing_time():
    out = _run(
        _airport_pickup("12:00")
        + """
      out.early = ed.pickupBeforeLanding();
      out.text = ed.landingWarningText();
      ed.draft.time = "15:30"; out.atLanding = ed.pickupBeforeLanding();
      ed.draft.time = "16:00"; out.after = ed.pickupBeforeLanding();
    """
    )
    assert out["early"] == {"code": "UA 919", "lands": "15:30", "abbr": "EST"}
    assert out["text"] == "Pickup 12:00 is before UA 919 lands at 15:30 EST."
    assert out["atLanding"] is None
    assert out["after"] is None


def test_a_landing_on_the_next_day_still_counts_as_later():
    out = _run(
        _airport_pickup("23:00")
        + """
      s.verify.pill = { ...s.verify.pill, date_local: "2027-01-11", time_local: "00:40" };
      out.early = ed.pickupBeforeLanding();
    """
    )
    assert out["early"]["lands"] == "00:40"


def test_match_landing_moves_the_pickup_and_keeps_the_flight_verified():
    out = _run(
        _airport_pickup("12:00")
        + """
      ed.matchLanding();
      out.when = [ed.draft.date, ed.draft.time];
      out.stillVerified = !!ed.verifyPill(0);
      out.flag = ed.pickupBeforeLanding();
    """
    )
    assert out["when"] == ["2027-01-10", "15:30"]
    assert out["stillVerified"] is True
    assert out["flag"] is None


def test_only_a_verified_arriving_pickup_is_compared():
    out = _run(
        _airport_pickup("12:00")
        + """
      s.verify.pill = { ...s.verify.pill, state: "unavailable", time_local: "" };
      out.unavailable = ed.pickupBeforeLanding();
      s.verify.pill = {
        ...s.verify.pill, state: "verified", time_local: "15:30", direction: "departure",
      };
      out.departing = ed.pickupBeforeLanding();
    """
    )
    assert out["unavailable"] is None and out["departing"] is None


def test_the_landing_warning_offers_match_landing_time():
    src = EDITOR.read_text()
    assert "pickupBeforeLanding()" in src and '@click="matchLanding()"' in src
    assert "Match landing time" in src


# --- stop types and the folding route step (APC-143, option D) -----------------------

_ROUTE = [{"address": a} for a in ("Dulles", "Hay-Adams", "Le Diplomate", "Home")]


def _route_run(scenario: str, **trip) -> dict:
    trip.setdefault("tripType", "hourly")
    trip.setdefault("stops", _ROUTE)
    return _run(
        f"""
      const ed = make({{ reservations: [{_trip(**trip)}] }});
      ed.editReservation(7);
      const types = () => ed.draft.stops.map((s) => s.type);
      const places = () => ed.draft.stops.map((s) => s.address);
      {scenario}
    """,
        helpers=("formatAddressLine",),
    )


def test_a_new_trip_starts_with_a_pickup_and_a_drop_off_and_opens_the_pickup():
    out = _run("""
      const ed = make({ vehicles: [] });
      ed.newReservation();
      out.types = ed.draft.stops.map((s) => s.type);
      out.open = ed.openStop;
    """)
    assert out == {"types": ["pickup", "dropoff"], "open": 0}


def test_a_saved_trip_without_types_takes_them_by_position_and_opens_folded():
    out = _route_run("out.types = types(); out.open = ed.openStop; out.menu = ed.typeMenu;")
    assert out == {"types": ["pickup", "stop", "stop", "dropoff"], "open": -1, "menu": None}


def test_a_saved_trip_keeps_its_types():
    stops = [
        dict(s, type=t)
        for s, t in zip(_ROUTE, ("pickup", "dropoff", "stop", "dropoff"), strict=True)
    ]
    out = _route_run("out.types = types();", stops=stops)
    assert out["types"] == ["pickup", "dropoff", "stop", "dropoff"]


def test_a_stop_can_be_added_at_any_gap_and_opens():
    out = _route_run("""
      ed.insertStopAt(1);
      out.after = [places(), types(), ed.openStop];
      ed.addStop();
      out.end = [places(), types(), ed.openStop];
    """)
    assert out["after"] == [
        ["Dulles", "", "Hay-Adams", "Le Diplomate", "Home"],
        ["pickup", "stop", "stop", "stop", "dropoff"],
        1,
    ]
    assert out["end"][0] == ["Dulles", "", "Hay-Adams", "Le Diplomate", "", "Home"]
    assert out["end"][1][-2:] == ["stop", "dropoff"]
    assert out["end"][2] == 4


def test_add_stop_on_a_transfer_still_asks_to_switch_to_hourly():
    out = _route_run(
        """
      ed.insertStopAt(1);
      out.asked = [calls.confirm.length, ed.draft.stops.length];
      calls.confirm[0].onConfirm();
      out.confirmed = [ed.draft.tripType, places(), ed.openStop];
    """,
        tripType="transfer",
        stops=[{"address": "A"}, {"address": "B"}, {"address": "C"}],
    )
    assert out["asked"] == [1, 3]
    assert out["confirmed"] == ["hourly", ["A", "", "B", "C"], 1]


def test_a_middle_stop_changes_type_and_the_ends_stay_locked():
    out = _route_run("""
      ed.setStopType(1, "dropoff"); ed.setStopType(2, "pickup");
      ed.setStopType(0, "stop"); ed.setStopType(3, "pickup"); ed.setStopType(1, "lunch");
      out.types = types();
    """)
    assert out["types"] == ["pickup", "dropoff", "pickup", "dropoff"]


def test_a_type_change_sets_an_airport_rows_flight_side():
    out = _route_run("""
      const s = ed.draft.stops[1];
      s.airport = "9"; s.direction = "";
      ed.setStopType(1, "dropoff"); out.dropoff = [s.direction, ed.stopDirection(1)];
      ed.setStopType(1, "pickup"); out.pickup = [s.direction, ed.stopDirection(1)];
      ed.setStopType(1, "stop"); out.stop = s.direction;
      out.ends = [ed.stopDirection(0), ed.stopDirection(3)];
      out.positions = [0, 1, 2, 3].map((i) => ed.stopPosition(i));
    """)
    assert out["dropoff"] == ["departure", "departure"]
    assert out["pickup"] == ["arrival", "arrival"]
    assert out["stop"] == "arrival", "a plain stop keeps the side already chosen"
    assert out["ends"] == ["arrival", "departure"]
    assert out["positions"] == ["pickup", "stop", "stop", "dropoff"]


def test_type_menu_never_toggles_the_row():
    out = _route_run("""
      ed.toggleTypeMenu(1); out.opened = [ed.typeMenu, ed.openStop];
      ed.setStopType(1, "dropoff"); out.picked = [ed.typeMenu, ed.openStop];
      ed.toggleStop(2); ed.toggleTypeMenu(1); ed.closeTypeMenu();
      out.escaped = [ed.typeMenu, ed.openStop];
      ed.toggleTypeMenu(0); out.end = ed.typeMenu;
    """)
    assert out["opened"] == [1, -1]
    assert out["picked"] == [None, -1]
    assert out["escaped"] == [None, 2]
    assert out["end"] is None, "the first and last rows have no menu"


def test_one_row_is_open_at_a_time():
    out = _route_run("""
      ed.toggleStop(1); out.one = ed.openStop;
      ed.toggleStop(2); out.two = ed.openStop;
      ed.toggleStop(2); out.none = ed.openStop;
    """)
    assert out == {"one": 1, "two": 2, "none": -1}


def test_reorder_moves_middle_rows_among_middle_positions_only():
    out = _route_run("""
      ed.moveStop(1, -1); out.top = places();
      ed.moveStop(2, 1); out.bottom = places();
      ed.moveStop(0, 1); ed.moveStop(3, -1); out.ends = places();
      ed.toggleStop(1); ed.moveStop(1, 1); out.moved = [places(), ed.openStop];
    """)
    route = ["Dulles", "Hay-Adams", "Le Diplomate", "Home"]
    assert out["top"] == route and out["bottom"] == route and out["ends"] == route
    assert out["moved"] == [["Dulles", "Le Diplomate", "Hay-Adams", "Home"], 2]


def test_remove_takes_middle_rows_only():
    out = _route_run("""
      ed.removeStop(0); ed.removeStop(3); out.ends = places();
      ed.toggleStop(1); ed.removeStop(1); out.middle = [places(), ed.openStop];
    """)
    assert out["ends"] == ["Dulles", "Hay-Adams", "Le Diplomate", "Home"]
    assert out["middle"] == [["Dulles", "Le Diplomate", "Home"], -1]


def test_folding_opens_the_next_row_missing_an_address_below_then_from_the_top():
    out = _route_run(
        """
      ed.toggleStop(2); ed.foldStop(2); out.below = ed.openStop;
      ed.foldStop(3); out.wrapped = ed.openStop;
      out.missing = [0, 1, 2, 3].map((i) => ed.stopMissing(i));
      ed.draft.stops[1].address = "Hay-Adams"; ed.draft.stops[3].address = "Home";
      ed.foldStop(1); out.done = ed.openStop;
      out.after = [0, 1, 2, 3].map((i) => ed.stopMissing(i));
    """,
        stops=[
            {"address": "Dulles"},
            {"address": ""},
            {"address": "Le Diplomate"},
            {"address": ""},
        ],
    )
    assert out["below"] == 3
    assert out["wrapped"] == 1
    assert out["missing"] == [False, False, False, True], "a folded row left empty reads missing"
    assert out["done"] == -1
    assert out["after"] == [False, False, False, False]


def test_picking_a_street_folds_the_row_and_an_airport_keeps_it_open():
    out = _route_run(
        """
      const pick = (i, r) => { ed._stopResults[i] = { open: true, list: [r], active: 0 };
                               ed.chooseStop(i, 0); };
      out.opened = ed.openStop;  // the first row missing an address opens with the trip
      pick(1, { landmark_name: "", line1: "800 16th St NW", city: "Washington", state: "DC",
                postal: "20006" });
      out.street = ed.openStop;
      ed.toggleStop(1); ed.setStopType(1, "dropoff");
      pick(1, { is_airport: true, airport_id: 9, airport_code: "IAD", has_scheduled_service: true,
                landmark_name: "Washington Dulles International Airport", line1: "",
                city: "Dulles", state: "VA", postal: "" });
      out.airport = [ed.openStop, ed.draft.stops[1].direction];
    """,
        stops=[
            {"address": "Dulles"},
            {"address": ""},
            {"address": "Le Diplomate"},
            {"address": ""},
        ],
    )
    assert out["opened"] == 1
    assert out["street"] == 3, "folds, then opens the next row still missing an address"
    assert out["airport"] == [1, "departure"]


def test_focus_leaving_the_open_row_folds_it():
    out = _route_run("""
      const row = { contains: (el) => el === "inside" };
      const away = (to) => ({ currentTarget: row, relatedTarget: to });
      ed.toggleStop(1);
      ed.stopFocusOut(1, away("inside")); out.inside = ed.openStop;
      ed.stopFocusOut(1, away(null)); out.nowhere = ed.openStop;
      ed.stopFocusOut(1, away({ closest: (sel) => sel.includes("flatpickr") ? {} : null }));
      out.picker = ed.openStop;
      ed.stopFocusOut(2, away({ closest: () => null })); out.otherRow = ed.openStop;
      ed.stopFocusOut(1, away({ closest: () => null })); out.left = ed.openStop;
    """)
    assert out == {"inside": 1, "nowhere": 1, "picker": 1, "otherRow": 1, "left": -1}


def test_a_missing_end_opens_its_row():
    out = _route_run(
        """
      out.before = ed.openStop;
      ed.draft.stops[3].address = "";
      ed.markMissing("dropoff"); out.open = ed.openStop; out.missing = ed.stopMissing(3);
    """
    )
    assert out == {"before": -1, "open": 3, "missing": False}


def test_the_saved_payload_carries_types_and_no_row_state():
    out = _route_run(
        """
      ed.setStopType(1, "dropoff"); ed.toggleStop(2); ed.foldStop(2);
      await ed.postReservation();
      out.stops = calls.posted.stops.map((s) => [s.type, "visited" in s]);
      out.keys = Object.keys(calls.posted).filter((k) => ["openStop", "typeMenu"].includes(k));
    """,
        passengerList=_NAMED,
    )
    assert out["stops"] == [
        ["pickup", False],
        ["dropoff", False],
        ["stop", False],
        ["dropoff", False],
    ]
    assert out["keys"] == []


def test_a_refused_stop_type_save_goes_to_the_route_step():
    out = _route_run("""
      out.ends = ed.stepForError("A trip starts with a pickup and ends with a drop-off.");
      out.unknown = ed.stepForError("unknown stop type");
    """)
    assert out == {"ends": 3, "unknown": 3}


# --- travel and garage time (APC-142) --------------------------------------------------

_POSITIONED = [
    {"id": 3, "rate": 100, "hourlyMin": 4, "transferMin": 1, "travelHours": 0.5, "garageHours": 1}
]


def test_the_rate_card_fills_travel_and_garage_time():
    out = _run(f"""
      const ed = make({{ vehicles: {_POSITIONED!r} }});
      ed.newReservation();
      out.fresh = [ed.draft.travelHours, ed.draft.garageHours];
      ed.draft.travelHours = 2;
      ed.setDraftType("hourly");
      out.hourly = [ed.draft.travelHours, ed.draft.garageHours, ed.draft.minHours];
      ed.draft.vehicle = ""; ed.applyVehicleRateCard();
      out.none = [ed.draft.travelHours, ed.draft.garageHours];
    """)
    assert out["fresh"] == [0.5, 1]
    assert out["hourly"] == [2, 1, 4], "the type switch changes the minimum and nothing else"
    assert out["none"] == [0, 0]


_PRICE_CASES = [
    dict(
        rate=100,
        hours=0,
        minHours=4,
        travelHours=0.5,
        garageHours=0.5,
        discountPct=10,
        discountFlat=0,
        gratuityPct=20,
        gratuityFlat=0,
        overtimeHours=2,
        costRatioPct=65,
    ),
    dict(
        rate=100,
        hours=0,
        minHours=4,
        travelHours=0,
        garageHours=0,
        discountPct=10,
        discountFlat=0,
        gratuityPct=20,
        gratuityFlat=0,
        overtimeHours=2,
        costRatioPct=65,
    ),
    dict(
        rate=185,
        hours=3,
        minHours=2,
        travelHours=1,
        garageHours=0.25,
        discountPct=0,
        discountFlat=40,
        gratuityPct=0,
        gratuityFlat=30,
        overtimeHours=1,
        costRatioPct=70,
    ),
    dict(
        rate=99.99,
        hours=0,
        minHours=3,
        travelHours=0.25,
        garageHours=0,
        discountPct=0,
        discountFlat=0,
        gratuityPct=18,
        gratuityFlat=0,
        overtimeHours=0,
        costRatioPct=65,
    ),
    # Half-cent products: Python rounds them half-even; the editor must land on the same cent.
    dict(
        rate=92.5,
        hours=0,
        minHours=4.25,
        travelHours=0.25,
        garageHours=0.25,
        discountPct=0,
        discountFlat=0,
        gratuityPct=0,
        gratuityFlat=0,
        overtimeHours=1,
        costRatioPct=65,
    ),
    dict(
        rate=10.03,
        hours=0,
        minHours=1,
        travelHours=0.5,
        garageHours=0.5,
        discountPct=0,
        discountFlat=0,
        gratuityPct=0,
        gratuityFlat=0,
        overtimeHours=1,
        costRatioPct=65,
    ),
    dict(
        rate=10.03,
        hours=0,
        minHours=1.5,
        travelHours=0.5,
        garageHours=0.5,
        discountPct=10,
        discountFlat=0,
        gratuityPct=15,
        gratuityFlat=0,
        overtimeHours=2,
        costRatioPct=65,
    ),
]


def test_the_js_price_chain_matches_python_with_travel_and_garage():
    """The editor quotes what the model charges, travel and garage time included."""
    import json

    from apps.reservations.models import Reservation

    out = _run(f"""
      const ed = make({{}});
      out.cases = {json.dumps(_PRICE_CASES)}.map((c) => {{
        const r = Object.assign({{ extras: [], vendorPayMode: "factor", affiliateCost: 0 }}, c);
        return [ed.resSubtotal(r), ed.resDiscount(r), ed.resDiscountedRate(r),
                ed.resOvertime(r), ed.resGratuity(r), ed.resTotal(r), ed.vendorPay(r),
                ed.resTravel(r), ed.resGarage(r)];
      }});
    """)
    for case, js in zip(_PRICE_CASES, out["cases"], strict=True):
        trip = Reservation(
            rate=Decimal(str(case["rate"])),
            hours=Decimal(str(case["hours"])),
            min_hours=Decimal(str(case["minHours"])),
            travel_hours=Decimal(str(case["travelHours"])),
            garage_hours=Decimal(str(case["garageHours"])),
            discount_pct=Decimal(str(case["discountPct"])),
            discount_flat=Decimal(str(case["discountFlat"])),
            gratuity_pct=Decimal(str(case["gratuityPct"])),
            gratuity_flat=Decimal(str(case["gratuityFlat"])),
            overtime_hours=Decimal(str(case["overtimeHours"])),
            cost_ratio_pct=Decimal(str(case["costRatioPct"])),
        )
        python = [
            trip.subtotal,
            trip.discount,
            trip.discounted_rate,
            trip.overtime_amount,
            trip.gratuity,
            trip.line_total,
            trip.vendor_pay,
            trip.travel_amount,
            trip.garage_amount,
        ]
        assert [round(x, 2) for x in js] == [float(x) for x in python], case


def test_apply_to_rate_spreads_the_cost_price_over_travel_and_garage():
    out = _run("""
      const ed = make({});
      ed.draft = { rate: 0, hours: "", minHours: 4, travelHours: 0.5, garageHours: 0.5,
                   affiliateCost: 650, costRatioPct: 65, vendorPayMode: "flat" };
      out.preview = ed.costPreview(ed.draft);
      ed.applyCostPrice();
      out.rate = ed.draft.rate;
    """)
    assert out["rate"] == 200
    assert out["preview"] == 1000


def test_the_price_step_has_travel_and_garage_boxes_and_lines():
    src = EDITOR.read_text()
    step = src[src.index('data-step="4"') :]
    assert 'x-model.number="draft.travelHours"' in step
    assert 'x-model.number="draft.garageHours"' in step
    breakdown = step[: step.index(">Subtotal<")]
    assert "'Travel time ' + " in breakdown and "'Garage time ' + " in breakdown
    assert "resTravel(draft) > 0" in breakdown and "resGarage(draft) > 0" in breakdown


def test_the_breakdown_names_the_base_fare_above_travel_and_garage():
    """With travel or garage time the lines must add up to the subtotal on screen, so the
    service hours get their own "Base fare" line (the quote page's label) above them."""
    src = EDITOR.read_text()
    step = src[src.index('data-step="4"') :]
    breakdown = step[: step.index(">Subtotal<")]
    assert ">Base fare<" in breakdown
    assert "money2(resServiceAmount(draft))" in breakdown
    assert breakdown.index(">Base fare<") < breakdown.index("'Travel time ' + ")
    assert 'x-show="resTravel(draft) > 0 || resGarage(draft) > 0"' in breakdown


def test_a_travel_time_error_opens_the_price_step():
    out = _run("""
      const ed = make({});
      out.step = ed.stepForError("travel and garage time must be between 0 and 24 hours");
    """)
    assert out["step"] == 4


def test_each_folded_row_shows_its_time():
    out = _route_run("""
      ed.draft.time = "16:00"; ed.draft.dropoffTime = "21:30";
      ed.draft.stops[2].time = "19:00";
      out.clocks = [0, 1, 2, 3].map((i) => ed.stopClock(i));
    """)
    assert out["clocks"] == ["16:00", "", "19:00", "21:30"]


def test_a_stop_error_from_the_server_opens_the_row_it_is_about():
    """Follow-up: a refused flight number on a middle row opens that row, not just step 3."""
    out = _run(
        """
      const ed = make({ reservations: ["""
        + _trip(tripType="hourly", stops=_ROUTE)
        + """] });
      ed.editReservation(7);
      Object.assign(ed.draft.stops[2], { airport: 5, airportCode: "IAD", flight: "UA9" });
      ed.goTo(4);
      nextResponse = { ok: false, status: 400, text: "flight number must be digits (up to 6)" };
      await ed.postReservation();
      out.flight = [ed.step, ed.openStop];
      ed.openStop = -1;
      ed.draft.stops[2].flight = "N12";
      ed.draft.stops[1].address = "";
      nextResponse = { ok: false, status: 400,
                       text: "a reservation needs at least a pickup and a drop-off" };
      await ed.postReservation();
      out.address = ed.openStop;
      ed.openStop = -1;
      nextResponse = { ok: false, status: 400, text: "unknown airport" };
      await ed.postReservation();
      out.airport = ed.openStop;
    """,
        helpers=("formatAddressLine",),
    )
    assert out == {"flight": [3, 2], "address": 1, "airport": 2}


def test_enter_with_results_and_none_highlighted_picks_the_first():
    out = _route_run(
        """
      const street = (line1) => ({ landmark_name: "", line1, city: "Washington", state: "DC",
                                    postal: "20006" });
      ed._stopResults[1] = { open: true, list: [street("800 16th St NW"), street("1 Elm St")],
                             active: -1 };
      ed.chooseStop(1, ed.stopRow(1).active);
      out.address = ed.draft.stops[1].address;
    """,
        stops=[{"address": "Dulles"}, {"address": ""}, {"address": "Home"}],
    )
    assert out["address"].startswith("800 16th St NW")


def test_the_minimum_note_says_hour_for_one_and_hours_otherwise():
    """It read "Minimum applies — billing 1 hrs" (and "1 hrs as directed")."""
    editor = EDITOR.read_text()
    assert "</span> hrs" not in editor
    phrase = "x-text=\"billedHours(draft) + (billedHours(draft) == 1 ? ' hour' : ' hours')\""
    assert editor.count(phrase) == 2


@pytest.mark.parametrize("field_id", ["f-res-vehicle", "f-res-airline"])
def test_vehicle_and_airline_dropdowns_escape_the_modal(client, agent, field_id):
    editor = _editor_html(client, agent)
    tag = editor[editor.rindex("<select", 0, editor.index(f'id="{field_id}"')) :].split(">", 1)[0]
    assert "data-dropdown-body" in tag


def test_price_box_shows_gratuity_and_extras_between_vendor_pay_and_you_keep():
    """The margin box must add up to the line total: vendor pay + greeter pay + passed
    through + you keep. A greeter's price is in what we keep, its pay a cost (Task 12)."""
    src = EDITOR.read_text()
    vendor = src.index("Vendor pay")
    keep = src.index("You keep")
    greeter = src.index(">Greeter pay<")
    label = src.index("Gratuity and extras (passed through)")
    assert vendor < greeter < label < keep
    assert 'x-text="money2(resGreeterPay(draft))"' in src[greeter:label]
    assert 'x-show="resGratuity(draft) + resExtras(draft) > 0"' in src[greeter:label]
    assert 'x-text="money2(resGratuity(draft) + resExtras(draft))"' in src[label:keep]


def test_the_price_summary_writes_every_amount_in_cents():
    """One money format in the summary (E2E U2): "$380.00" beside "$95.00", never a whole
    dollar figure next to cents."""
    src = EDITOR.read_text()
    step = src[src.index('data-step="4"') :]
    summary = step[step.index(">Subtotal<") - 2000 : step.index("You keep")]
    figures = re.findall(r'x-text="[^"]*?\b(money2?)\(', summary)
    assert figures and set(figures) == {"money2"}
