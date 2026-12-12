import re

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.contacts.models import Contact
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import HourlyReservationFactory, TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def agent(django_user_model):
    return django_user_model.objects.create_user(username="agent", password="pw")


def test_lead_list_requires_login(client):
    resp = client.get(reverse("lead_list"))
    assert resp.status_code == 302
    assert "/login" in resp.url


def test_lead_list_shows_lead_quote_number(client, agent):
    lead = LeadFactory(status=Lead.Status.QUOTED)
    client.force_login(agent)
    resp = client.get(reverse("lead_list"))
    assert resp.status_code == 200
    assert lead.quote_no.encode() in resp.content


def test_lead_list_filters_by_status(client, agent):
    LeadFactory(status=Lead.Status.NEW)
    quoted = LeadFactory(status=Lead.Status.QUOTED)
    client.force_login(agent)
    resp = client.get(reverse("lead_list"), {"status": "quoted"})
    leads = list(resp.context["leads"])
    assert quoted in leads
    assert all(lead.status == Lead.Status.QUOTED for lead in leads)


def test_lead_list_search_matches_contact_name(client, agent):
    match = LeadFactory(contact=ContactFactory(name="Wedding Wanda"))
    LeadFactory(contact=ContactFactory(name="Someone Else"))
    client.force_login(agent)
    resp = client.get(reverse("lead_list"), {"q": "wanda"})
    leads = list(resp.context["leads"])
    assert leads == [match]


def test_lead_list_search_matches_quote_number(client, agent):
    match = LeadFactory(contact=ContactFactory(name="Wedding Wanda"))
    LeadFactory(contact=ContactFactory(name="Someone Else"))
    client.force_login(agent)

    # quote_no is the computed "APC-{100000+pk}"; the bare number must find it.
    number = match.quote_no.split("-")[1]  # e.g. "100065"
    resp = client.get(reverse("lead_list"), {"q": number})
    assert list(resp.context["leads"]) == [match]

    # The "APC-" prefixed form works too.
    resp = client.get(reverse("lead_list"), {"q": match.quote_no})
    assert list(resp.context["leads"]) == [match]


def _status_tabs(html: str) -> dict[str, dict[str, str]]:
    """Each status tab's attributes (entities decoded), keyed by the status it carries."""
    from html.parser import HTMLParser

    tabs: dict[str, dict[str, str]] = {}

    class Tabs(HTMLParser):
        def handle_starttag(self, tag, attrs):
            found = dict(attrs)
            if "data-status-tab" in found:
                assert tag == "a", "a status tab is a real link, not an Alpine-driven button"
                tabs[found["data-status-tab"]] = found

    Tabs().feed(html)
    return tabs


def test_lead_list_status_tabs_are_links_that_keep_the_other_filters(client, agent):
    """The tabs used to set an Alpine value and submit in the same tick, so the request went
    out with the old status and no tab did anything. A link carries its own status."""
    from urllib.parse import parse_qs, urlsplit

    LeadFactory(status=Lead.Status.DRAFT)
    client.force_login(agent)
    resp = client.get(reverse("lead_list"), {"status": "quoted", "q": "wanda", "channel": "phone"})
    html = resp.content.decode()
    tabs = _status_tabs(html)
    assert list(tabs) == ["all", "new", "quoted", "engaged", "booked", "lost", "draft"]
    for status, attrs in tabs.items():
        query = parse_qs(urlsplit(attrs["href"]).query)
        assert query.get("status", [""]) == ["" if status == "all" else status], status
        assert query["q"] == ["wanda"], status
        assert query["channel"] == ["phone"], status
    assert tabs["quoted"].get("aria-current") == "page"
    assert "bg-charcoal" in tabs["quoted"]["class"]
    assert "aria-current" not in tabs["new"]
    assert "bg-charcoal" not in tabs["new"]["class"]
    # The channel select and the search box still submit the form, which keeps the status.
    assert re.search(r'<input type="hidden" name="status" value="quoted">', html)


