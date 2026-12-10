"""The trip import's endpoints and pages (APC-144). Same access as adding a trip by hand."""

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from openpyxl import load_workbook

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.dispatch.factories import FarmInRequestFactory
from apps.imports import trips
from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead

from .trip_helpers import _resolved, _row, _upload, _workbook

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def agent(client):
    user = UserFactory(role=User.Role.AGENT)
    client.force_login(user)
    return user


def _file(rows, name="trips.xlsx"):
    buf = io.BytesIO(_workbook(rows))
    buf.name = name
    return buf


def _trip_urls(lead, run):
    return [
        ("get", reverse("import_trips_template")),
        ("post", reverse("import_trips_upload", args=[lead.pk])),
        ("get", reverse("import_run", args=[run.pk])),
        ("post", reverse("import_resolve", args=[run.pk])),
        ("post", reverse("import_apply", args=[run.pk])),
        ("get", reverse("import_errors", args=[run.pk])),
    ]


def test_trip_endpoints_send_anonymous_users_to_sign_in(client, lead):
    run = ImportRunFactory(screen=ImportRun.Screen.TRIPS, lead=lead)
    for method, url in _trip_urls(lead, run):
        response = getattr(client, method)(url)
        assert response.status_code == 302, url
        assert "/login/" in response["Location"]


def test_an_agent_can_import_trips_but_not_open_a_contacts_run(client, agent, lead, sedan, lookups):
    template = client.get(reverse("import_trips_template"))
    assert template.status_code == 200
    assert template["Content-Disposition"].endswith('trips-template.xlsx"')
    response = client.post(
        reverse("import_trips_upload", args=[lead.pk]), {"file": _file([_row()])}
    )
    assert response.status_code == 200, response.content
    run = ImportRun.objects.get(screen=ImportRun.Screen.TRIPS)
    assert (run.lead, run.user) == (lead, agent)
    assert response.json() == {"ok": True, "url": reverse("import_run", args=[run.pk])}
    assert client.get(reverse("import_run", args=[run.pk])).status_code == 200
    contacts = ImportRunFactory(screen=ImportRun.Screen.CONTACTS)
    assert client.get(reverse("import_run", args=[contacts.pk])).status_code == 403


@pytest.mark.parametrize("closed", ["lost", "farm_in"])
def test_upload_refuses_lost_and_gnet_orders(client, agent, sedan, closed):
    lead = LeadFactory(status=Lead.Status.LOST) if closed == "lost" else LeadFactory()
    if closed == "farm_in":
        FarmInRequestFactory(lead=lead)
    response = client.post(
        reverse("import_trips_upload", args=[lead.pk]), {"file": _file([_row()])}
    )
    assert response.status_code == 400
    assert response.json()["error"] == trips.ORDER_CLOSED
    assert not ImportRun.objects.exists()


def test_upload_of_a_file_it_cannot_read_is_a_failed_run(client, agent, lead):
    response = client.post(
        reverse("import_trips_upload", args=[lead.pk]), {"file": _file([_row()], name="t.csv")}
    )
    assert response.status_code == 400
    run = ImportRun.objects.get()
    assert (run.status, run.lead) == (ImportRun.Status.FAILED, lead)


def test_run_page_polls_while_addresses_are_checked(client, agent, lead, sedan, lookups):
    run = _upload(lead, [_row()], user=agent)
    body = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert reverse("import_resolve", args=[run.pk]) in body
    assert "Checking addresses" in body
    while trips.resolve_batch(run.pk)["pending"]:
        pass
    body = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert "Checking addresses" not in body


def test_run_page_lists_errors_first_and_says_what_confirm_adds(
    client, agent, lead, sedan, lookups
):
    run = _resolved(lead, [_row(), _row(Vehicle="Hovercraft")], user=agent)
    body = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert body.index('data-section="errors"') < body.index('data-section="trips"')
    assert "Unknown vehicle &quot;Hovercraft&quot;" in body
    assert "Adds 1 trip, order total goes from $0.00 to $175.00." in body
    assert "14:30 EST" in body or "14:30 EDT" in body
    assert "The Willard" in body
    assert reverse("lead_detail", args=[lead.pk]) in body


def test_resolve_and_apply_answer_json(client, agent, lead, sedan, lookups):
    run = _upload(lead, [_row()], user=agent)
    assert client.post(reverse("import_resolve", args=[run.pk])).json() == {
        "pending": 0,
        "done": True,
        "wait": 0,
    }
    result = client.post(reverse("import_apply", args=[run.pk])).json()
    assert result == {"done": True, "applied": 1, "remaining": 0}
    assert lead.reservations.count() == 1
    again = client.post(reverse("import_apply", args=[run.pk]))
    assert again.status_code == 400
    assert again.json()["error"] == "This import was already applied."
    body = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert "1 trip added" in body


