"""`<phone-input>`: the one phone field (feedback wave D).

A custom element defined in static/js/app.js that wraps intl-tel-input, so a plain Django
form (through the hidden input it renders) and an Alpine `x-model` (through its `value`
property and its own `input` / `change` events) get the same US-default country picker
and formatting with no per-page glue.

There is no browser test runner in the repo, so the element's behaviour runs here under
node against the real source, on a small DOM shim (bubbling and capture, custom element
upgrade, connect and disconnect) and a stand-in for intl-tel-input that fires the events
the real 29.1.2 build fires (read from its published source: a synthetic `input`
CustomEvent with `{isSetNumber}` from setNumber() and `{isCountryChange}` from a country
pick, plus `countrychange` and `open:` / `close:countryselector`). Alpine's own x-model
cannot run without a real DOM: what it relies on (a CustomEvent whose `detail` is the
value, and a `value` setter) is pinned here, and the binding itself was checked in a
browser.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from django.template.loader import render_to_string

ROOT = Path(__file__).resolve().parents[3]
APP_JS = ROOT / "static" / "js" / "app.js"

# intl-tel-input 29.1.2's option names (the `defaults` object in dist/js/intlTelInput.js).
# Anything else is logged as "Unknown option" and ignored, which is what happened to the
# old `fixDropdownWidth` / `autoPlaceholder` after the library renamed them.
ITI_29_OPTIONS = {
    "countrySelectorMode",
    "allowedNumberTypes",
    "allowNumberExtensions",
    "allowPhonewords",
    "containerClass",
    "countryNameLocale",
    "countryNameOverrides",
    "countryOrder",
    "countrySearch",
    "customPlaceholder",
    "dropdownAlwaysOpen",
    "dropdownParent",
    "excludeCountries",
    "matchDropdownWidth",
    "formatAsYouType",
    "hiddenInputs",
    "uiTranslations",
    "initialCountry",
    "initialCountryLookup",
    "loadUtils",
    "numberDisplayFormat",
    "onlyCountries",
    "placeholderNumberPolicy",
    "placeholderNumberType",
    "searchInputClass",
    "separateDialCode",
    "strictRejectAnimation",
    "showFlags",
    "strictMode",
}

_HARNESS = r"""
const vm = require("vm");
const fs = require("fs");
const src = fs.readFileSync(0, "utf8");