def test_lead_list_drafts_tab_reaches_the_drafts(client, agent):
    draft = LeadFactory(status=Lead.Status.DRAFT)
    LeadFactory(status=Lead.Status.NEW)
    client.force_login(agent)
    tabs = _status_tabs(client.get(reverse("lead_list")).content.decode())
    assert tabs["all"].get("aria-current") == "page"
    resp = client.get(reverse("lead_list") + tabs["draft"]["href"])
    assert list(resp.context["leads"]) == [draft]


def test_lead_detail_shows_reservations_and_total(client, agent):
    lead = LeadFactory(status=Lead.Status.QUOTED)
    TransferReservationFactory(lead=lead, rate=200)
    TransferReservationFactory(lead=lead, rate=150)
    client.force_login(agent)
    resp = client.get(reverse("lead_detail", args=[lead.pk]))
    assert resp.status_code == 200
    assert resp.context["lead"] == lead
    assert resp.context["lead"].reservation_count == 2


def test_lead_detail_shows_hourly_rate_not_blank(client, agent):
    from decimal import Decimal

    lead = LeadFactory(status=Lead.Status.QUOTED)
    HourlyReservationFactory(lead=lead, rate=Decimal("295"))
    client.force_login(agent)
    resp = client.get(reverse("lead_detail", args=[lead.pk]))
    assert resp.status_code == 200
    content = resp.content.decode()
    assert "295" in content
    assert "$/hr" not in content


def test_lead_detail_404_for_missing(client, agent):
    client.force_login(agent)
    resp = client.get(reverse("lead_detail", args=[999999]))
    assert resp.status_code == 404


def test_lead_detail_shows_ledger_and_balances(client, agent):
    from decimal import Decimal

    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = LeadFactory(status=Lead.Status.BOOKED)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("1000.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="cap-x",
    )
    agent.can_manage_payments = True  # the totals and the journal need payments access
    agent.save(update_fields=["can_manage_payments"])
    client.force_login(agent)
    resp = client.get(reverse("lead_detail", args=[lead.pk]))
    assert resp.status_code == 200
    assert resp.context["balances"]["collected"] == Decimal("1000.00")
    assert resp.context["balances"]["remaining"] == Decimal("0.00")
    assert len(resp.context["ledger_entries"]) == 1


def test_lead_create_makes_lead_and_contact(client):
    client.force_login(UserFactory())
    resp = client.post(
        reverse("lead_create"),
        {
            "name": "Sarah Boyne",
            "company": "",
            "phone": "(703) 555-0148",
            "email": "sarah@example.com",
            "channel": "phone",
            "agent": "",
        },
    )
    assert resp.status_code == 302
    lead = Lead.objects.get()
    assert lead.contact.name == "Sarah Boyne"
    assert lead.channel == "phone"
    assert resp.url == reverse("lead_detail", args=[lead.pk])


def test_lead_create_dedupes_contact(client):
    # Stored in E.164 (the canonical form the app now writes); the POST below sends
    # the same number in raw display format, which normalizes to this and must dedupe.
    existing = ContactFactory(phone="+17035550148", email="sarah@example.com")
    client.force_login(UserFactory())
    client.post(
        reverse("lead_create"),
        {
            "name": "Sarah B",
            "phone": "(703) 555-0148",
            "email": "Sarah@Example.com",
            "channel": "website",
            "agent": "",
        },
    )
    assert Contact.objects.count() == 1
    assert Lead.objects.get().contact == existing


def test_lead_create_requires_name(client):
    client.force_login(UserFactory())
    resp = client.post(reverse("lead_create"), {"name": "", "channel": "website"})
    assert resp.status_code == 302
    assert Lead.objects.count() == 0


def test_lead_create_requires_login(client):
    resp = client.post(reverse("lead_create"), {"name": "X"})
    assert resp.status_code == 302
    assert "/login" in resp.url