def test_the_old_confirm_endpoint_refuses_trip_runs(client, lead):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    run = ImportRunFactory(screen=ImportRun.Screen.TRIPS, lead=lead)
    assert client.post(reverse("import_confirm", args=[run.pk])).status_code == 404


def test_errors_workbook_lists_the_rows_not_added(client, agent, lead, sedan, lookups):
    run = _resolved(lead, [_row(), _row(Vehicle="Hovercraft")], user=agent)
    response = client.get(reverse("import_errors", args=[run.pk]))
    sheet = load_workbook(io.BytesIO(response.content))["Trips"]
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0][-1] == "Reason"
    assert rows[1][4] == "Hovercraft"
    assert rows[1][-1] == 'Unknown vehicle "Hovercraft"'
    assert len(rows) == 2


def test_import_menu_on_the_quote_and_order_pages(client, agent):
    upload = "import_trips_upload"
    lead = LeadFactory()
    assert (
        reverse(upload, args=[lead.pk])
        in client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    )
    booked = LeadFactory(status=Lead.Status.BOOKED)
    body = client.get(reverse("order_detail", args=[booked.pk])).content.decode()
    assert reverse(upload, args=[booked.pk]) in body
    assert reverse("import_trips_template") in body


@pytest.mark.parametrize("closed", ["lost", "farm_in"])
def test_no_import_menu_on_lost_or_gnet_orders(client, agent, closed):
    lead = LeadFactory(status=Lead.Status.LOST) if closed == "lost" else LeadFactory()
    if closed == "farm_in":
        FarmInRequestFactory(lead=lead)
    body = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert reverse("import_trips_upload", args=[lead.pk]) not in body


def test_history_names_the_order(client, lead, sedan, lookups):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    run = _resolved(lead, [_row()])
    trips.apply_batch(run.pk, user=run.user)
    body = client.get(reverse("import_history")).content.decode()
    assert f"1 trip added to {lead.quote_no}" in body
    body = client.get(reverse("import_history"), {"screen": "trips"}).content.decode()
    assert lead.quote_no in body


_TRIP_IMPORT_HARNESS = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
const calls = [];
let reloads = 0;
const alerts = [];
const replies = input.replies.slice();
global.window = { location: { reload: () => { reloads += 1; } } };
global.getCookie = () => "token";
global.uploadProblem = () => null;
const waits = [];
global.setTimeout = (fn, ms) => { if (ms) waits.push(ms); fn(); };
global.Alpine = { store: () => ({ alert: (a) => alerts.push(a), confirm: () => {} }) };
global.fetch = async (url) => {
  calls.push(url);
  const [status, body] = replies.shift();
  return {
    ok: status < 400, status,
    headers: { get: () => "application/json" },
    json: async () => body,
  };
};
eval(input.source);
const page = tripImport({ pending: 0, resolveUrl: "/resolve/", applyUrl: "/apply/" });
const run = input.action === "apply" ? page.apply() : page.resolve();
Promise.race([run, new Promise((r) => setImmediate(r))]).then(() => {
  process.stdout.write(JSON.stringify({ calls, reloads, alerts, waits, failed: page.failed }));
});
"""


def _trip_import(action, replies):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    app_js = (Path(__file__).resolve().parents[3] / "static/js/app.js").read_text()
    source = re.search(r"function tripImport\(opts\) \{.*?\n\}\n", app_js, re.S).group(0)
    result = subprocess.run(
        ["node", "-e", _TRIP_IMPORT_HARNESS],
        input=json.dumps({"source": source, "action": action, "replies": replies}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_page_adds_in_batches_until_done_then_reloads():
    out = _trip_import(
        "apply",
        [[200, {"done": False, "applied": 1, "remaining": 1}], [200, {"done": True}]],
    )
    assert out["calls"] == ["/apply/", "/apply/"]
    assert out["reloads"] == 1


def test_a_refused_add_shows_the_servers_sentence():
    out = _trip_import("apply", [[400, {"error": "This import was already applied."}]])
    assert out["reloads"] == 0
    assert out["alerts"][0]["message"] == "This import was already applied."


def test_the_page_checks_addresses_until_none_are_pending():
    out = _trip_import(
        "resolve", [[200, {"pending": 3, "done": False}], [200, {"pending": 0, "done": True}]]
    )
    assert out["calls"] == ["/resolve/", "/resolve/"]
    assert out["reloads"] == 1


def test_the_page_waits_when_the_lookup_service_is_busy():
    out = _trip_import(
        "resolve",
        [[200, {"pending": 1, "done": False, "wait": 5}], [200, {"pending": 0, "done": True}]],
    )
    assert out["waits"] == [5000]
    assert out["reloads"] == 1
