"""Take payment → Charge card: ask first, then say what happened after the reload.

The card on file was charged on the first click, and the page reloaded with no word of
whether money moved. Now the click opens a confirm naming the amount and the card, and the
result comes back as a toast (a Django message tagged `toast`, see
components/flash_messages.html) on the reloaded page, wherever it is scrolled.
"""

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import services
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def cashier(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


def _plan():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    return PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal("1000.00"),
        stripe_customer_id="cus_1",
        stripe_payment_method_id="pm_1",
        card_brand="visa",
        card_last4="4242",
    )


def _toasts(client, lead) -> str:
    html = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    start = html.find('<template id="flash-messages">')
    return html[start : html.find("</template>", start)] if start >= 0 else ""


def test_a_card_on_file_charge_says_what_it_charged(cashier):
    plan = _plan()
    charge = ChargeFactory(
        plan=plan,
        kind=Charge.Kind.BALANCE,
        amount=Decimal("150.00"),
        status=Charge.Status.SUCCEEDED,
        card_brand="visa",
        card_last4="4242",
    )
    with patch.object(services, "charge_saved_card", return_value=charge):
        resp = cashier.post(reverse("order_charge_saved", args=[plan.lead.pk]), {"amount": "150"})

    assert resp.json()["ok"] is True
    toasts = _toasts(cashier, plan.lead)
    assert '<p data-level="success">Charged $150.00 to Visa ••••4242.</p>' in toasts


def test_a_declined_card_says_so(cashier):
    plan = _plan()
    charge = ChargeFactory(
        plan=plan,
        kind=Charge.Kind.BALANCE,
        amount=Decimal("150.00"),
        status=Charge.Status.FAILED,
        failure_reason="Your card has insufficient funds.",
    )
    with patch.object(services, "charge_saved_card", return_value=charge):
        cashier.post(reverse("order_charge_saved", args=[plan.lead.pk]), {"amount": "150"})

    toasts = _toasts(cashier, plan.lead)
    assert (
        '<p data-level="error">The card was declined: Your card has insufficient funds.</p>'
        in toasts
    )
    assert "Charged" not in toasts


def test_a_new_card_charge_says_what_it_charged(cashier):
    plan = _plan()
    charge = ChargeFactory(
        plan=plan,
        kind=Charge.Kind.BALANCE,
        amount=Decimal("75.50"),
        status=Charge.Status.SUCCEEDED,
        card_brand="mastercard",
        card_last4="4444",
        stripe_payment_intent_id="pi_1",
    )
    with patch.object(services, "record_payment", return_value=charge):
        cashier.post(
            reverse("order_admin_complete", args=[plan.lead.pk]), {"payment_intent_id": "pi_1"}
        )

    assert "Charged $75.50 to Mastercard ••••4444." in _toasts(cashier, plan.lead)


def test_the_payment_element_completes_only_an_intent_this_order_opened(cashier):
    """A Payment element confirm reconciles the intent its own order opened. Any other id —
    another order's, or one nobody here opened — is refused before anything is recorded."""
    plan = _plan()
    other = _plan()
    ChargeFactory(plan=other, kind=Charge.Kind.BALANCE, stripe_payment_intent_id="pi_other")

    with patch.object(services, "record_payment") as record:
        for pi in ("pi_unknown", "pi_other"):
            resp = cashier.post(
                reverse("order_admin_complete", args=[plan.lead.pk]), {"payment_intent_id": pi}
            )
            assert resp.status_code == 400
            assert resp.json() == {"ok": False, "error": "Unknown payment."}

    record.assert_not_called()
    assert not plan.charges.exists()


def test_a_refused_charge_leaves_no_message(cashier):
    plan = _plan()
    with patch.object(
        services, "charge_saved_card", side_effect=services.PaymentError("No card on file.")
    ):
        resp = cashier.post(reverse("order_charge_saved", args=[plan.lead.pk]), {"amount": "1"})

    assert resp.json()["ok"] is False
    assert "Charged" not in _toasts(cashier, plan.lead)


_CONFIRM_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const calls = { confirm: [], posts: [], reloads: 0 };
const ctx = {
  calls,
  window: { location: { href: "/", reload: () => { calls.reloads += 1; } } },
  Alpine: { store: (name) => (name === "modal" ? { confirm: (o) => calls.confirm.push(o) } : {}) },
  postForm: async (url, body) => { calls.posts.push([url, body]); return { ok: true }; },
};
vm.createContext(ctx);
const pay = vm.runInContext(fs.readFileSync(0, "utf8") + `
  const pay = adminCardPay({ chargeSavedUrl: "/charge/", hasCard: true,
                             cardBrand: "visa", cardLast4: "4242", remaining: "150.00" });
  pay.amount = "150";
  pay;
`, ctx);
(async () => {
  await pay.charge();
  const before = calls.posts.length;
  const opts = calls.confirm[0];
  await opts.onConfirm();
  process.stdout.write(JSON.stringify({
    before, title: opts.title, message: opts.message, confirmText: opts.confirmText,
    posts: calls.posts, reloads: calls.reloads,
  }));
})();
"""


def test_charging_the_card_on_file_asks_first_naming_amount_and_card():
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    js = (ROOT / "static" / "js" / "app.js").read_text()
    start = js.index("function adminCardPay(")
    source = js[start : js.index("window.adminCardPay", start)]
    result = subprocess.run(
        ["node", "-e", _CONFIRM_HARNESS], input=source, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["before"] == 0  # nothing is charged until the confirm
    assert "$150.00" in out["title"] + out["message"]
    assert "Visa ••••4242" in out["message"]
    assert out["confirmText"] == "Charge $150.00"
    assert out["posts"] == [["/charge/", {"amount": "150"}]]
    assert out["reloads"] == 1