def test_lead_update_writes_contact_and_lead(client):
    lead = LeadFactory(channel="website")
    agent = UserFactory()
    client.force_login(UserFactory())
    resp = client.post(
        reverse("lead_update", args=[lead.pk]),
        {
            "name": "New Name",
            "phone": "(202) 555-0001",
            "email": "n@example.com",
            "company": "Acme",
            "channel": "phone",
            "agent": str(agent.pk),
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    lead.refresh_from_db()
    lead.contact.refresh_from_db()
    assert lead.contact.name == "New Name"
    assert lead.contact.company.name == "Acme"
    assert lead.channel == "phone"
    assert lead.assigned_agent_id == agent.pk


def test_lead_update_clears_agent_when_blank(client):
    agent = UserFactory()
    lead = LeadFactory(assigned_agent=agent)
    client.force_login(UserFactory())
    client.post(reverse("lead_update", args=[lead.pk]), {"agent": ""})
    lead.refresh_from_db()
    assert lead.assigned_agent_id is None


def test_lead_update_requires_login(client):
    lead = LeadFactory()
    resp = client.post(reverse("lead_update", args=[lead.pk]), {"name": "x"})
    assert resp.status_code == 302


def test_mark_lost_sets_status_and_reason(client):
    lead = LeadFactory(status=Lead.Status.NEW)
    client.force_login(UserFactory())
    resp = client.post(reverse("lead_mark_lost", args=[lead.pk]), {"reason": "Booked elsewhere"})
    assert resp.status_code == 302
    lead.refresh_from_db()
    assert lead.status == Lead.Status.LOST
    assert lead.lost_reason == "Booked elsewhere"


def test_mark_lost_defaults_reason(client):
    lead = LeadFactory(status=Lead.Status.NEW)
    client.force_login(UserFactory())
    client.post(reverse("lead_mark_lost", args=[lead.pk]), {})
    lead.refresh_from_db()
    assert lead.lost_reason == "Marked lost"


def test_reopen_resets_to_new(client):
    lead = LeadFactory(status=Lead.Status.LOST, lost_reason="x")
    client.force_login(UserFactory())
    client.post(reverse("lead_reopen", args=[lead.pk]))
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW
    assert lead.lost_reason == ""


def test_lead_update_rejects_blank_name(client):
    lead = LeadFactory()
    original_name = lead.contact.name
    client.force_login(UserFactory())
    resp = client.post(reverse("lead_update", args=[lead.pk]), {"name": ""})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    lead.contact.refresh_from_db()
    assert lead.contact.name == original_name


def test_lead_update_rejects_invalid_email(client):
    lead = LeadFactory()
    original_email = lead.contact.email
    client.force_login(UserFactory())
    resp = client.post(reverse("lead_update", args=[lead.pk]), {"email": "nope"})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    lead.contact.refresh_from_db()
    assert lead.contact.email == original_email


def test_lead_create_refusal_names_the_field_by_its_label(client):
    """LEAD-02: the toast read "phone: Enter a valid phone number." — the raw field name."""
    from django.contrib.messages import get_messages

    client.force_login(UserFactory())
    resp = client.post(
        reverse("lead_create"),
        {"name": "Sarah Boyne", "phone": "12345", "email": "", "channel": "phone"},
    )
    (msg,) = [str(m) for m in get_messages(resp.wsgi_request)]
    assert msg.startswith("Phone: ")
    assert not Lead.objects.exists()


# --- LEAD-02: Change on the new-lead modal unlinks the customer AND their details -------

_UNLINK_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const fields = { name: "Tess", company: "Acme", phone: "+12025550141", email: "tess@x.test" };
const ctx = {
  fields,
  document: { getElementById: (id) => {
    const key = id.replace("nl-", "");
    return { get value() { return fields[key]; }, set value(v) { fields[key] = v; },
             focus() {} };
  } },
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(0, "utf8") + `
  const p = contactPicker({});
  p.$nextTick = (fn) => fn();
  p.selected = { name: "Tess" };
  // The phone is the picker's own state now (x-model on <phone-input>), not a DOM box.
  p.phone = fields.phone;
  p.unlink();
  fields.phone = p.phone;
`, ctx);
process.stdout.write(JSON.stringify(fields));
"""


def test_change_clears_the_linked_customers_details():
    """After Change, the old customer's email stayed in the box, so the new lead still
    matched that customer by email."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    js = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()
    start = js.index("function contactPicker(")
    source = js[start : js.index("window.contactPicker = contactPicker;", start)]
    result = subprocess.run(
        ["node", "-e", _UNLINK_HARNESS], input=source, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"name": "", "company": "", "phone": "", "email": ""}
