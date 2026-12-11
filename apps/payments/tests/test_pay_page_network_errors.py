"""The customer pay page never shows the browser's raw "Failed to fetch".

A dropped connection rejects `fetch` with a TypeError whose text is the browser's
("Failed to fetch", "Load failed", "NetworkError when attempting to fetch resource."),
and the page printed it as is. What the customer needs to know depends on the step:
before Stripe confirms, nothing was charged; after it confirms, the card WAS charged and
only our record of it failed (the webhook and the reconcile cron finish it), so they must
not pay again. Runs the real `static/js/stripe-pay.js` in node on a small DOM shim.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const FAIL_AT = process.argv[1];
let clicked = null;
const el = (extra) => Object.assign({ textContent: "", disabled: false, value: "Ada Lovelace",
  classList: { toggle() {} }, addEventListener(type, fn) { if (type === "click") clicked = fn; },
  querySelector() { return el(); }, }, extra || {});
const errorEl = el();
const button = el();
const stripeObj = {
  elements: () => ({ create: () => ({ mount() {}, on() {}, update() {}, clear() {} }) }),
  confirmCardPayment: async () => {
    if (FAIL_AT === "stripe") return { error: { message: "Your card was declined." } };
    return { paymentIntent: { id: "pi_1" } };
  },
};
let posts = 0;
const ctx = {
  window: { location: { assign() {} } },
  document: { cookie: "", getElementById: () => null },
  URLSearchParams,
  Stripe: () => stripeObj,
  fetch: async (url) => {
    posts += 1;
    if (url === "/" + FAIL_AT + "/") throw new TypeError("Failed to fetch");
    return { ok: true, json: async () => ({ ok: true, client_secret: "cs_1" }) };
  },
};
ctx.window.window = ctx.window;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(0, "utf8"), ctx);
vm.runInContext("this.apcPay = window.apcPay;", ctx);
ctx.window.apcPay.mount({ pk: "pk_test", mountEl: el(), button, errorEl,
  intentUrl: "/intent/", completeUrl: "/complete/", returnUrl: "/done/" });
clicked();
const report = () => ({ error: errorEl.textContent, disabled: button.disabled });
setTimeout(() => process.stdout.write(JSON.stringify(report())), 50);
"""


def _run(fail_at: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    source = (ROOT / "static" / "js" / "stripe-pay.js").read_text()
    result = subprocess.run(
        ["node", "-e", _HARNESS, fail_at],
        input=source,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_losing_the_connection_before_paying_says_nothing_was_charged():
    out = _run("intent")
    error = out["error"]
    assert out["disabled"] is False  # nothing happened: they can try again
    assert "Failed to fetch" not in error
    assert error == (
        "We couldn't reach our server. Check your connection and try again. "
        "Your card was not charged."
    )


def test_losing_the_connection_after_stripe_charged_says_not_to_pay_again():
    out = _run("complete")
    error = out["error"]
    assert out["disabled"] is True  # Pay stays off: a second click would pay twice
    assert "Failed to fetch" not in error
    assert "not charged" not in error
    assert error == (
        "Your card was accepted, but we couldn't reach our server to confirm it. "
        "Please don't pay again; it will show on your quote shortly."
    )


def test_a_stripe_decline_is_shown_as_stripe_words_it():
    assert _run("stripe")["error"] == "Your card was declined."
