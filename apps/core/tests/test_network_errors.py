"""Staff screens never show the browser's raw "Failed to fetch".

A request that never reaches the server rejects `fetch` with a TypeError worded by the
browser ("Failed to fetch", "Load failed", "NetworkError when attempting to fetch
resource."). About forty catch blocks in app.js print `e.message`, so staff saw those words
on Charge card, Add card, the assign drawer and the rest. app.js rewrites that one case where
fetch is defined. Runs the real `static/js/app.js` in node on a small DOM shim.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

_HARNESS = r"""
const vm = require("vm");
const fs = require("fs");
const noop = () => {};
const ctx = {
  console,
  setTimeout, clearTimeout, URLSearchParams, Promise, Error, TypeError, JSON,
  document: { addEventListener: noop, querySelectorAll: () => [], getElementById: () => null,
              cookie: "" },
  customElements: { define: noop },
  HTMLElement: class {},
  localStorage: { getItem: () => null, setItem: noop },
  sessionStorage: { getItem: () => null, setItem: noop },
};
ctx.window = ctx;
vm.createContext(ctx);
// The browser's own fetch, defined in the page's realm like the real one.
vm.runInContext(`
  window.fetch = (url) => url === "/down/"
    ? Promise.reject(new TypeError("Failed to fetch"))
    : url === "/abort/"
      ? Promise.reject(
          Object.assign(new Error("The user aborted a request."), { name: "AbortError" }))
      : Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
`, ctx);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
(async () => {
  const out = {};
  for (const url of ["/down/", "/abort/", "/up/"]) {
    try {
      const r = await vm.runInContext(`fetch(${JSON.stringify(url)})`, ctx);
      out[url] = { ok: r.ok };
    } catch (e) {
      out[url] = { message: e.message, network: !!e.network, name: e.name };
    }
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def results():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-e", _HARNESS, str(ROOT / "static" / "js" / "app.js")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_dropped_connection_is_explained_in_plain_words(results):
    down = results["/down/"]
    assert "Failed to fetch" not in down["message"]
    assert down["message"].startswith("We couldn't reach the server.")
    # Staff can't know whether the server acted before the line dropped.
    assert "reload" in down["message"]
    assert down["network"] is True


def test_other_failures_and_answers_pass_through_unchanged(results):
    assert results["/abort/"] == {
        "message": "The user aborted a request.",
        "network": False,
        "name": "AbortError",
    }
    assert results["/up/"] == {"ok": True}
