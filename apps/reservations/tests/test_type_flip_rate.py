"""Flipping a trip between Transfer and Hourly keeps the rate it was quoted at.

The flip used to re-apply today's vehicle rate card, so an old trip silently took a new
price. Now it only swaps the minimum hours; the rate card is for picking a vehicle.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()

# Today's card for vehicle 1. The saved trip below was quoted before it changed.
_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const { source, script } = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = {
  STOP_TYPE_LABELS: { pickup: "Pickup", dropoff: "Drop-off", stop: "Stop" },
  newStop: (type) => ({ type, address: "" }),
  positionType: (i, n) => (i === 0 ? "pickup" : i === n - 1 ? "dropoff" : "stop"),
  localDate: (d) => d.toISOString().slice(0, 10),
  Alpine: { store: () => ({ open: false }) },
};
vm.createContext(ctx);
const out = vm.runInContext(source + `
  const ed = reservationEditor({ vehicles: [{
    id: 1, name: "Sedan", rate: 250, hourlyMin: 4, transferMin: 2,
    travelHours: 1, garageHours: 1,
  }] });
  for (const name of ["syncVehicleSelect", "loadCoverage", "resetRoute", "resetSteps"]) {
    ed[name] = () => {};
  }
  const saved = (over) => ed.openDraft(Object.assign({
    id: 9, tripType: "transfer", vehicle: 1, rate: 100, hours: 0, minHours: 1,
    travelHours: 0, garageHours: 0, date: "", time: "", dropoffDate: "", dropoffTime: "",
    stops: [{ type: "pickup", address: "A" }, { type: "dropoff", address: "B" }],
  }, over || {}), 5);
  const pick = (id) => { ed.draft.vehicle = id; ed.applyVehicleRateCard(); };
  ${script}
  const d = ed.draft;
  ({
    type: d.tripType, rate: d.rate, min: d.minHours,
    travel: d.travelHours, garage: d.garageHours,
  });
`, ctx);
process.stdout.write(JSON.stringify(out));
"""


def _run(script: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    start = APP_JS.index("function reservationEditor(")
    source = APP_JS[start : APP_JS.index("window.reservationEditor = reservationEditor;", start)]
    # `${script}` is filled in here, so the trip under test reads as plain JS below.
    result = subprocess.run(
        ["node", "-e", _HARNESS],
        input=json.dumps({"source": source, "script": script}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_opening_a_trip_changes_no_price_field():
    assert _run("saved();") == {"type": "transfer", "rate": 100, "min": 1, "travel": 0, "garage": 0}


def test_a_flip_swaps_the_minimum_and_keeps_the_rate():
    assert _run('saved(); ed.setDraftType("hourly");') == {
        "type": "hourly",
        "rate": 100,
        "min": 4,
        "travel": 0,
        "garage": 0,
    }


def test_flipping_back_restores_the_trips_own_minimum():
    out = _run('saved(); ed.setDraftType("hourly"); ed.setDraftType("transfer");')
    assert (out["rate"], out["min"]) == (100, 1)


def test_a_trip_on_a_retired_vehicle_keeps_its_minimum():
    """Not in the list, so there is no card to read: 0 would price the trip at $0."""
    out = _run('saved({ vehicle: 99 }); ed.setDraftType("hourly");')
    assert (out["rate"], out["min"]) == (100, 1)


def test_a_trip_with_no_vehicle_has_no_minimum():
    out = _run('saved({ vehicle: "" }); ed.setDraftType("hourly");')
    assert (out["rate"], out["min"]) == (100, 0)


def test_a_rate_typed_on_a_new_trip_survives_a_flip():
    out = _run('ed.newReservation(); ed.draft.rate = 120; ed.setDraftType("hourly");')
    assert (out["rate"], out["min"], out["travel"]) == (120, 4, 1)


def test_the_last_trip_opened_does_not_lend_its_minimum_to_a_new_one():
    out = _run(
        'saved(); ed.newReservation(); ed.setDraftType("hourly"); ed.setDraftType("transfer");'
    )
    assert (out["rate"], out["min"]) == (250, 2)


def test_picking_a_vehicle_still_applies_the_whole_card():
    assert _run("saved(); pick(1);") == {
        "type": "transfer",
        "rate": 250,
        "min": 2,
        "travel": 1,
        "garage": 1,
    }


def test_a_repicked_vehicle_keeps_todays_card_through_a_flip_and_back():
    """Re-picking takes the whole card, so the minimum the trip opened with is history."""
    flips = 'ed.setDraftType("hourly"); ed.setDraftType("transfer");'
    out = _run(f"saved(); pick(1); {flips}")
    assert (out["rate"], out["min"]) == (250, 2)
