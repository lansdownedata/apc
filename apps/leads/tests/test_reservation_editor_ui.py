"""Contract for the reservation editor's date/time controls.

The customer-facing booking widget picks dates and times with flatpickr, themed in
`static/css/app.css`. The portal editor used native `<input type=date|time>`, which
renders OS chrome (`mm/dd/yyyy`, `--:-- --`) and ignores the theme. These tests pin
the editor to the same picker, and the two shells to the same flatpickr build, so
the portal can't drift back to native controls or to a different version.
"""

import re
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
const calls = { confirm: [], alert: [], toast: [] };
let nextResponse = { ok: true, status: 200, text: "" };
const ctx = {
  calls,
  JSON, Math, Number, String, Date, Promise, Object, Array, isNaN,
  document: { getElementById: () => null },
  getCookie: () => "token",
  localDate: (d) => d.toISOString().slice(0, 10),
  time12: (t) => t,
  fetch: () => Promise.resolve({
    ok: nextResponse.ok, status: nextResponse.status, redirected: false,
    text: () => Promise.resolve(nextResponse.text),
  }),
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


def _run(scenario: str) -> dict:
    import json
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    source = APP_JS.read_text()
    start = source.index("function reservationEditor(")
    body = source[start : source.index("window.reservationEditor = reservationEditor;", start)]
    result = subprocess.run(
        ["node", "-e", _HARNESS.replace("SCENARIO", scenario)],
        input=body,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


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
      const ed = make({{ reservations: [{_trip(date="", time="")}] }});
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
      const ed = make({{ reservations: [{_trip()}] }});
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