/* ---- a small DOM: enough tree, events and custom-element lifecycle for the element */
class Ev {
  constructor(type, init = {}) {
    Object.assign(this, { type, bubbles: !!init.bubbles, cancelable: !!init.cancelable,
      key: init.key, relatedTarget: init.relatedTarget || null, defaultPrevented: false,
      target: null, currentTarget: null, _stop: false, _now: false });
  }
  stopPropagation() { this._stop = true; }
  stopImmediatePropagation() { this._stop = this._now = true; }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
}
class CustomEv extends Ev {
  constructor(type, init = {}) {
    super(type, init);
    this.detail = init.detail === undefined ? null : init.detail;
  }
}
class Nd {
  constructor() { this.parentNode = null; this.childNodes = []; this._ls = []; }
  addEventListener(type, fn, opts) {
    const capture = opts === true || !!(opts && opts.capture);
    if (opts && opts.signal) {
      if (opts.signal.aborted) return;
      opts.signal.addEventListener("abort", () => this.removeEventListener(type, fn, opts));
    }
    this._ls.push({ type, fn, capture });
  }
  removeEventListener(type, fn, opts) {
    const capture = opts === true || !!(opts && opts.capture);
    this._ls = this._ls.filter((l) => !(l.type === type && l.fn === fn && l.capture === capture));
  }
  dispatchEvent(ev) {
    ev.target = this;
    const path = [];
    for (let n = this.parentNode; n; n = n.parentNode) path.push(n);
    if (this.isConnected) path.push(win);
    const fire = (node, phase) => {
      ev.currentTarget = node;
      for (const l of [...node._ls]) {
        if (l.type !== ev.type) continue;
        if ((phase === 1 && !l.capture) || (phase === 3 && l.capture)) continue;
        l.fn.call(node, ev);
        if (ev._now) return;
      }
    };
    for (const n of [...path].reverse()) { fire(n, 1); if (ev._stop) return !ev.defaultPrevented; }
    fire(this, 2);
    if (ev.bubbles && !ev._stop) for (const n of path) { fire(n, 3); if (ev._stop) break; }
    return !ev.defaultPrevented;
  }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === doc; }
  contains(node) {
    for (let n = node; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  get children() { return this.childNodes; }
  get firstElementChild() { return this.childNodes[0] || null; }
  appendChild(child) {
    const moved = child.parentNode;
    if (moved) moved._detach(child);
    child.parentNode = this;
    this.childNodes.push(child);
    if (this.isConnected) eachIn(child, (n) => n._up && n.connectedCallback());
    return child;
  }
  before(node) {
    const p = this.parentNode;
    if (node.parentNode) node.parentNode._detach(node);
    node.parentNode = p;
    p.childNodes.splice(p.childNodes.indexOf(this), 0, node);
  }
  _detach(child) {
    const was = child.isConnected;
    this.childNodes.splice(this.childNodes.indexOf(child), 1);
    child.parentNode = null;
    if (was) eachIn(child, (n) => n.disconnectedCallback && n._up && n.disconnectedCallback());
  }
  remove() { if (this.parentNode) this.parentNode._detach(this); }
  querySelectorAll(sel) {
    const out = [];
    for (const c of this.childNodes) eachIn(c, (n) => n.matches(sel) && out.push(n));
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
const eachIn = (node, fn) => { fn(node); for (const c of [...node.childNodes]) eachIn(c, fn); };
class El extends Nd {
  constructor(tag) {
    super();
    this.localName = tag; this.tagName = tag.toUpperCase(); this._attrs = new Map();
    this._value = "";
    const self = this;
    this.classList = {
      _get: () => (self.getAttribute("class") || "").split(/\s+/).filter(Boolean),
      contains(c) { return this._get().includes(c); },
      add(c) {
        const l = this._get();
        if (!l.includes(c)) self.setAttribute("class", [...l, c].join(" "));
      },
      remove(c) { self.setAttribute("class", this._get().filter((x) => x !== c).join(" ")); },
      toggle(c, force) {
        const on = force === undefined ? !this.contains(c) : force;
        on ? this.add(c) : this.remove(c);
        return on;
      },
    };
  }
  get attributes() { return [...this._attrs].map(([name, value]) => ({ name, value })); }
  getAttribute(n) { return this._attrs.has(n) ? this._attrs.get(n) : null; }
  hasAttribute(n) { return this._attrs.has(n); }
  setAttribute(n, v) {
    const old = this.getAttribute(n);
    this._attrs.set(n, String(v));
    this._shimAttr(n, old, String(v));
  }
  removeAttribute(n) {
    const old = this.getAttribute(n);
    this._attrs.delete(n);
    this._shimAttr(n, old, null);
  }
  toggleAttribute(n, force) {
    const on = force === undefined ? !this.hasAttribute(n) : force;
    on ? this.setAttribute(n, "") : this.removeAttribute(n);
    return on;
  }
  _shimAttr(n, old, v) {
    const C = this._up && this.constructor;
    if (C && (C.observedAttributes || []).includes(n)) this.attributeChangedCallback(n, old, v);
  }
  get id() { return this.getAttribute("id") || ""; }
  get className() { return this.getAttribute("class") || ""; }
  get type() {
    return this.getAttribute("type") || (this.localName === "input" ? "text" : undefined);
  }
  get name() { return this.getAttribute("name") || ""; }
  get disabled() { return this.hasAttribute("disabled"); }
  set disabled(v) { this.toggleAttribute("disabled", !!v); }
  focus() { doc.activeElement = this; }
  get dataset() { return this._dataset || (this._dataset = {}); }
  matches(sel) {
    return sel.split(",").map((s) => s.trim()).some((s) =>
      s.startsWith(".") ? this.classList.contains(s.slice(1))
      : s.startsWith("[") ? this.hasAttribute(s.slice(1, -1))
      : this.localName === s.toLowerCase());
  }
  closest(sel) {
    for (let n = this; n && n.matches; n = n.parentNode) if (n.matches(sel)) return n;
    return null;
  }
}
/* `value` is an <input> property only, as in a browser: set on any other element before it
   is upgraded, it lands as a plain own property. */
class InputEl extends El {
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
}

/* The HTMLElement constructor hands back the element being upgraded, as browsers do, so
   an element created before define() becomes the class's instance in place. */
const registry = new Map();
let upgrading = null;
class HTMLEl extends El {
  constructor() {
    if (upgrading) { const el = upgrading; upgrading = null; el._up = true; return el; }
    super([...registry].find(([, C]) => C === new.target)[0]);
    this._up = true;
  }
}
const upgrade = (el, C) => {
  Object.setPrototypeOf(el, C.prototype);
  upgrading = el;
  new C();
  for (const n of C.observedAttributes || []) {
    if (el.hasAttribute(n)) el.attributeChangedCallback(n, null, el.getAttribute(n));
  }
  if (el.isConnected) el.connectedCallback();
};
const customElements = {
  define(name, C) {
    registry.set(name, C);
    const found = [];
    eachIn(doc, (n) => n.localName === name && !n._up && found.push(n));
    found.forEach((el) => upgrade(el, C));
  },
  get: (name) => registry.get(name),
};
const doc = new Nd();
doc.body = new El("body");
doc.appendChild(doc.body);
doc.activeElement = doc.body;
doc.createElement = (tag) => (registry.has(tag) ? new (registry.get(tag))()
  : tag === "input" ? new InputEl(tag) : new El(tag));
const win = new Nd();

/* ---- intl-tel-input stand-in: the 29.1.2 events and the parts of its API the element uses */
const iti = { made: [], destroyed: 0, setNumber: 0, closed: 0, disabled: [] };
const fire = (el, type, detail) =>
  el.dispatchEvent(new CustomEv(type, { bubbles: true, cancelable: true, detail }));
function intlTelInput(input, options) {
  const st = { country: "us", open: false, active: true };
  const digits = (s) => s.replace(/\D/g, "");
  const fmt = (n) => {
    const d = digits(n);
    if (n.startsWith("+1") && d.length === 11) {
      return `(${d.slice(1, 4)}) ${d.slice(4, 7)}-${d.slice(7)}`;
    }
    if (n.startsWith("+44")) return d.slice(2);
    return n;
  };
  const api = {
    // E.164 when the stand-in can read it. For a number it cannot read, the real 29.1.2
    // build still answers with a dial code and whatever digits it parsed: in Chrome,
    // "555-0100 ext 4" on a US widget came back "+15550100" (the extension dropped).
    getNumber() {
      if (!st.active) return "";
      const raw = input.value.trim(), d = digits(raw.split(/ext/i)[0]);
      if (raw.startsWith("+")) return "+" + d;
      return (st.country === "gb" ? "+44" : "+1") + d;
    },
    isValidNumber() { return /^\+1\d{10}$|^\+44\d{10}$/.test(api.getNumber()); },
    getSelectedCountry() { return { iso2: st.country }; },
    setNumber(n) {
      iti.setNumber += 1;
      if (n.startsWith("+44")) st.country = "gb";
      else if (n.startsWith("+1")) st.country = "us";
      input.value = fmt(n);
      fire(input, "input", { isSetNumber: true });
    },
    setDisabled(d) { iti.disabled.push(d); },
    closeCountrySelector() {
      if (!st.open) return;
      st.open = false;
      iti.closed += 1;
      fire(input, "close:countryselector", {});
    },
    destroy() { st.active = false; iti.destroyed += 1; },
    // test hook: a click outside shuts the list, and focus has gone to what was clicked
    _dismiss(to = doc.body) {
      st.open = false; doc.activeElement = to; fire(input, "close:countryselector", {});
    },
    // test hooks, not library API: the user opens the list / picks a country from it
    _open() { st.open = true; fire(input, "open:countryselector", {}); },
    // 29.1.2 #selectListItem: close the list, then telInputEl.focus(), then the events.
    _pick(iso2) {
      st.open = false; fire(input, "close:countryselector", {});
      input.focus();
      st.country = iso2;
      fire(input, "countrychange", { iso2 });
      fire(input, "input", { isCountryChange: true });
    },
  };
  // Like setInitialState(): a number already in the box is read for its country and shown
  // formatted.
  if (input.value.startsWith("+")) {
    st.country = input.value.startsWith("+44") ? "gb" : "us";
    input.value = fmt(input.value);
  }
  // Typing a "+44" number switches the country from inside the library's own input
  // handler, which fires its synthetic input before the native one finishes (29.1.2).
  input.addEventListener("input", (e) => {
    if (e instanceof CustomEv) return;
    if (input.value.startsWith("+44") && st.country !== "gb") {
      st.country = "gb";
      fire(input, "countrychange", { iso2: "gb" });
      fire(input, "input", { isCountryChange: true });
    }
  });
  input.iti = api;
  iti.made.push({ input, options, api });
  return api;
}

const toasts = [];
const ctx = { console, JSON, Object, Array, String, Number, Math, Map, Set, Promise, Error,
  AbortController, queueMicrotask, setTimeout,
  document: doc, customElements, CustomEvent: CustomEv, Event: Ev, HTMLElement: HTMLEl,
  intlTelInput, Alpine: { store: () => ({ push: (t) => toasts.push(t.title) }) } };
ctx.window = ctx;
ctx.window.addEventListener = win.addEventListener.bind(win);
ctx.window.removeEventListener = win.removeEventListener.bind(win);
vm.createContext(ctx);
const load = () => vm.runInContext(src, ctx);

/* What escapes the element: every input/change event that reaches the document. */
const heard = [];
const listen = (target = doc) => {
  for (const type of ["input", "change"]) {
    target.addEventListener(type, (e) => heard.push({
      type, from: e.target.localName, custom: e instanceof CustomEv,
      detail: e instanceof CustomEv ? e.detail : undefined,
    }));
  }
};
const make = (attrs = {}) => {
  const el = doc.createElement("phone-input");
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  doc.body.appendChild(el);
  return el;
};
const visible = (el) => el.querySelector("input").type === "tel" ? el.querySelector("input")
  : el.querySelectorAll("input").find((i) => i.type === "tel");
const hidden = (el) => el.querySelectorAll("input").find((i) => i.type === "hidden") || null;
const type = (el, text) => {
  const input = visible(el);
  input.value = text;
  input.dispatchEvent(new Ev("input", { bubbles: true }));
};
const leave = (el, to = doc.body) =>
  visible(el).dispatchEvent(new Ev("focusout", { bubbles: true, relatedTarget: to }));
const tick = () => new Promise((r) => setTimeout(r, 0));
const out = {};
(async () => {
  SCENARIO
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stderr.write(String(e.stack)); process.exit(1); });
"""


def _element_source() -> str:
    """The element and the Escape-layer helpers it uses, from the real app.js."""
    source = APP_JS.read_text()
    parts = []
    for name in ("markEscapeLayer", "isTopEscapeLayer"):
        at = source.index(f"function {name}(")
        parts.append(source[at : source.index(f"window.{name} = {name};", at)])
    # The element, and the submit guard that follows it. (str.split, not a bare name
    # slice: Tailwind's JIT scans this file and would read one as an arbitrary class.)
    element = source.split("/* -------------------------------------------- <phone-input>", 1)[1]
    element = element.split("public form validation (2026-11-22)", 1)[0].rsplit("/*", 1)[0]
    parts.append("/* <phone-input>" + element)
    at = source.index("function fvVisible(")
    parts.append(source[at : source.index("\n}\n", at) + 3])
    at = source.index("function publicForm(")
    parts.append(source[at : source.index("window.publicForm = publicForm;", at)])
    return "\n".join(parts)


def _run(scenario: str) -> dict:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        ["node", "-e", _HARNESS.replace("SCENARIO", scenario)],
        input=_element_source(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# --- the widget it builds -------------------------------------------------------------


def test_intl_tel_input_gets_todays_options_under_their_29_1_2_names():
    out = _run("""
      load();
      make({ name: "phone" });
      const o = iti.made[0].options;
      out.keys = Object.keys(o);
      out.parent = o.dropdownParent === doc.body;
      out.options = { ...o, dropdownParent: null };
    """)
    assert set(out["keys"]) <= ITI_29_OPTIONS, "an unknown option is silently ignored"
    assert out["parent"], "the list opens on <body>, out of reach of any overflow"
    options = out["options"]
    assert options["initialCountry"] == "us"
    assert "initialCountryLookup" not in options, "never geolocate"
    assert options["strictMode"] is True
    assert options["matchDropdownWidth"] is False, "the list sized to its content"
    assert options["placeholderNumberPolicy"] == "POLITE"


def test_it_renders_a_tel_input_and_a_hidden_field_carrying_the_name():
    out = _run("""
      load();
      const el = make({ name: "phone", "field-id": "f-phone", placeholder: "Driver cell",
        required: "", "aria-label": "Mobile", "aria-invalid": "true",
        "aria-describedby": "error-f-phone", "data-fv": "", "data-pristine-phone": "",
        "data-pristine-required-message": "We need one." });
      const v = visible(el);
      out.visible = Object.fromEntries(v.attributes.map((a) => [a.name, a.value]));
      out.hidden = hidden(el) && hidden(el).name;
      out.bare = Object.fromEntries(visible(make({})).attributes.map((a) => [a.name, a.value]));
      out.bareHidden = hidden(doc.body.children[1]);
    """)
    attrs = out["visible"]
    assert attrs["type"] == "tel" and attrs["autocomplete"] == "tel"
    assert attrs["id"] == "f-phone", "a <label for> keeps working"
    assert "name" not in attrs, "only the hidden field posts"
    for key in ("required", "data-fv", "data-pristine-phone", "aria-label"):
        assert key in attrs, key
    assert attrs["placeholder"] == "Driver cell"
    assert attrs["aria-invalid"] == "true" and attrs["aria-describedby"] == "error-f-phone"
    assert attrs["data-pristine-required-message"] == "We need one."
    assert out["hidden"] == "phone"
    assert out["bare"]["class"] == "field w-full", "the shared field look by default"
    assert "placeholder" not in out["bare"], "left to intl-tel-input's example number"
    assert out["bareHidden"] is None, "no name, nothing to post"


def test_input_class_replaces_the_default_look():
    out = _run("""
      load();
      out.cls = visible(make({ "input-class": "field text-[13px] num" })).className;
    """)
    assert out["cls"] == "field text-[13px] num"


# --- value ----------------------------------------------------------------------------


def test_the_value_attribute_loads_into_the_widget_and_reads_back_as_e164():
    out = _run("""
      load();
      const el = make({ name: "phone", value: "(202) 555-0100" });
      out.value = el.value;
      out.shown = visible(el).value;
      out.hidden = hidden(el).value;
    """)
    assert out == {"value": "+12025550100", "shown": "(202) 555-0100", "hidden": "+12025550100"}


def test_setting_value_loads_it_through_set_number_without_firing_events():
    out = _run("""
      load();
      const el = make({ name: "phone" });
      listen();
      el.value = "+447400123456";
      out.after = { value: el.value, shown: visible(el).value, hidden: hidden(el).value,
                    country: iti.made[0].api.getSelectedCountry().iso2 };
      const calls = iti.setNumber;
      el.value = "+447400123456";
      out.sameValueCalls = iti.setNumber - calls;
      el.value = "";
      out.cleared = { value: el.value, hidden: hidden(el).value };
      el.value = null;
      out.nulled = el.value;
      out.heard = heard;
    """)
    assert out["after"] == {
        "value": "+447400123456",
        "shown": "7400123456",
        "hidden": "+447400123456",
        "country": "gb",
    }, "the flag and formatting follow the number"
    assert out["sameValueCalls"] == 0, "the value it holds already: nothing moves"
    assert out["cleared"] == {"value": "", "hidden": ""}
    assert out["nulled"] == ""
    assert out["heard"] == [], "a program setting the value is not the user changing it"


def test_text_it_cannot_read_stays_as_typed():
    """A stored number libphonenumber can't read posts back exactly as it came, so a
    server's "same number, not an edit" rule still holds; text the user types that it
    can't read is posted as typed, never as a half-parsed "+1…" guess."""
    out = _run("""
      load();
      const el = make({ name: "phone", value: "555-0100 ext 4" });
      out.value = el.value;
      out.hidden = hidden(el).value;
      out.edited = el.edited;
      el.value = "0100 ext 9";
      out.set = el.value;
      type(el, "20255");
      out.typed = { value: el.value, hidden: hidden(el).value };
      el.value = "  ";
      out.blank = el.value;
    """)
    assert out == {
        "value": "555-0100 ext 4",
        "hidden": "555-0100 ext 4",
        "edited": False,
        "set": "0100 ext 9",
        "typed": {"value": "20255", "hidden": "20255"},
        "blank": "",
    }


# --- events ---------------------------------------------------------------------------


def test_typing_fires_one_input_event_from_the_element_with_the_e164_detail():
    out = _run("""
      load();
      const el = make({ name: "phone" });
      listen();
      type(el, "2025550100");
      out.heard = heard;
      out.hidden = hidden(el).value;
    """)
    assert out["heard"] == [
        {"type": "input", "from": "phone-input", "custom": True, "detail": "+12025550100"}
    ], "the inner input's own event never escapes with the formatted text"
    assert out["hidden"] == "+12025550100"


def test_a_country_switch_inside_a_keystroke_is_still_one_input_event():
    out = _run("""
      load();
      const el = make({});
      listen();
      type(el, "+447400123456");
      out.heard = heard;
    """)
    assert out["heard"] == [
        {"type": "input", "from": "phone-input", "custom": True, "detail": "+447400123456"}
    ]


def test_picking_a_country_fires_one_input_event():
    out = _run("""
      load();
      const el = make({ name: "phone" });
      type(el, "2025550100");
      listen();
      iti.made[0].api._pick("gb");
      out.heard = heard;
      out.hidden = hidden(el).value;
    """)
    assert out["heard"] == [
        {"type": "input", "from": "phone-input", "custom": True, "detail": "+442025550100"}
    ]
    assert out["hidden"] == "+442025550100"


def test_change_fires_once_when_focus_leaves_the_field_with_a_new_number():
    out = _run("""
      load();
      const el = make({ name: "phone", value: "+12025550100" });
      listen();
      type(el, "2025550199");
      heard.length = 0;
      visible(el).dispatchEvent(new Ev("change", { bubbles: true }));
      out.nativeChange = [...heard];
      const flag = doc.createElement("button");
      flag.setAttribute("class", "iti__selected-country");
      visible(el).parentNode.appendChild(flag);
      leave(el, flag);
      out.toFlag = [...heard];
      leave(el);
      out.left = [...heard];
      leave(el);
      out.again = [...heard];
    """)
    assert out["nativeChange"] == [], "the inner input's change is stopped at the element"
    assert out["toFlag"] == [], "the flag button is still the same field"
    expected = [{"type": "change", "from": "phone-input", "custom": True, "detail": "+12025550199"}]
    assert out["left"] == expected
    assert out["again"] == expected, "nothing new to commit"


def test_a_country_pick_is_committed_when_focus_leaves():
    out = _run("""
      load();
      const el = make({ value: "+12025550100" });
      listen();
      iti.made[0].api._pick("gb");
      heard.length = 0;
      leave(el);
      out.heard = heard;
    """)
    assert out["heard"] == [
        {"type": "change", "from": "phone-input", "custom": True, "detail": "+442025550100"}
    ]


def test_closing_the_list_away_from_the_field_commits_it():
    """The list lives on <body>: focus leaving from its search box never reaches the
    element, so a click outside that shuts the list is the moment the field is left."""
    out = _run("""
      load();
      const el = make({ value: "+12025550100" });
      listen();
      type(el, "2025550199");
      heard.length = 0;
      const list = doc.createElement("div");
      list.setAttribute("class", "iti--detached-country-selector");
      doc.body.appendChild(list);
      leave(el, list);
      iti.made[0].api._open();
      out.toList = [...heard];
      iti.made[0].api._dismiss();
      await tick();
      out.dismissed = [...heard];
      heard.length = 0;
      iti.made[0].api._open();
      iti.made[0].api._pick("gb");
      await tick();
      out.picked = [...heard].filter((h) => h.type === "change");
    """)
    assert out["toList"] == []
    assert out["dismissed"] == [
        {"type": "change", "from": "phone-input", "custom": True, "detail": "+12025550199"}
    ]
    assert out["picked"] == [], "a pick puts focus back in the box: leaving it commits"


def test_uncommit_makes_the_next_leave_report_the_same_value_again():
    """A host whose save behind change failed calls uncommit(), so leaving retries it."""
    out = _run("""
      load();
      const el = make({ value: "+12025550100" });
      listen();
      type(el, "2025550199");
      heard.length = 0;
      leave(el);
      leave(el);
      out.once = heard.length;
      el.uncommit();
      leave(el);
      out.retried = heard.map((h) => h.detail);
    """)
    assert out == {"once": 1, "retried": ["+12025550199", "+12025550199"]}


def test_edited_is_true_only_once_the_user_changes_the_number():
    out = _run("""
      load();
      const el = make({ value: "555-0100 ext 4" });
      out.drawn = el.edited;
      type(el, "2025550100");
      out.typed = el.edited;
      el.value = "+13015550100";
      out.reloaded = el.edited;
    """)
    assert out == {"drawn": False, "typed": True, "reloaded": False}


# --- lifecycle ------------------------------------------------------------------------


def test_a_value_set_before_the_element_is_upgraded_is_kept():
    out = _run("""
      const early = doc.createElement("phone-input");
      early.setAttribute("name", "phone");
      doc.body.appendChild(early);
      early.value = "+12025550100";
      load();
      out.value = early.value;
      out.shown = visible(early).value;
      out.hidden = hidden(early).value;
      out.own = Object.prototype.hasOwnProperty.call(early, "value");
    """)
    assert out == {
        "value": "+12025550100",
        "shown": "(202) 555-0100",
        "hidden": "+12025550100",
        "own": False,
    }


def test_a_value_set_before_it_is_connected_is_kept():
    out = _run("""
      load();
      const el = doc.createElement("phone-input");
      el.value = "+12025550100";
      doc.body.appendChild(el);
      out.value = el.value;
      out.shown = visible(el).value;
    """)
    assert out == {"value": "+12025550100", "shown": "(202) 555-0100"}


def test_moving_the_element_initialises_it_once():
    out = _run("""
      load();
      const el = make({ name: "phone", value: "+12025550100" });
      const box = doc.createElement("div");
      doc.body.appendChild(box);
      box.appendChild(el);
      await tick();
      out.made = iti.made.length;
      out.destroyed = iti.destroyed;
      out.inputs = el.querySelectorAll("input").length;
      out.value = el.value;
    """)
    assert out == {"made": 1, "destroyed": 0, "inputs": 2, "value": "+12025550100"}


def test_removing_the_element_destroys_its_widget():
    out = _run("""
      load();
      const el = make({});
      el.remove();
      await tick();
      out.destroyed = iti.destroyed;
      doc.body.appendChild(el);
      out.remade = iti.made.length;
    """)
    assert out == {"destroyed": 1, "remade": 2}


def test_without_the_library_it_is_a_plain_tel_input_that_still_reports():
    out = _run("""
      delete ctx.intlTelInput;
      load();
      const el = make({ name: "phone", value: "202 555 0100" });
      listen();
      type(el, "(202) 555-0199");
      out.heard = heard;
      out.value = el.value;
      out.hidden = hidden(el).value;
      out.valid = el.isValid();
      el.value = "+12025550100";
      out.shown = visible(el).value;
    """)
    assert out["heard"] == [
        {"type": "input", "from": "phone-input", "custom": True, "detail": "(202) 555-0199"}
    ]
    assert out["value"] == out["hidden"] == "(202) 555-0199"
    assert out["valid"] is True, "nothing to check it with: the server decides"
    assert out["shown"] == "+12025550100"


def test_disabled_reaches_the_input_and_the_widget():
    out = _run("""
      load();
      const el = make({ disabled: "" });
      out.start = visible(el).disabled;
      el.removeAttribute("disabled");
      out.after = visible(el).disabled;
      out.widget = iti.disabled;
    """)
    assert out["start"] is True and out["after"] is False
    assert out["widget"][-1] is False


# --- validity -------------------------------------------------------------------------


def test_is_valid_and_e164():
    out = _run("""
      load();
      const el = make({});
      out.empty = [el.isValid(), el.e164()];
      type(el, "12345");
      out.bad = [el.isValid(), el.e164()];
      type(el, "2025550100");
      out.good = [el.isValid(), el.e164()];
    """)
    assert out == {"empty": [True, ""], "bad": [False, ""], "good": [True, "+12025550100"]}


# --- Escape ---------------------------------------------------------------------------


def test_an_open_country_list_is_the_top_escape_layer():
    """The editor (z-58), a drawer (55) and the shared modal (60) act on Escape only when
    nothing above them was open. An open country list sits at 65, like the body-parented
    Tom Select dropdown and the editor's address list."""
    out = _run("""
      load();
      const el = make({});
      const api = iti.made[0].api;
      const seen = [];
      win.addEventListener("keydown", (e) => seen.push({ layer: e.escapeLayer || 0,
        editorActs: ctx.isTopEscapeLayer(e, 58) }));
      api._open();
      const press = () =>
        visible(el).dispatchEvent(new Ev("keydown", { bubbles: true, key: "Escape" }));
      press();
      out.whileOpen = { seen: [...seen], closed: iti.closed };
      seen.length = 0;
      press();
      out.afterClose = seen;
    """)
    assert out["whileOpen"] == {"seen": [], "closed": 1}, "only the list closes"
    assert out["afterClose"] == [{"layer": 0, "editorActs": True}]


def test_escape_inside_the_list_is_left_to_the_library_but_marked():
    out = _run("""
      load();
      const el = make({});
      iti.made[0].api._open();
      const list = doc.createElement("div");
      list.setAttribute("class", "iti__country-selector");
      doc.body.appendChild(list);
      let mark = null;
      list.addEventListener("keydown", (e) => { mark = e.escapeLayer; e.stopPropagation(); });
      list.dispatchEvent(new Ev("keydown", { bubbles: true, key: "Escape" }));
      out.mark = mark;
      out.closed = iti.closed;
    """)
    assert out == {"mark": 65, "closed": 0}


# --- the include and the pages --------------------------------------------------------


def test_the_include_renders_the_element():
    html = render_to_string(
        "components/phone_input.html",
        {
            "name": "phone",
            "field_id": "bw-phone",
            "label": "Phone (optional)",
            "value": "+12025550100",
            "fv": 1,
            "invalid": ["bad"],
            "required": True,
        },
    )
    tag = re.search(r"<phone-input\b[^>]*>", html).group(0)
    for attr in (
        'name="phone"',
        'field-id="bw-phone"',
        'value="+12025550100"',
        "required",
        "data-fv",
        "data-pristine-phone",
        'aria-invalid="true"',
        'aria-describedby="error-bw-phone"',
    ):
        assert attr in tag, attr
    assert '<label for="bw-phone"' in html
    assert "</phone-input>" in html


def test_the_include_can_bind_an_alpine_model():
    html = render_to_string(
        "components/phone_input.html",
        {"name": "phone_number", "field_id": "cp-number", "label": "", "model": "form.number"},
    )
    tag = re.search(r"<phone-input\b[^>]*>", html).group(0)
    assert 'x-model="form.number"' in tag
    assert "<label" not in html
    plain = render_to_string("components/phone_input.html", {"name": "p", "field_id": "x"})
    assert "x-model" not in plain


def test_nothing_uses_the_old_data_phone_scan():
    sources = [APP_JS, *sorted((ROOT / "templates").rglob("*.html"))]
    for path in sources:
        text = path.read_text()
        assert not re.search(r"data-phone(?![-\w])", text), path
        assert "initPhoneInputs" not in text, path
    js = APP_JS.read_text()
    gone = ("function phoneValue(", "function phoneIsValid(", ".iti.setNumber", ".iti.getNumber")
    for old in gone:
        assert old not in js, old


def test_the_country_list_sits_above_the_editor_and_below_the_toasts():
    css = (ROOT / "static" / "css" / "app.css").read_text()
    rule = re.search(r"body > \.iti--detached-country-selector\s*\{([^}]*)\}", css)
    assert rule, "the list opened on <body> needs its own rule"
    z = int(re.search(r"z-index:\s*(\d+)", rule.group(1)).group(1))
    assert 58 < z < 70, "above the editor (z-58) and the confirm (60), below the toasts (70)"
    assert "width: auto" in rule.group(1), "not .iti's 100%: the list is sized to its content"
    assert re.search(r"(^|\n)phone-input\s*\{\s*display:\s*block", css)


# --- the submit guard on plain forms --------------------------------------------------


def test_a_plain_form_is_stopped_only_by_a_number_the_user_broke():
    """An old, undialable number drawn from the server and left alone is the server's
    call: the customer Account page must still save a new name with one on file."""
    out = _run("""
      load();
      const form = doc.createElement("form");
      doc.body.appendChild(form);
      const el = doc.createElement("phone-input");
      el.setAttribute("name", "mobile");
      el.setAttribute("value", "555-0100 ext 4");
      form.appendChild(el);
      const submit = () => {
        const ev = new Ev("submit", { bubbles: true, cancelable: true });
        form.dispatchEvent(ev);
        const flagged = visible(el).classList.contains("field-error");
        return { blocked: ev.defaultPrevented, flagged };
      };
      out.untouched = submit();
      type(el, "12345");
      out.broken = submit();
      out.toasts = [...toasts];
      type(el, "2025550100");
      out.fixed = submit();
      out.posts = hidden(el).value;
      form.setAttribute("data-fv-form", "");
      ctx.Pristine = {};
      type(el, "12345");
      out.publicForm = submit();
    """)
    assert out["untouched"] == {"blocked": False, "flagged": False}
    assert out["broken"] == {"blocked": True, "flagged": True}
    assert out["toasts"] == ["Invalid phone number"]
    assert out["fixed"] == {"blocked": False, "flagged": False}
    assert out["posts"] == "+12025550100"
    assert out["publicForm"]["blocked"] is False, "publicForm shows it inline instead"


def test_a_server_validated_field_is_left_to_the_server():
    """Customer forms show the server's own inline error under the field; the submit guard
    must not stop the post or replace that error with a toast."""
    out = _run("""
      load();
      const form = doc.createElement("form");
      doc.body.appendChild(form);
      const el = doc.createElement("phone-input");
      el.setAttribute("name", "phone");
      el.setAttribute("server-validates", "");
      el.setAttribute("input-class", "field field-error");
      form.appendChild(el);
      type(el, "12345");
      const ev = new Ev("submit", { bubbles: true, cancelable: true });
      form.dispatchEvent(ev);
      out.blocked = ev.defaultPrevented;
      out.flagged = visible(el).classList.contains("field-error");
      out.toasts = [...toasts];
      out.posts = hidden(el).value;
    """)
    assert out == {"blocked": False, "flagged": True, "toasts": [], "posts": "12345"}


def test_public_form_checks_a_phone_left_from_its_country_list():
    out = _run("""
      load();
      const validated = [];
      ctx.FV_CONFIG = {};
      ctx.Pristine = function () {
        this.validate = (field, silent) => { if (!silent) validated.push(field.id); return false; };
      };
      const form = doc.createElement("form");
      doc.body.appendChild(form);
      const el = doc.createElement("phone-input");
      el.setAttribute("field-id", "bw-phone");
      el.setAttribute("data-fv", "");
      form.appendChild(el);
      ctx.publicForm(form);
      type(el, "20255");
      const list = doc.createElement("div");
      list.setAttribute("class", "iti--detached-country-selector");
      doc.body.appendChild(list);
      leave(el, list);
      iti.made[0].api._open();
      out.inList = [...validated];
      iti.made[0].api._dismiss();
      await tick();
      out.left = [...validated];
    """)
    assert out["inList"] == []
    assert out["left"] == ["bw-phone"]


def test_public_form_validation_reads_the_box_inside_a_phone_input():
    out = _run("""
      load();
      const el = make({ "field-id": "wp-phone", "data-fv": "" });
      out.mapped = ctx.fvVisible(el) === visible(el);
      const other = doc.createElement("input");
      out.plain = ctx.fvVisible(other) === other;
    """)
    assert out == {"mapped": True, "plain": True}
