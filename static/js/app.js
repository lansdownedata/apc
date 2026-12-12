/* ==========================================================================
   All Pro Charter — Lead Manager · front-end behaviour
   - Alpine store `$store.modal`  → the ONE reusable modal (never native dialogs)
   - Alpine store `$store.toast`  → stacked toast notifications
   - shell()                      → sidebar + notification-tray state
   - Tom Select auto-init         → every <select data-tom> (never native <select>)
   ========================================================================== */

/* ------------------------------------------------- friendly network errors */
/* A request that never reaches the server rejects with the browser's own words ("Failed to
   fetch", "Load failed", "NetworkError when attempting to fetch resource.") and the catch
   blocks below print e.message. That one case is reworded here, once. Whether the server
   acted before the line dropped can't be known, so it says to reload and look. */
if (window.fetch) {
  const browserFetch = window.fetch;
  window.fetch = (...args) =>
    browserFetch.apply(window, args).catch((e) => {
      if (!e || e.name !== "TypeError") throw e;
      const err = new Error(
        "We couldn't reach the server. Check your connection, then reload to see whether it went through."
      );
      err.network = true;
      throw err;
    });
}

/* -------------------------------------------------- Alpine stores + shell */
document.addEventListener("alpine:init", () => {
  /* ---- reusable modal -------------------------------------------------- */
  Alpine.store("modal", {
    open: false,
    title: "",
    message: "",
    html: "",
    variant: "info", // info | success | danger | gold
    confirmText: "Confirm",
    cancelText: "Cancel",
    showCancel: true,
    block: false, // html laid across the panel, clear of the icon (a form)
    wide: false,
    busy: false,
    _confirm: null,
    _cancel: null,

    _icon() {
      return {
        info: "ti-info-circle",
        success: "ti-circle-check",
        danger: "ti-alert-triangle",
        gold: "ti-sparkles",
      }[this.variant] || "ti-info-circle";
    },

    show(opts = {}) {
      this.title = opts.title || "";
      this.message = opts.message || "";
      this.html = opts.html || "";
      this.variant = opts.variant || "info";
      this.confirmText = opts.confirmText || "Confirm";
      this.cancelText = opts.cancelText || "Cancel";
      this.showCancel = opts.showCancel !== false;
      this.block = !!opts.block;
      this.wide = !!opts.wide;
      this._confirm = opts.onConfirm || null;
      this._cancel = opts.onCancel || null;
      this.busy = false;
      this.open = true;
    },

    /* Convenience: a yes/no confirmation. */
    confirm(opts = {}) {
      this.show({ confirmText: "Confirm", showCancel: true, ...opts });
    },

    /* Convenience: an acknowledgement (single button). */
    alert(opts = {}) {
      this.show({ confirmText: "Got it", showCancel: false, ...opts });
    },

    async accept() {
      if (this._confirm) {
        const result = this._confirm();
        if (result && typeof result.then === "function") {
          this.busy = true;
          try { await result; } finally { this.busy = false; }
        }
      }
      this.close();
    },

    cancel() {
      if (this._cancel) this._cancel();
      this.close();
    },

    close() {
      this.open = false;
      this.busy = false;
      this._confirm = null;
      this._cancel = null;
    },
  });

  /* ---- theme (light / dark) -------------------------------------------- */
  /* The no-flash <head> script already set <html data-theme>; mirror it here
     so the topbar toggle is reactive, and persist the user's choice. */
  Alpine.store("theme", {
    mode: document.documentElement.getAttribute("data-theme") || "light",
    toggle() { this.set(this.mode === "dark" ? "light" : "dark"); },
    set(m) {
      this.mode = m;
      document.documentElement.setAttribute("data-theme", m);
      try { localStorage.setItem("apc-theme", m); } catch (e) { /* private mode */ }
    },
  });

  /* ---- toasts ---------------------------------------------------------- */
  Alpine.store("toast", {
    items: [],
    _seq: 1,
    push({ type = "success", title = "", message = "", timeout = 4200, action = null } = {}) {
      const id = this._seq++;
      this.items.push({ id, type, title, message, action });
      if (timeout) setTimeout(() => this.dismiss(id), timeout);
      return id;
    },
    dismiss(id) {
      this.items = this.items.filter((t) => t.id !== id);
    },
  });

  flashToasts();
});

/* Django flash messages the page didn't render inline (components/flash_messages.html). */
function flashToasts() {
  const tpl = document.getElementById("flash-messages");
  if (!tpl) return;
  const types = { success: "success", error: "danger", warning: "danger" };
  tpl.content.querySelectorAll("p").forEach((p) => {
    const type = types[p.dataset.level] || "info";
    // A problem stays until dismissed; a confirmation fades like any other toast.
    Alpine.store("toast").push({ type, title: p.textContent, timeout: type === "danger" ? 0 : 4200 });
  });
}

/* The app shell: sidebar collapse + notification tray. */
function shell() {
  return {
    navOpen: window.innerWidth >= 1024,
    notifOpen: false,
    toggleNav() { this.navOpen = !this.navOpen; },
    /* Notice a new GNet request (APC-136): poll while the tab is visible. `since` is null
     * until this tab has pulsed once. */
    since: null,
    init() {
      try {
        const stored = sessionStorage.getItem("farmInSince");
        if (stored !== null) this.since = parseInt(stored, 10) || 0;
      } catch (e) { /* private mode */ }
      this._pulse();
      setInterval(() => { if (document.visibilityState === "visible") this._pulse(); }, 30000);
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") this._pulse();
      });
    },
    _saveSince() {
      try { sessionStorage.setItem("farmInSince", String(this.since)); } catch (e) { /* private mode */ }
    },
    async _pulse() {
      try {
        const resp = await fetch(`/portal/farm-in/pulse/?since=${this.since || 0}`, {
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!resp.ok) throw new Error(resp.status);
        const data = await resp.json();
        window.dispatchEvent(new CustomEvent("farm-in-count", { detail: data.pending }));
        // Seed: a tab's first pulse starts from the newest unread arrival without toasting,
        // so a new tab doesn't replay the whole backlog. Only later arrivals toast.
        if (this.since === null) {
          this.since = data.max_id || 0;
          this._saveSince();
          return;
        }
        for (const a of data.arrivals) {
          Alpine.store("toast").push({
            type: "gold",
            title: a.title,
            message: a.detail,
            timeout: 0,
            action: {
              label: "View",
              onClick: () => window.dispatchEvent(new CustomEvent("farm-in-open", {
                detail: { tab: "pending", dispatch: a.dispatch, focus: a.request },
              })),
            },
          });
        }
        if (data.latest_id) {
          this.since = Math.max(this.since, data.latest_id);
          this._saveSince();
        }
      } catch (e) {
        console.debug("farm-in pulse failed", e);
      }
    },
  };
}
window.shell = shell;

/* The settings menu (templates/settings/_menu.html): filters the server-rendered items by
 * label + keywords (each item's data-search). Visibility only; it never builds markup. */
function settingsMenu() {
  return {
    q: "",
    _needle() { return this.q.trim().toLowerCase(); },
    matches(el) { return el.dataset.search.includes(this._needle()); },
    _items(scope) { return Array.from(scope.querySelectorAll("[data-search]")); },
    groupMatches(el) {
      return this._items(el.closest("[data-settings-group]")).some((a) => this.matches(a));
    },
    anyMatch() { return this._items(this.$root).some((a) => this.matches(a)); },
    go() {
      if (!this._needle()) return;
      const first = this._items(this.$root).find((a) => this.matches(a));
      if (first) window.location.href = first.href;
    },
  };
}
window.settingsMenu = settingsMenu;

/* Right-side drawer — fetches an HTML fragment and shows it beside the page. Its heading is
 * the include's drawer_title (data-title); an open that passes its own `title` (History)
 * heads that one open, and the next open without one goes back to the include's. */
function drawer() {
  return {
    open: false,
    body: "",
    title: "",
    defaultTitle: "",
    init() {
      this.defaultTitle = this.$root.dataset.title || "Details";
      this.title = this.defaultTitle;
    },
    /* Set when an action inside changed what the page behind shows, but the drawer stayed
     * open to carry on (a reassign). Closing then re-reads the page instead. */
    stale: false,
    async load(url, stale = false, scrollTo = "", title = "") {
      this.title = title || this.defaultTitle;
      this.stale = this.stale || stale;
      this.body = '<p class="text-muted text-[13px]">Loading…</p>';
      this.open = true;
      try {
        const resp = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
        if (!resp.ok) throw new Error(resp.status);
        this.body = await resp.text();
        // The panel carries the shared coverage fragment, whose pickers are Tom Selects.
        // Injected markup missed initTomSelects on page load, so it has to run here.
        this.$nextTick(() => {
          initTomSelects(this.$root);
          // Land on the part of the fragment the caller asked for, not the top of it.
          const el = scrollTo && this.$root.querySelector(scrollTo);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
        });
      } catch (e) {
        this.body = "";
        this.open = false;
        Alpine.store("toast").push({
          type: "danger",
          title: title ? `Could not load ${title}` : "Could not open that trip",
        });
      }
    },
    close() {
      this.open = false;
      this.body = "";
      if (this.stale) window.location.reload();
    },
  };
}
window.drawer = drawer;

/* Escape closes the top-most layer only (fix wave C, M-2): the shared modal (z-60), then
 * the trip editor (z-58), then a drawer (z-55). Each listens on window, and pages include
 * them in different orders (the board puts the drawer first, the order page the editor), so
 * whichever acted first changed what the next one saw. Each open layer therefore marks its
 * z on the event in the capture phase, before any of them acts, and in the bubble phase a
 * layer acts only when nothing above it was open. */
function markEscapeLayer(event, z) {
  event.escapeLayer = Math.max(event.escapeLayer || 0, z);
}
window.markEscapeLayer = markEscapeLayer;

function isTopEscapeLayer(event, z) {
  return (event.escapeLayer || 0) <= z;
}
window.isTopEscapeLayer = isTopEscapeLayer;

/* History drawer (APC-140): "Show older" fetches the next page's groups (?part=1) and appends
 * them to the list; the response's X-History-Next header is the page after it ("" = none). */
function auditOlder() {
  return {
    url: "",
    busy: false,
    failed: false,
    init() {
      // From a data attribute, not interpolated into the x-data expression.
      this.url = this.$el.dataset.olderUrl || "";
    },
    async more() {
      this.busy = true;
      this.failed = false;
      try {
        const resp = await fetch(this.url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
        if (!resp.ok) throw new Error(resp.status);
        this.$refs.list.insertAdjacentHTML("beforeend", await resp.text());
        this.url = resp.headers.get("X-History-Next") || "";
      } catch (e) {
        this.failed = true;
      } finally {
        this.busy = false;
      }
    },
  };
}
window.auditOlder = auditOlder;

/* GNet requests drawer (APC-136) — the shell-level inbox over farm-in requests. Its body is
 * the server fragment (dispatch/_farm_in_rows.html); markup injected with x-html carries no
 * Alpine of its own, so tabs, the Dispatch-only switch, rows and buttons are wired here by
 * delegation. Every decision posts to an APC-135 action endpoint, then the body is fetched
 * again and `farm-in-count` tells the header icon the new pending count. */
const FARM_IN_DONE = {
  accept: "Accepted: the order is booked and GNet is told",
  decline: "Declined",
  send_back: "Sent back to reservations",
  coverage: "Sent to dispatch for coverage",
  retry: "Queued to send again",
};

/* The confirm flow for one farm-in decision, shared by the drawer and the workspace banner.
 * Not named farmInAct: a top-level function in this classic script is a window property, so
 * the banner's `window.farmInAct` below would replace it and call itself.
 * `send(data)` does the post; Accept and Decline/Send back ask first (Decline and Send back
 * insist on a reason), anything else goes straight through. */
function farmInConfirm(kind, url, price, send) {
  const modal = Alpine.store("modal");
  if (kind === "accept") {
    return modal.confirm({
      title: "Accept this request?",
      message: `Book this trip and confirm it to GNet at ${price}?`,
      variant: "gold",
      confirmText: "Accept",
      onConfirm: () => send({}),
    });
  }
  if (kind === "decline" || kind === "send_back") {
    const decline = kind === "decline";
    return modal.confirm({
      title: decline ? "Decline this request?" : "Send back to reservations?",
      message: decline
        ? "The requester is told no. Your reason goes with it."
        : "Reservations gets it back with your note.",
      html:
        `<label for="fi-reason" class="block text-[12.5px] font-medium text-ink">${decline ? "Reason" : "Note"}</label>` +
        '<textarea id="fi-reason" class="field mt-1.5" rows="3"></textarea>',
      variant: decline ? "danger" : "info",
      confirmText: decline ? "Decline" : "Send back",
      onConfirm: () => {
        const box = document.getElementById("fi-reason");
        const text = box ? box.value.trim() : "";
        if (!text) {
          Alpine.store("toast").push({ type: "danger", title: "Say why" });
          // A rejected promise keeps the modal open with what was typed.
          return Promise.reject(new Error("Say why"));
        }
        return send(decline ? { reason: text } : { note: text });
      },
    });
  }
  return send({});
}

/* The workspace banner's buttons: same flow, then reload so the page shows the outcome. */
window.farmInAct = (url, kind, price) =>
  farmInConfirm(kind, url, price, async (data) => {
    try {
      await postForm(url, data);
    } catch (e) {
      Alpine.store("toast").push({ type: "danger", title: e.message || "That did not go through" });
      return;
    }
    window.location.reload();
  });

function farmInDrawer() {
  return {
    isOpen: false,
    tab: "pending",
    dispatchOnly: false,
    body: "",
    openRow: null,
    pending: 0,
    /* ms of this browser's last drawer close; rows received after it get the gold edge.
     * 0 (never opened, or storage blocked) highlights nothing. */
    lastSeen: 0,

    open(detail) {
      const d = detail || {};
      this.tab = ["pending", "accepted", "closed"].includes(d.tab) ? d.tab : "pending";
      this.dispatchOnly = Boolean(d.dispatch) && String(d.dispatch) !== "0";
      this.openRow = d.focus ? String(d.focus) : null;
      this.lastSeen = this.readSeen();
      this.body = '<p class="px-5 py-6 text-muted text-[13px]">Loading…</p>';
      this.isOpen = true;
      return this.load();
    },

    async load() {
      const params = new URLSearchParams({ tab: this.tab, dispatch: this.dispatchOnly ? "1" : "0" });
      try {
        const resp = await fetch(`${this.$root.dataset.url}?${params}`, {
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!resp.ok) throw new Error(resp.status);
        this.body = await resp.text();
      } catch (e) {
        // A list already on screen stays (a toast says the refresh failed); a first load
        // that fails says so in place of "Loading…", with a way to try again.
        if (this.body.includes("data-fi-root")) {
          Alpine.store("toast").push({ type: "danger", title: "Could not load GNet requests" });
        } else {
          this.body =
            '<div class="px-5 py-6 text-[13px] text-muted">Couldn\'t load GNet requests. ' +
            '<button type="button" data-fi-retry class="font-semibold text-goldd hover:underline focus-visible:outline-none focus-visible:underline">Try again</button></div>';
        }
        return;
      }
      this.$nextTick(() => {
        const root = this.$refs.body.querySelector("[data-fi-root]");
        if (root) {
          this.pending = Number(root.dataset.pending) || 0;
          window.dispatchEvent(new CustomEvent("farm-in-count", { detail: this.pending }));
          // The dispatch board's "N GNet requests" chip (GNET-08).
          window.dispatchEvent(
            new CustomEvent("farm-in-dispatch-count", { detail: Number(root.dataset.dispatch) || 0 }),
          );
        }
        this.paintRows();
        const focused = this.openRow && this.$refs.body.querySelector(`[data-fi="${this.openRow}"]`);
        if (focused) focused.scrollIntoView({ block: "nearest" });
      });
    },

    /* Open state, the action strip and the new-arrival edge live on the injected rows. */
    paintRows() {
      this.$refs.body.querySelectorAll("[data-fi]").forEach((row) => {
        const isOpen = row.dataset.fi === this.openRow;
        const received = Date.parse(row.dataset.received);
        row.classList.toggle("bg-surface2", isOpen);
        row.classList.toggle("fi-new", this.lastSeen > 0 && received > this.lastSeen);
        row.setAttribute("aria-expanded", isOpen ? "true" : "false");
        const actions = row.querySelector("[data-actions]");
        if (actions) actions.classList.toggle("hidden", !isOpen);
      });
    },

    toggleRow(pk) {
      const key = String(pk);
      this.openRow = this.openRow === key ? null : key;
      this.paintRows();
    },

    onClick(e) {
      if (e.target.closest("[data-fi-retry]")) {
        this.body = '<p class="px-5 py-6 text-muted text-[13px]">Loading…</p>';
        return this.load();
      }
      const button = e.target.closest("[data-action]");
      if (button) return this.act(button);
      const tab = e.target.closest("[data-fi-tab]");
      if (tab) {
        this.tab = tab.dataset.fiTab;
        this.openRow = null;
        return this.load();
      }
      if (e.target.closest("a, input, label")) return;
      const row = e.target.closest("[data-fi]");
      if (row) this.toggleRow(row.dataset.fi);
    },

    onChange(e) {
      if (!e.target.matches("[data-dispatch-toggle]")) return;
      this.dispatchOnly = e.target.checked;
      this.openRow = null;
      this.load();
    },

    onKey(e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      if (!e.target.matches("[data-fi]")) return;
      e.preventDefault();
      this.toggleRow(e.target.dataset.fi);
    },

    act(button) {
      const { action: kind, url, price } = button.dataset;
      return farmInConfirm(kind, url, price, (data) => this.post(kind, url, data));
    },

    /* Never rejects: a refusal is a toast, and the list is re-read either way because the
     * request may have moved on under us (decided elsewhere, canceled by the requester). */
    async post(kind, url, data) {
      try {
        await postForm(url, data);
        Alpine.store("toast").push({ type: "success", title: FARM_IN_DONE[kind] || "Done" });
        if (kind !== "retry") this.openRow = null;
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That did not go through" });
      }
      await this.load();
    },

    close() {
      this.isOpen = false;
      this.openRow = null;
      this.body = "";
      this.writeSeen(Date.now());
    },

    readSeen() {
      try {
        return Number(localStorage.getItem("farmInSeen")) || 0;
      } catch (e) {
        return 0;
      }
    },

    writeSeen(ms) {
      this.lastSeen = ms;
      try {
        localStorage.setItem("farmInSeen", String(ms));
      } catch (e) { /* private mode: nothing is highlighted next time */ }
    },
  };
}
window.farmInDrawer = farmInDrawer;

/* Assign drawer — posts the offer form and the resolve actions, then refreshes the board. */
function assignPanel(panelUrl = "") {
  return {
    busy: false,
    async send(url, extra) {
      this.busy = true;
      // $el/closest, not $root/querySelector: the offer button sits inside the form's own
      // nested x-data scope, so $root here is the <form> itself and querySelector("form")
      // finds nothing — the POST goes out empty. The resolve buttons have no enclosing
      // form and fall through to an empty body, which is all they need (action via extra).
      const form = new FormData(this.$el.closest("form") || undefined);
      Object.entries(extra || {}).forEach(([k, v]) => form.set(k, v));
      let data;
      try {
        const resp = await fetch(url, {
          method: "POST",
          body: form,
          headers: { "X-CSRFToken": getCookie("csrftoken") },
        });
        data = await resp.json();
      } catch (e) {
        data = { ok: false, error: e.message };
      }
      this.busy = false;
      if (!data.ok) {
        Alpine.store("toast").push({ type: "danger", title: data.error || "Could not save" });
        return data;
      } else if (extra && extra.action === "withdraw" && panelUrl) {
        // Reassign means "pick someone else", so stay on this trip: put its now-unassigned
        // panel back in the drawer. The page behind catches up when the drawer closes.
        window.dispatchEvent(new CustomEvent("drawer-open", { detail: { url: panelUrl, stale: true, scrollTo: "[data-cover-pick]" } }));
        Alpine.store("toast").push({ type: "success", title: "Unassigned — pick who covers it" });
      } else {
        window.location.reload();
      }
      return data;
    },
    /* The checklist re-fetches itself after Complete / Skip and says `tasks-changed`; the
     * "N open" pill in this panel's header sits outside it, so it is re-read from the
     * panel's own fragment, and the board's row pill catches up when the drawer closes. */
    async refreshPill() {
      if (!panelUrl) return;
      try {
        const resp = await fetch(panelUrl, { headers: { "X-Requested-With": "XMLHttpRequest" } });
        if (resp.ok) {
          const holder = document.createElement("div");
          holder.innerHTML = await resp.text();
          const fresh = holder.querySelector("[data-green-lit]");
          const slot = this.$root.querySelector("[data-green-lit]");
          if (fresh && slot) slot.innerHTML = fresh.innerHTML;
        }
      } catch (e) {
        /* the pill is only a summary; the next open shows the right count */
      }
      window.dispatchEvent(new CustomEvent("drawer-stale"));
    },
    post(url) {
      return this.send(url, {});
    },

    /* The driver's trip link, copied for dispatch to hand over by phone. A relative link
     * (no PUBLIC_BASE_URL) is made absolute against this page. */
    async copyLink(link) {
      const absolute = new URL(link, window.location.origin).href;
      try {
        await navigator.clipboard.writeText(absolute);
        Alpine.store("toast").push({ type: "success", title: "Driver link copied" });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: "Could not copy the link" });
      }
    },

    async resendLink(url) {
      this.busy = true;
      let data;
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
        });
        data = await resp.json();
      } catch (e) {
        data = { ok: false, error: e.message };
      }
      this.busy = false;
      const line = this.$refs.linkLine;
      if (line && data.state) {
        line.textContent = data.state;
        line.classList.toggle("text-muted", Boolean(data.ok));
        line.classList.toggle("text-rose-600", !data.ok);
      }
      if (data.ok) Alpine.store("toast").push({ type: "success", title: "Driver link sent" });
      else Alpine.store("toast").push({ type: "danger", title: data.error || data.state || "Link not sent" });
    },
    resolve(url, action) {
      return this.send(url, { action });
    },
    setStatus(url, status) {
      return this.send(url, { status });
    },
    /* The drawer's Trip status select (templates/dispatch/_assign_panel.html). Dispatched
     * to Done post straight away; Cancelled opens the order's own cancel flow (release the
     * hold, or cancel and refund with this trip ticked); Late Cancel and No Show ask for
     * a reason. Anything that doesn't go through puts the select back where it was. */
    async pickStatus(event, opts) {
      const el = event.target;
      if (!el || el.name !== "status" || el.value === opts.current) return;
      const value = el.value;
      const revert = () => {
        if (el.tomselect) el.tomselect.setValue(opts.current, true);
        else el.value = opts.current;
      };
      const cancel = opts.cancel || {};
      if (value === "cancelled" && cancel.kind === "hold") {
        return orderConfirmations().cancelOrder(cancel.url, cancel.quote, revert);
      }
      if (value === "cancelled" && cancel.kind === "refund") {
        return cancelRefund({ ...cancel, onCancel: revert });
      }
      if (value === "late_cancel" || value === "no_show") {
        return tripCancelStatus(opts.cancelStatusUrl, value, { onCancel: revert });
      }
      if (value === "cancelled") return revert();
      const data = await this.setStatus(opts.setUrl, value);
      if (!data || !data.ok) revert();
    },
    circling(url, on) {
      return this.send(url, { on: on ? "1" : "0" });
    },
    farmOut(url, on) {
      return this.send(url, { on: on ? "1" : "0" });
    },
    confirmWithdraw(url, copy = {}) {
      /* On a manual farm-out the affiliate hears nothing unless we tell them, so the
       * confirm offers it — ticked by default, because forgetting leaves them holding a
       * trip in their diary. Not offered on GNet (the gateway release already said so)
       * or in-house (nobody to tell), which is decided by the caller passing the url. */
      const box = copy.cancelNoticeUrl
        ? `<label class="mt-3 flex items-start gap-2 text-[13px] text-ink cursor-pointer">
             <input type="checkbox" id="apc-cancel-notice" checked class="mt-0.5">
             <span>Email ${copy.who || "the affiliate"} to say the trip is cancelled</span>
           </label>`
        : "";
      Alpine.store("modal").show({
        title: copy.title || "Withdraw this assignment?",
        message:
          copy.message ||
          "The trip goes back to unassigned. The affiliate is not notified automatically.",
        html: box,
        variant: "danger",
        confirmText: copy.confirmText || "Withdraw",
        showCancel: true,
        onConfirm: async () => {
          const tick = document.getElementById("apc-cancel-notice");
          // Send it BEFORE releasing: `withdraw` swaps this panel out from under us.
          if (copy.cancelNoticeUrl && tick && tick.checked) {
            await this.notify(copy.cancelNoticeUrl);
          }
          return this.send(url, { action: "withdraw" });
        },
      });
    },

    /* A send whose failure must not stop the reassignment — the dispatcher still has to
     * be able to take the trip off this affiliate even if their mail bounces. */
    async notify(url) {
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken") },
        });
        const data = await resp.json();
        if (!data.ok) throw new Error(data.error || "Could not send the cancellation");
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "Cancellation not sent" });
      }
    },
  };
}
window.assignPanel = assignPanel;

/* The shared coverage controls (APC-48) — templates/dispatch/_coverage_controls.html.
 *
 * One component for both surfaces: the dispatch drawer renders the fragment inline, the
 * trip editor fetches it. Everything posts to the dispatch endpoints, so the rules stay
 * in dispatch/services.py and nothing about them is repeated here.
 *
 * Reassign is withdraw-then-assign on purpose and stays two steps — `withdraw` releases on
 * the gateway before anything a transaction could roll back, so there is no atomic
 * reassign to offer. */
function coverageControls(opts = {}) {
  return {
    busy: false,
    mode: opts.mode || "farm_out",
    driver: "",
    vendor: "",
    /* Whether an offer can actually go out. GNet sends over the network rather than by
     * email, so an affiliate with a grid id and no address is still offerable — they are
     * precisely who that channel exists for. */
    canOffer: false,
    vendorAlert: "",
    vendorName: "",
    // A GNet affiliate is offered over GNet only: Mark assigned would record coverage the
    // network never hears about (GNET-02).
    vendorGnet: false,

    /* One delegated listener rather than x-model on each picker: Tom Select fires a real
     * change event on the original <select>, and it bubbles. Binding x-model instead would
     * mean teaching the shared select partial to pass arbitrary attributes through. */
    onPick(event) {
      const el = event.target;
      if (el.name === "driver") this.driver = el.value;
      if (el.name === "vendor") {
        this.vendor = el.value;
        const data = this.optionData(el);
        this.canOffer = Boolean(data.email || data.gnet);
        this.vendorGnet = Boolean(data.gnet);
        this.vendorAlert = data.alert || "";
        this.vendorName = data.label || "";
      }
    },

    /* The rich option's own data, as searchable_select.html wrote it. */
    optionData(select) {
      const option = select.selectedOptions && select.selectedOptions[0];
      try {
        return JSON.parse((option && option.dataset.data) || "{}");
      } catch (e) {
        return {};
      }
    },

    async send(url, extra, formEl) {
      this.busy = true;
      // $el/closest, not $root/querySelector: several forms share this component's scope,
      // and the button that was clicked is the only thing that knows which one it is in.
      // A caller that goes through a confirm first passes the form it captured, because
      // by the time the modal resolves $el is no longer the button.
      const form = new FormData(formEl || this.$el.closest("form") || undefined);
      Object.entries(extra || {}).forEach(([k, v]) => form.set(k, v));
      let data;
      try {
        const resp = await fetch(url, {
          method: "POST",
          body: form,
          headers: { "X-CSRFToken": getCookie("csrftoken") },
        });
        data = await resp.json();
      } catch (e) {
        data = { ok: false, error: e.message };
      }
      this.busy = false;
      if (data.ok) window.location.reload();
      else Alpine.store("toast").push({ type: "danger", title: data.error || "Could not save" });
    },

    post(url) {
      return this.send(url, {});
    },

    resolve(url, action) {
      return this.send(url, { action });
    },

    /* APC-72 (D4): warn, don't block. An affiliate whose insurance doesn't cover the trip
     * date gets a danger confirm before an offer, a direct assign or a confirm; going
     * ahead is recorded server-side against whoever clicked. */
    insuranceCheck(alert, who, go) {
      if (!alert) return go();
      Alpine.store("modal").confirm({
        title: `${alert}: continue?`,
        message: `${who || "This affiliate"} isn't insured for this trip's date (${alert.toLowerCase()}). You can go ahead; the override is recorded against you.`,
        variant: "danger",
        confirmText: "Continue anyway",
        onConfirm: go,
      });
    },

    offerTo(url) {
      const form = this.$el.closest("form");
      return this.insuranceCheck(this.vendorAlert, this.vendorName, () => this.send(url, {}, form));
    },

    confirmOffer(url, alert, who) {
      return this.insuranceCheck(alert, who, () => this.send(url, { action: "confirm" }, null));
    },

    confirmReassign(url, copy = {}) {
      /* On a manual farm-out the affiliate hears nothing unless we tell them, so the
       * confirm offers it — ticked by default, because forgetting leaves them holding a
       * trip in their diary. Not offered on GNet (the gateway release already said so) or
       * in-house (nobody to tell), decided by the caller passing the url.
       *
       * Telling the CUSTOMER their driver changed stays the agent's job (Moe, 2026-09-19):
       * a second automatic message about a driver who is no longer coming is worse than
       * none. Do not add a re-send here. */
      const box = copy.cancelNoticeUrl
        ? `<label class="mt-3 flex items-start gap-2 text-[13px] text-ink cursor-pointer">
             <input type="checkbox" id="apc-cancel-notice" checked class="mt-0.5">
             <span>Email ${escapeHtml(copy.who || "the affiliate")} to say the trip is cancelled</span>
           </label>`
        : "";
      Alpine.store("modal").show({
        title: copy.title || "Reassign this trip?",
        message: copy.message || "The trip goes back to unassigned.",
        html: box,
        variant: "danger",
        confirmText: copy.confirmText || "Reassign",
        showCancel: true,
        onConfirm: async () => {
          const tick = document.getElementById("apc-cancel-notice");
          // Send it BEFORE releasing: `withdraw` reloads the page out from under us.
          if (copy.cancelNoticeUrl && tick && tick.checked) {
            await this.notify(copy.cancelNoticeUrl);
          }
          return this.send(url, { action: "withdraw" });
        },
      });
    },

    /* A send whose failure must not stop the reassignment — the dispatcher still has to be
     * able to take the trip off this affiliate even if their mail bounces. */
    async notify(url) {
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken") },
        });
        const data = await resp.json();
        if (!data.ok) throw new Error(data.error || "Could not send the cancellation");
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "Cancellation not sent" });
      }
    },
  };
}
window.coverageControls = coverageControls;

/* -------------------------------------------------- CSRF helper */
function getCookie(name) {
  const m = document.cookie.match("(^|;)\\s*" + name + "\\s*=\\s*([^;]+)");
  return m ? decodeURIComponent(m.pop()) : "";
}
window.getCookie = getCookie;

function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")  // safe inside an attribute value too (the APC-105 PO field)
    .replace(/'/g, "&#39;");
}
window.escapeHtml = escapeHtml;

/* "Retry sync" on a record that didn't reach QuickBooks (APC-42 accounts and groups, APC-74
   vendors): push it now, reload once it's there, otherwise say why in a toast. */
function retryQboSync(url) {
  return postForm(url, {})
    .then((r) => {
      if (r.state === "synced") return window.location.reload();
      Alpine.store("toast").push({
        type: "error",
        title: "Still not in QuickBooks",
        message: r.error || "It will go out on the next sync.",
      });
    })
    .catch((e) =>
      Alpine.store("toast").push({ type: "error", title: "Could not sync", message: e.message }),
    );
}
window.retryQboSync = retryQboSync;

async function postForm(url, data = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      "X-CSRFToken": getCookie("csrftoken"),
      Accept: "application/json",
    },
    body: new URLSearchParams(data),
  });
  const json = await resp.json().catch(() => ({}));
  if (!resp.ok || json.ok === false) {
    const err = new Error(json.error || "Request failed.");
    err.data = json;
    throw err;
  }
  return json;
}

/* -------------------------------------------------- bill to account (APC-105) */
/* "Paid by" on the money card: the whole order by card, or invoiced to one of the
   customer's account groups. The rows come from the page (billing-picker, json_script)
   and are drawn here, through $store.modal like every other choice. */
function billToAccount(opts) {
  // Reloads on save, and so does not read the endpoints' {label, state}: the Payment modal's
  // sections and the money card both change shape when the order switches.
  const groups = JSON.parse(document.getElementById("billing-picker")?.textContent || "[]");
  const radio = (name, value, checked, title, detail) =>
    `<label class="flex items-start gap-2.5 rounded-lg px-3 py-2.5 ring-1 ring-line hover:bg-surface2 cursor-pointer">
       <input type="radio" name="${name}" value="${value}" class="mt-1" ${checked ? "checked" : ""}>
       <span><span class="block text-[13px] font-semibold text-ink">${title}</span>
       <span class="block text-[11.5px] text-muted">${detail}</span></span></label>`;
  const picked = (name) => document.querySelector(`input[name="${name}"]:checked`)?.value || "";
  return {
    open() {
      const chosen = opts.current || (groups.find((g) => g.default) || groups[0] || {}).id;
      const rows = groups
        .map((g) => radio("bill-group", g.id, g.id === chosen, escapeHtml(g.label), escapeHtml(g.detail)))
        .join("");
      Alpine.store("modal").show({
        title: "How is this order paid?",
        message: `${opts.quote}: the whole order, one way or the other.`,
        html: `<div class="mt-3 grid gap-2 text-left">
            ${radio("bill-how", "card", !opts.onAccount, "Card", "50% deposit, balance charged 30 days before pickup.")}
            ${radio("bill-how", "account", opts.onAccount, "Billing account", "No deposit. Each trip is invoiced to the group below on its terms.")}
            <fieldset class="grid gap-1.5 mt-1 pl-6"><legend class="text-[11px] font-medium text-muted mb-1">Bill to</legend>${rows}</fieldset>
            <label class="block pl-6"><span class="block text-[11px] font-medium text-muted mb-1">PO number (can be added later)</span>
              <input id="bill-po" type="text" maxlength="64" class="field w-full num" value="${escapeHtml(opts.po || "")}"></label>
            <p class="text-[11.5px] text-muted">Billing to an account is refused while card money is collected or held on the order. Back to card: the deposit is owed again, and the group and PO are cleared.</p>
          </div>`,
        confirmText: "Save",
        variant: "gold",
        onConfirm: async () => {
          const toAccount = picked("bill-how") === "account";
          if (!toAccount && !opts.onAccount) return;
          try {
            if (toAccount) {
              await postForm(opts.toAccount, {
                group: picked("bill-group"),
                po_number: document.getElementById("bill-po")?.value || "",
              });
            } else {
              await postForm(opts.toCard);
            }
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't save." });
            throw e;
          }
          window.location.reload();
        },
      });
    },
  };
}
window.billToAccount = billToAccount;

/* The PO field on an account order's money card: saves on its own, no reload. */
function orderPo(opts) {
  return {
    po: opts.po,
    busy: false,
    async save() {
      this.busy = true;
      try {
        await postForm(opts.url, { po_number: this.po });
        window.location.reload();
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't save." });
        this.busy = false;
      }
    },
  };
}
window.orderPo = orderPo;

/* -------------------------------------------------- Excel import / export (APC-141) */
/* The "Excel" menu on the Contacts and Vendors headers — templates/imports/_excel_menu.html.
   Import opens the shared modal with the server-rendered upload body; the upload answers with
   the run page's URL (the preview) or one sentence saying what is wrong with the file. */
function excelMenu(opts) {
  return {
    open: false,
    toggle() {
      this.open = !this.open;
      if (this.open) this.$nextTick(() => this.items()[0]?.focus());
    },
    close(refocus = false) {
      if (!this.open) return;
      this.open = false;
      if (refocus) this.$refs.button.focus();
    },
    items() {
      return [...this.$refs.menu.querySelectorAll('[role="menuitem"]:not([aria-disabled="true"])')];
    },
    move(step) {
      const items = this.items();
      const at = items.indexOf(document.activeElement);
      items[(at + step + items.length) % items.length]?.focus();
    },
    openImport() {
      this.close();
      Alpine.store("modal").show({
        title: "Import " + opts.noun,
        html: document.getElementById("import-modal-body-" + opts.screen).innerHTML,
        variant: "gold",
        confirmText: "Upload and preview",
        onConfirm: () => uploadWorkbook(opts.uploadUrl),
      });
    },
  };
}
window.excelMenu = excelMenu;

/* The modal's onConfirm. A rejection keeps the modal open (no file, network failure). The
   other outcomes never settle: accept() closes the modal once the promise settles, so
   success keeps the spinner up while the run page loads, and an error leaves the danger
   alert (which has replaced the upload body by then) up until its own "Got it". A response
   that isn't our JSON (a timeout page, a 403, the login page after a lapsed session) gets
   its own sentence instead of a parse error. */
function uploadProblem(resp) {
  if (resp.redirected && resp.url.includes("/login/")) {
    return { title: "Your session has ended. Sign in again." };
  }
  if (resp.status === 403) {
    return { title: "You don't have access to imports", message: "Sign in again as an admin." };
  }
  if (resp.status >= 500) {
    return {
      title: "This is taking longer than expected",
      message: "Large files can take a while. Check Import history in a minute — the preview will be there if it finished.",
    };
  }
  return null;
}

async function uploadWorkbook(url) {
  const file = document.getElementById("import-file")?.files[0];
  const toast = Alpine.store("toast");
  if (!file) {
    toast.push({ type: "danger", title: "Choose a .xlsx file first." });
    throw new Error("No file chosen");
  }
  const body = new FormData();
  body.append("file", file);
  let resp;
  let data = null;
  try {
    resp = await fetch(url, {
      method: "POST",
      headers: { "X-CSRFToken": getCookie("csrftoken") },
      body,
    });
    const isJson = (resp.headers.get("content-type") || "").includes("application/json");
    const problem = isJson ? null : uploadProblem(resp);
    if (problem) {
      Alpine.store("modal").alert({ variant: "danger", ...problem });
      return new Promise(() => {});
    }
    data = await resp.json();
  } catch (e) {
    toast.push({ type: "danger", title: "Couldn't upload that file", message: "Check your connection and try again." });
    throw e;
  }
  if (data.ok) {
    window.location = data.url;
  } else {
    Alpine.store("modal").alert({ title: "Couldn't read that file", message: data.error, variant: "danger" });
  }
  return new Promise(() => {});
}

/* -------------------------------------------------- trip import (APC-144) */
/* The trip import's run page. Address lookups and adding trips both run in batches on the
   server (Heroku's 30 s limit), so the page calls each endpoint until it says done, then
   reloads to show the result. A lookup that loses the server shows "Try again"; a refused
   add (already added, expired, order lost) shows the server's sentence. */
function tripImport(opts) {
  return {
    pending: opts.pending,
    failed: false,
    init() {
      if (this.pending) this.resolve();
    },
    async post(url) {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "X-CSRFToken": getCookie("csrftoken") },
      });
      const isJson = (resp.headers.get("content-type") || "").includes("application/json");
      const data = isJson ? await resp.json() : null;
      if (!resp.ok || !data) {
        const problem = uploadProblem(resp);
        throw new Error((data && data.error) || (problem && problem.title) || "Something went wrong. Try again.");
      }
      return data;
    },
    async resolve() {
      this.failed = false;
      try {
        for (;;) {
          const data = await this.post(opts.resolveUrl);
          this.pending = data.pending;
          if (data.done) {
            window.location.reload();
            return;
          }
          // LocationIQ was busy: the server says when the next address may be asked again.
          if (data.wait) await new Promise((r) => setTimeout(r, data.wait * 1000));
        }
      } catch (e) {
        this.failed = true;
      }
    },
    confirm() {
      Alpine.store("modal").confirm({
        variant: opts.variant || "gold",
        title: opts.title,
        message: opts.message,
        confirmText: opts.confirmText || "Add trips",
        onConfirm: () => this.apply(),
      });
    },
    async apply() {
      try {
        for (;;) {
          const data = await this.post(opts.applyUrl);
          if (data.done) {
            window.location.reload();
            return new Promise(() => {});
          }
        }
      } catch (e) {
        setTimeout(() => Alpine.store("modal").alert({
          variant: "danger", title: opts.failTitle || "Couldn't add the trips", message: e.message,
        }), 0);
      }
    },
  };
}
window.tripImport = tripImport;

/* -------------------------------------------------- cancel & refund (APC-127) */
/* "Cancel & refund" on the money card, and Cancelled in the dispatch drawer (which ticks
   its own trip, `preselect`): pick the trips to cancel; each shows what comes back to the
   card for it. A trip whose pickup has passed is greyed unless the row says this user may
   (an Admin). Every cancel says why (required) and whether it was COVID-19. Posts the
   picks; the page reloads with the result. The order's own greeters (rows with kind
   "greeter") go with the order's last live trip, refunded their own share: once every
   trip is ticked they show after the trips, ticked and locked, under one line saying so.
   `goes_wholly` (false while a no-show, late cancel or kept greeter stays on the order)
   says whether ticking every trip also cancels the order. */
function cancelRefund(opts) {
  const rows = opts.trips || [];
  const trips = rows.filter((t) => t.kind !== "greeter");
  const greeters = rows.filter((t) => t.kind === "greeter");
  const pre = String(opts.preselect || "");
  const ticked = (t) => t.allowed && String(t.pk) === pre;
  const row = (t) => `
    <label class="flex items-start gap-2.5 rounded-lg px-2.5 py-2 ring-1 ring-inset ring-line ${t.allowed ? "cursor-pointer hover:bg-slate-50" : "opacity-60"}">
      <input type="checkbox" name="cancel-trip" value="${t.pk}" ${t.allowed ? "" : "disabled"} ${ticked(t) ? "checked" : ""} class="mt-0.5 accent-amber-500">
      <span class="min-w-0 flex-1">
        <span class="flex items-baseline justify-between gap-3">
          <span class="text-[12.5px] font-semibold text-ink">${escapeHtml(t.reference)}</span>
          <span class="num text-[12.5px] text-ink">$${escapeHtml(t.amount)}</span>
        </span>
        <span class="block text-[11.5px] text-muted">${escapeHtml(t.when)}</span>
        ${t.past ? `<span class="block text-[11px] text-amber-700">${t.allowed ? "Pickup has passed." : "Pickup has passed — an Admin can cancel it."}</span>` : ""}
      </span>
    </label>`;
  const greeterRow = (g) => `
    <label class="flex items-start gap-2.5 rounded-lg px-2.5 py-2 ring-1 ring-inset ring-line" data-cancel-greeter="${g.pk}">
      <input type="checkbox" checked disabled aria-describedby="cancel-greeters-note" class="mt-0.5 accent-amber-500">
      <span class="min-w-0 flex-1">
        <span class="flex items-baseline justify-between gap-3">
          <span class="text-[12.5px] font-semibold text-ink">${escapeHtml(g.reference)}</span>
          <span class="num text-[12.5px] text-ink">$${escapeHtml(g.amount)}</span>
        </span>
        <span class="block text-[11.5px] text-muted">${escapeHtml(g.when)}</span>
        ${g.past ? `<span class="block text-[11px] text-amber-700">${g.allowed ? "Service time has passed." : "Service time has passed — an Admin can cancel it."}</span>` : ""}
      </span>
    </label>`;
  const picked = () =>
    Array.from(document.querySelectorAll('input[name="cancel-trip"]:checked')).map((el) => el.value);
  const sum = (list) => list.reduce((total, t) => total + Number(t.amount), 0).toFixed(2);
  // Every trip ticked is the order's last live trip going: its greeters go with it.
  const allTicked = (chosen) => trips.length > 0 && chosen.length === trips.length;
  const withGreeters = (chosen) => (allTicked(chosen) ? [...chosen, ...greeters] : chosen);
  const total = () => sum(withGreeters(trips.filter((t) => picked().includes(String(t.pk)))));
  window.syncCancelRefund = (root) => {
    root.querySelector("[data-total]").textContent = total();
    root.querySelector("[data-cancel-greeters]")?.classList.toggle("hidden", !allTicked(picked()));
  };
  const greeterWord = `greeter${greeters.length === 1 ? "" : "s"}`;
  const everyTrip = opts.goes_wholly === false
    ? (greeters.length ? ` Cancelling every trip cancels its ${greeterWord} too; the order stays booked.` : "")
    : ` Cancelling every trip cancels the order${greeters.length ? ` and its ${greeterWord}` : ""}.`;
  const greeterBlock = trips.length && greeters.length
    ? `<div data-cancel-greeters class="grid gap-2 ${allTicked(trips.filter(ticked)) ? "" : "hidden"}">
         <p id="cancel-greeters-note" class="text-[11.5px] text-muted">Greeters on this order are cancelled with its last trip.</p>
         ${greeters.map(greeterRow).join("")}
       </div>`
    : "";
  Alpine.store("modal").show({
    title: "Cancel trips and refund?",
    message: `${opts.quote}: tick the trips to cancel. Each one's money goes back to the card.${everyTrip} This cannot be undone.`,
    html: `<div class="mt-3 grid gap-2 text-left" onchange="window.syncCancelRefund(this)">
        ${trips.length ? trips.map(row).join("") : '<p class="text-[12.5px] text-muted">No live trips on this order.</p>'}
        ${greeterBlock}
        <p class="text-[12.5px] text-ink">Refund $<span class="num font-semibold" data-total>${sum(withGreeters(trips.filter(ticked)))}</span> to the card.</p>
        <label for="cancel-reason" class="mt-1 block text-[12.5px] font-medium text-ink">Reason</label>
        <input id="cancel-reason" type="text" maxlength="255" class="field" placeholder="e.g. Event postponed">
        <label class="flex items-center gap-2 text-[12.5px] text-ink cursor-pointer">
          <input type="checkbox" id="cancel-covid" class="accent-amber-500"> COVID-19
        </label>
      </div>`,
    confirmText: "Cancel & refund",
    variant: "danger",
    onCancel: opts.onCancel,
    onConfirm: async () => {
      const chosen = picked();
      if (!chosen.length) {
        if (opts.onCancel) opts.onCancel();
        return;
      }
      const reason = (document.getElementById("cancel-reason")?.value || "").trim();
      if (!reason) {
        Alpine.store("toast").push({ type: "danger", title: "Give a reason." });
        throw new Error("Give a reason.");
      }
      const body = new URLSearchParams();
      chosen.forEach((pk) => body.append("trips", pk));
      body.append("reason", reason);
      if (document.getElementById("cancel-covid")?.checked) body.append("covid", "1");
      try {
        await postForm(opts.url, body);
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't go through." });
        throw e;
      }
      window.location.reload();
    },
  });
}
window.cancelRefund = cancelRefund;

/* Restore trip — the reverse of Cancel & refund, on a cancelled trip's line and in the
   dispatch drawer (templates/components/restore_trip.html). States what the cancellation
   refunded and, when the order's saved card can take it, asks whether to charge it back
   now or leave it owed. The charge comes first server-side: on a decline nothing is
   restored and the dialog stays open with the reason. The page reloads with the result.
   The order's own greeters cancelled with the trip (`opts.greeters`) are listed ticked:
   a ticked one comes back with the trip and follows its choice, so the amount is worked
   out again from the ticks, as payments.services.restore_quote does. One whose revenue
   was already booked (`blocked`, the reason) is listed unticked and disabled. */
function restoreTrip(opts) {
  const greeters = opts.greeters || [];
  const restorable = greeters.filter((g) => !g.blocked);
  // The trip's own part, then the ticked greeters' refunds, capped at their prices and at
  // what the order would owe with them back (in cents, as restore_quote rounds).
  const restoreAmount = (ticked) => {
    const cents = (v) => Math.round(Number(v || 0) * 100);
    const tripPart = cents(opts.trip_amount);
    const refunds = ticked.reduce((n, g) => n + cents(g.refund), 0);
    const prices = ticked.reduce((n, g) => n + cents(g.total), 0);
    const owes = Math.max(cents(opts.trip_owes) + prices, 0);
    return (tripPart + Math.max(Math.min(refunds, owes - tripPart, prices), 0)) / 100;
  };
  const tickedGreeters = () => {
    const on = Array.from(document.querySelectorAll('input[name="restore-greeter"]:checked')).map((el) => el.value);
    return greeters.filter((g) => on.includes(String(g.pk)));
  };
  const amountFor = (ticked) => (greeters.length ? restoreAmount(ticked) : Number(opts.amount || 0));
  const amount = amountFor(restorable);
  const dollars = (n) => `$${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const money = dollars(amount);
  const choice = (value, checked, title, detail) =>
    `<label class="flex items-start gap-2.5 rounded-lg px-3 py-2.5 ring-1 ring-line hover:bg-surface2 cursor-pointer">
       <input type="radio" name="restore-charge" value="${value}" class="mt-1" ${checked ? "checked" : ""}>
       <span><span class="block text-[13px] font-semibold text-ink">${title}</span>
       <span class="block text-[11.5px] text-muted">${detail}</span></span></label>`;
  let body = "";
  if (amount > 0 && opts.can_charge) {
    body =
      choice("1", true, `Charge the ${escapeHtml(opts.card)} now`, "The trip is restored only if the charge goes through.") +
      choice("0", false, "Don't charge now: add it to what the order owes", "Collect it with Charge card or a payment link, or the balance run takes it on the balance date.");
  } else if (amount > 0) {
    body = `<p class="text-[12.5px] text-ink">It is added to what the order owes. ${escapeHtml(opts.note || "")}</p>`;
  }
  const withGreeters = restorable.length ? ` and its greeter${restorable.length === 1 ? "" : "s"}` : "";
  const facts = amount > 0
    ? `${money} was refunded when this trip${withGreeters} ${restorable.length ? "were" : "was"} cancelled.`
    : `Nothing refunded for this trip${withGreeters} is owed, so nothing is charged.`;
  const greeterRow = (g) => `
    <label class="flex items-start gap-2.5 rounded-lg px-2.5 py-2 ring-1 ring-inset ring-line ${g.blocked ? "opacity-60" : "cursor-pointer hover:bg-slate-50"}" data-restore-greeter="${g.pk}">
      <input type="checkbox" name="restore-greeter" value="${g.pk}" ${g.blocked ? "disabled" : "checked"} class="mt-0.5 accent-amber-500">
      <span class="min-w-0 flex-1">
        <span class="flex items-baseline justify-between gap-3">
          <span class="text-[12.5px] font-semibold text-ink">${escapeHtml(g.reference)}</span>
          <span class="num text-[12.5px] text-ink">${Number(g.refund) > 0 ? `$${escapeHtml(g.refund)} refunded` : "Nothing refunded"}</span>
        </span>
        <span class="block text-[11.5px] text-muted">${escapeHtml(g.when)}</span>
        ${g.blocked ? `<span class="block text-[11px] text-amber-700">${escapeHtml(g.blocked)}</span>` : ""}
      </span>
    </label>`;
  const greeterBlock = greeters.length
    ? `<div class="grid gap-2"><p class="text-[11.5px] text-muted">Cancelled with this trip. Ticked greeters come back with it and follow the same choice.</p>${greeters.map(greeterRow).join("")}</div>`
    : "";
  // The amount line follows the greeters left ticked.
  const amountLine = amount > 0
    ? `<p class="text-[12.5px] text-ink">With the ticked greeters: <span class="num font-semibold" data-restore-amount>${money}</span></p>`
    : "";
  // Unticking greeters can leave nothing to charge back: the charge choice then goes,
  // and "don't charge" is what is sent.
  window.syncRestoreTrip = (root) => {
    const now = amountFor(tickedGreeters());
    const el = root.querySelector("[data-restore-amount]");
    if (el) el.textContent = dollars(now);
    root.querySelector("[data-restore-choices]")?.classList.toggle("hidden", now <= 0);
    if (now <= 0) {
      const keep = root.querySelector('input[name="restore-charge"][value="0"]');
      if (keep) keep.checked = true;
    }
  };
  Alpine.store("modal").show({
    title: "Restore this trip?",
    message: `${opts.reference}: ${facts}${opts.rebooks ? " Restoring it books the order again." : ""}`,
    html: `<div class="mt-3 grid gap-2 text-left" onchange="window.syncRestoreTrip(this)">${greeterBlock}${greeters.length ? amountLine : ""}<div data-restore-choices class="grid gap-2">${body}</div><p id="restore-error" role="alert" class="hidden text-[12.5px] text-rose-600"></p></div>`,
    variant: "gold",
    confirmText: "Restore trip",
    onConfirm: async () => {
      const picked = document.querySelector('input[name="restore-charge"]:checked');
      let data = { charge: picked ? picked.value : "0" };
      if (greeters.length) {
        data = new URLSearchParams(data);
        tickedGreeters().forEach((g) => data.append("greeters", g.pk));
      }
      try {
        await postForm(opts.url, data);
      } catch (e) {
        // Rejecting keeps the dialog open: the reason sits under the choices.
        const line = document.getElementById("restore-error");
        if (line) {
          line.textContent = e.message || "That didn't go through.";
          line.classList.remove("hidden");
        }
        throw e;
      }
      window.location.reload();
    },
  });
}
window.restoreTrip = restoreTrip;

/* Late Cancel / No Show — from the dispatch drawer's status select and the processing
   pane. Both are chargeable, so they say why; who and when are recorded server-side. */
function tripCancelStatus(url, status, opts = {}) {
  const label = status === "no_show" ? "No Show" : "Late Cancel";
  Alpine.store("modal").show({
    title: `Mark this trip ${label}?`,
    message: "The trip is cancelled and stays chargeable. Say why.",
    html: `<label for="trip-cancel-reason" class="mt-2 block text-[12.5px] font-medium text-ink mb-1">Reason</label>
      <input id="trip-cancel-reason" type="text" maxlength="255" class="field" placeholder="${status === "no_show" ? "e.g. Waited 45 minutes, no answer" : "e.g. Called off two hours before pickup"}">`,
    variant: "danger",
    confirmText: `Mark ${label}`,
    onCancel: opts.onCancel,
    onConfirm: async () => {
      const reason = (document.getElementById("trip-cancel-reason")?.value || "").trim();
      if (!reason) {
        Alpine.store("toast").push({ type: "danger", title: "Give a reason." });
        throw new Error("Give a reason.");
      }
      try {
        await postForm(url, { status, reason });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't go through." });
        throw e;
      }
      window.location.reload();
    },
  });
}
window.tripCancelStatus = tripCancelStatus;

/* Sent back — the affiliate gave a confirmed trip back (dispatch coverage controls). The
   trip returns to Unassigned flagged Needs farm-out; the reason is required. */
function sendBack(url, who) {
  Alpine.store("modal").show({
    title: "Sent back by the affiliate?",
    message: `${who || "The affiliate"} gave this trip back. It returns to Unassigned, flagged Needs farm-out, and their 48-hour confirmation is withdrawn.`,
    html: `<label for="sent-back-reason" class="mt-2 block text-[12.5px] font-medium text-ink mb-1">Reason</label>
      <input id="sent-back-reason" type="text" maxlength="255" class="field" placeholder="e.g. Their vehicle broke down">`,
    variant: "danger",
    confirmText: "Mark sent back",
    onConfirm: async () => {
      const reason = (document.getElementById("sent-back-reason")?.value || "").trim();
      if (!reason) {
        Alpine.store("toast").push({ type: "danger", title: "Give a reason." });
        throw new Error("Give a reason.");
      }
      try {
        await postForm(url, { reason });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't go through." });
        throw e;
      }
      window.location.reload();
    },
  });
}
window.sendBack = sendBack;

/* -------------------------------------------------- tasks (APC-53 / APC-54) */
/* The queue page. Each action posts to the shared JSON endpoints; a handled row leaves
   the list in place. Skip and Reassign go through $store.modal — never a native dialog. */
function taskQueue(opts = {}) {
  return {
    busy: false,
    remaining: 0,
    team: opts.team || [],
    init() {
      this.remaining = this.$root.querySelectorAll("tr[data-task]").length;
    },
    _done(el, title) {
      const row = el.closest("tr[data-task]");
      if (row) row.remove();
      this.remaining = this.$root.querySelectorAll("tr[data-task]").length;
      Alpine.store("toast").push({ type: "success", title });
    },
    async _post(url, data) {
      this.busy = true;
      try {
        return await postForm(url, data);
      } finally {
        this.busy = false;
      }
    },
    async complete(url, el) {
      try {
        await this._post(url, {});
        this._done(el, "Task completed");
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "Could not complete the task" });
      }
    },
    skip(url, label, el) {
      Alpine.store("modal").show({
        title: "Skip this task?",
        message: `${label} — say why. The note stays on the task so the next person knows.`,
        html: '<textarea id="task-skip-note" rows="3" class="field w-full mt-3" placeholder="e.g. Single transfer, no itinerary needed"></textarea>',
        confirmText: "Skip task",
        variant: "gold",
        onConfirm: async () => {
          const note = (document.getElementById("task-skip-note") || {}).value || "";
          if (!note.trim()) {
            Alpine.store("toast").push({ type: "danger", title: "Add a note to skip a task" });
            return;
          }
          try {
            await this._post(url, { note });
            this._done(el, "Task skipped");
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Could not skip the task" });
          }
        },
      });
      setTimeout(() => document.getElementById("task-skip-note")?.focus(), 60);
    },
    reassign(url, label, current, el) {
      const options = ['<option value="">Unassigned</option>']
        .concat(this.team.map(([id, name]) =>
          `<option value="${id}"${id === current ? " selected" : ""}>${escapeHtml(name)}</option>`))
        .join("");
      Alpine.store("modal").show({
        title: "Reassign task",
        message: label,
        html: `<div class="mt-3"><select id="task-reassign" data-tom class="field">${options}</select></div>`,
        confirmText: "Reassign",
        variant: "gold",
        onConfirm: async () => {
          const pick = document.getElementById("task-reassign");
          try {
            const res = await this._post(url, { assignee: pick ? pick.value : "" });
            const who = res.task.assignee || "Unassigned";
            if (opts.mine) {
              this._done(el, `Reassigned to ${who}`);
            } else {
              const cell = el.closest("tr[data-task]")?.querySelector("[data-assignee]");
              if (cell) cell.textContent = who;
              Alpine.store("toast").push({ type: "success", title: `Reassigned to ${who}` });
            }
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Could not reassign" });
          }
        },
      });
      setTimeout(() => initTomSelects(document), 60);
    },
  };
}
window.taskQueue = taskQueue;

/* One greeter's price, cent-rounded like `Greeter.total`: fixed is the amount, hourly is
 * rate × hours, half UP on integer cents × hundredths of an hour (not atRate's half-even).
 * Shared by the trip editor's rows and the order-level greeter form. */
function greeterTotalOf(g) {
  if (g.pricing !== "hourly") return Math.round((Number(g.amount) || 0) * 100) / 100;
  const units = Math.round((Number(g.rate) || 0) * 100) * Math.round((Number(g.hours) || 0) * 100);
  return Math.floor((units + 50) / 100) / 100;
}

/* The IANA zone an order-level greeter meets in: an edit's own stored zone; on add, the
 * live trip's on the chosen day, else the order's first (as `greeters._zone_for` stores). */
function greeterZoneOf(g) {
  return g.timezone || (g.zones || {})[g.serviceDate] || g.fallbackZone || "";
}

/* That zone's abbreviation on the greeter's own day ("PDT"), the way its row names it; the
 * zone's name when the browser can't abbreviate it, blank with no zone. */
function greeterZoneLabel(g) {
  const zone = greeterZoneOf(g);
  if (!zone) return "";
  const day = /^\d{4}-\d{2}-\d{2}$/.test(g.serviceDate || "") ? new Date(g.serviceDate + "T12:00:00Z") : new Date();
  try {
    const part = new Intl.DateTimeFormat("en-US", { timeZone: zone, timeZoneName: "short" })
      .formatToParts(day)
      .find((p) => p.type === "timeZoneName");
    return part ? part.value : zone;
  } catch (e) {
    return zone;
  }
}

/* The order-level greeter form (reservations/_greeter_form.html) inside $store.modal. The
 * modal's html is the page's <template data-greeter-form-tpl>; `orderGreeters` leaves the
 * starting row in `window.apcGreeterSeed` and reads it back through Alpine.$data. */
function greeterForm() {
  return {
    g: window.apcGreeterSeed,
    error: window.apcGreeterSeed.error || "",
    money2(n) {
      return "$" + (Number(n) || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    },
    greeterTotal(g) { return greeterTotalOf(g); },
    greeterZoneLabel(g) { return greeterZoneLabel(g); },
  };
}
window.greeterForm = greeterForm;

/* The order's greeters (reservations/_order_greeters.html): add, edit and remove one on the
 * whole order. A saved change that leaves money owing on an already-charged order is
 * followed by the pay-link prompt; the page reloads afterwards, as the rest of the order
 * page's actions do. */
function orderGreeters(cfg) {
  const items = JSON.parse(document.getElementById("order-greeters-data")?.textContent || "[]");
  const modal = () => Alpine.store("modal");
  const money = (n) => "$" + Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const post = async (url, body) => {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok && data.ok !== false, data };
  };
  // $store.modal closes itself once an onConfirm settles, so anything shown from inside
  // one is opened on the next tick.
  const later = (fn) => setTimeout(fn, 0);
  return {
    reload() { window.location.reload(); },
    seedFor(item) {
      if (!item) {
        return {
          pricing: "fixed", amount: 0, rate: 0, hours: 0,
          firstName: "", lastName: "", email: "", mobile: "", notes: "",
          vendor: "", vendorName: "", payAmount: 0, billed: false, payLocked: false,
          serviceDate: cfg.defaults.serviceDate, startTime: cfg.defaults.startTime,
          // Its zone follows the day picked until it is saved (`greeterZoneOf`).
          timezone: "", zones: cfg.defaults.zones || {}, fallbackZone: cfg.defaults.timezone || "",
        };
      }
      return {
        id: item.id, pricing: item.pricing,
        amount: Number(item.amount) || 0, rate: Number(item.rate) || 0, hours: Number(item.hours) || 0,
        firstName: item.firstName, lastName: item.lastName, email: item.email, mobile: item.mobile,
        notes: item.notes, serviceDate: item.serviceDate, startTime: item.startTime,
        vendor: item.vendor, vendorName: item.vendorName, payAmount: Number(item.payAmount) || 0,
        billed: item.billed, payLocked: item.payLocked,
        timezone: item.timezone, zones: {}, fallbackZone: "",
      };
    },
    form(item, error, kept) {
      const seed = kept || this.seedFor(item);
      seed.error = error || "";
      window.apcGreeterSeed = seed;
      const tpl = this.$root.querySelector("template[data-greeter-form-tpl]");
      modal().show({
        title: item ? "Edit greeter" : "Add a greeter",
        html: tpl.innerHTML,
        // Across the whole panel, clear of the icon: at 375 px the date was clipped.
        block: true,
        wide: true,
        variant: "gold",
        confirmText: item ? "Save greeter" : "Add greeter",
        onConfirm: () => this.save(item, seed),
      });
      later(() => document.querySelector("[data-greeter-amount]")?.focus());
    },
    async save(item, seed) {
      const root = document.querySelector(".modal-panel [data-greeter-form]");
      const g = root ? Alpine.$data(root).g : seed;
      const body = {
        pricing: g.pricing, amount: g.amount, rate: g.rate, hours: g.hours,
        firstName: g.firstName, lastName: g.lastName, email: g.email, mobile: g.mobile,
        notes: g.notes, serviceDate: g.serviceDate, startTime: g.startTime,
        vendor: g.vendor, payAmount: g.payAmount,
      };
      let result;
      try {
        result = await post(item ? cfg.updateUrl.replace("/0/", "/" + item.id + "/") : cfg.addUrl, body);
      } catch (e) {
        result = { ok: false, data: { error: "Could not reach the server. Try again." } };
      }
      if (!result.ok) {
        // Keep what they typed: reopen the form with the sentence above it.
        const kept = { ...g, error: result.data.error || "The greeter could not be saved." };
        later(() => this.form(item, kept.error, kept));
        return;
      }
      if (result.data.owing) later(() => this.askForPayment(result.data.owing));
      else this.reload();
    },
    askForPayment(owing) {
      modal().confirm({
        title: "Send a payment link?",
        message: "This order now owes " + money(owing) + ".",
        variant: "gold",
        confirmText: "Send payment link",
        cancelText: "Not now",
        onCancel: () => this.reload(),
        onConfirm: async () => {
          let result;
          try {
            result = await post(cfg.payUrl, {});
          } catch (e) {
            result = { ok: false, data: {} };
          }
          if (result.ok) this.reload();
          else later(() => modal().alert({
            title: "Payment link not sent",
            message: result.data.error || "The link could not be sent. Open Payment on this order to send it another way.",
            variant: "danger",
            onConfirm: () => this.reload(),
          }));
        },
      });
    },
    add() { this.form(null); },
    edit(id) { this.form(items.find((x) => x.id === id)); },
    /* Cancel greeter: once the order holds or has taken money a greeter is cancelled, not
     * removed. Like a trip, its share is refunded, or kept as a late cancel (the default
     * once its service time has passed, when only an Admin may refund it). A reason is
     * required. Refused or declined, the dialog stays open with the reason. */
    cancel(id) {
      const item = items.find((x) => x.id === id);
      const c = item.cancel;
      const share = Number(c.share) || 0;
      const label = "Greeter" + (item.name ? " \u00b7 " + item.name : "");
      const choice = (value, checked, disabled, title, detail) =>
        `<label class="flex items-start gap-2.5 rounded-lg px-3 py-2.5 ring-1 ring-line ${disabled ? "opacity-60" : "hover:bg-surface2 cursor-pointer"}">
           <input type="radio" name="greeter-cancel" value="${value}" class="mt-1 accent-amber-500" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}>
           <span><span class="block text-[13px] font-semibold text-ink">${title}</span>
           <span class="block text-[11.5px] ${disabled ? "text-amber-700" : "text-muted"}">${detail}</span></span></label>`;
      // Refunding sends back its share; Keep keeps what the order holds for it (`kept`).
      // With no share there is nothing to refund: cancelling takes it off the order, and
      // Keep leaves it owed (a late cancel, billed like a late-cancelled trip). After its
      // service time only an Admin may refund it or take it off the order.
      const kept = Number(c.kept) || 0;
      const refundFirst = c.can_refund && !c.keep;
      const offDetail = share > 0
        ? "The greeter comes off what the order adds up to."
        : kept > 0
          ? "Its money was paid outside the card and can't be refunded here. It comes off what the order adds up to."
          : "Nothing was paid for this greeter. It comes off what the order adds up to.";
      const offTitle = share > 0 ? `Refund ${money(share)} to the card` : "Cancel — nothing to refund";
      const offBlocked = share > 0
        ? "Its service time has passed — an Admin can refund it."
        : "Its service time has passed — an Admin can take it off the order.";
      const keepTitle = kept > 0 ? `Keep ${money(kept)} (late cancel)` : `Keep on the order (${money(item.total)} still owed)`;
      const keepDetail = kept > 0
        ? `The ${money(kept)} paid for it stays with the order, which still counts the greeter in its total.`
        : "A late cancel: the order still counts it, and the customer is billed for it.";
      const choices =
        choice("1", refundFirst, !c.can_refund, escapeHtml(offTitle), c.can_refund ? offDetail : offBlocked) +
        choice("0", !refundFirst, false, escapeHtml(keepTitle), keepDetail);
      modal().show({
        title: "Cancel this greeter?",
        message: `${label}${item.when ? ", " + item.when : ""}.${c.past ? " Its service time has passed." : ""} This cannot be undone.`,
        html: `<div class="mt-3 grid gap-2 text-left">
            ${choices}
            <label for="greeter-cancel-reason" class="mt-1 block text-[12.5px] font-medium text-ink">Reason</label>
            <input id="greeter-cancel-reason" type="text" maxlength="255" class="field" placeholder="e.g. Guests no longer need meeting">
            <p id="greeter-cancel-error" role="alert" class="hidden text-[12.5px] text-rose-600"></p>
          </div>`,
        variant: "danger",
        confirmText: "Cancel greeter",
        onConfirm: async () => {
          const picked = document.querySelector('input[name="greeter-cancel"]:checked');
          const reason = (document.getElementById("greeter-cancel-reason")?.value || "").trim();
          const fail = (message) => {
            const line = document.getElementById("greeter-cancel-error");
            if (line) {
              line.textContent = message;
              line.classList.remove("hidden");
            }
            throw new Error(message);
          };
          if (!reason) fail("Give a reason.");
          let result;
          try {
            result = await post(c.url, { refund: picked ? picked.value === "1" : false, reason });
          } catch (e) {
            result = { ok: false, data: { error: "Could not reach the server. Try again." } };
          }
          if (!result.ok) fail(result.data.error || "The greeter could not be cancelled.");
          this.reload();
          return new Promise(() => {});
        },
      });
    },
    remove(id) {
      const item = items.find((x) => x.id === id);
      modal().confirm({
        title: "Remove this greeter?",
        message: (item.name ? item.name + " and " : "The ") + "greeter's charge come off this order.",
        variant: "danger",
        confirmText: "Remove greeter",
        onConfirm: async () => {
          let result;
          try {
            result = await post(cfg.removeUrl.replace("/0/", "/" + id + "/"), {});
          } catch (e) {
            result = { ok: false, data: {} };
          }
          if (result.ok) this.reload();
          else later(() => modal().alert({
            title: "This greeter can't be removed",
            message: result.data.error || "The greeter could not be removed.",
            variant: "danger",
          }));
        },
      });
    },
  };
}
window.orderGreeters = orderGreeters;

/* The order's People card (leads/_people_card.html, APC-64). Add picks a role and a
   person — an existing contact, or a name typed into the picker, which the server
   resolves through the usual contact dedupe (a phone helps it find them). */
function leadPeople(addUrl) {
  const read = (id) => JSON.parse(document.getElementById(id)?.textContent || "[]");
  return {
    busy: false,
    add() {
      const roles = read("people-roles")
        .map(([v, label]) => `<option value="${escapeHtml(v)}">${escapeHtml(label)}</option>`)
        .join("");
      const people = read("people-contacts")
        .map(([v, label]) => `<option value="${v}">${escapeHtml(label)}</option>`)
        .join("");
      Alpine.store("modal").show({
        title: "Add a person",
        message: "Pick someone on file, or type a new name.",
        html: `<div class="mt-3 grid gap-3 text-left">
            <label class="block"><span class="block text-[11px] font-medium text-muted mb-1">Role</span>
              <select id="people-role" data-tom data-search="off" class="field">${roles}</select></label>
            <label class="block"><span class="block text-[11px] font-medium text-muted mb-1">Person</span>
              <select id="people-contact" data-tom data-create data-placeholder="Search or type a name" class="field"><option value=""></option>${people}</select></label>
            <label class="block"><span class="block text-[11px] font-medium text-muted mb-1">Phone (new people only)</span>
              <phone-input id="people-phone" placeholder="(202) 555-0143"></phone-input></label>
          </div>`,
        confirmText: "Add",
        variant: "gold",
        onConfirm: async () => {
          const val = (id) => (document.getElementById(id) || {}).value || "";
          this.busy = true;
          try {
            await postForm(addUrl, {
              role: val("people-role"),
              contact: val("people-contact"),
              phone: val("people-phone"),
            });
            window.location.reload();
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Could not add them" });
          } finally {
            this.busy = false;
          }
        },
      });
      setTimeout(() => initTomSelects(document), 60);
    },
    remove(url, name, role) {
      Alpine.store("modal").confirm({
        title: "Remove from this order?",
        message: `${name} will no longer be the ${role.toLowerCase()} here. Their contact record stays.`,
        variant: "danger",
        confirmText: "Remove",
        onConfirm: async () => {
          this.busy = true;
          try {
            await postForm(url);
            window.location.reload();
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Could not remove them" });
          } finally {
            this.busy = false;
          }
        },
      });
    },
  };
}
window.leadPeople = leadPeople;


/* processingPane: the Trip Processing footer (APC-102). Every choice confirms through
 * $store.modal and posts `expected` — the difference this pane showed — so a stale pane is
 * refused rather than charging a different amount. Success reloads the page: the list, the
 * lock and the history are all server-rendered. */
function processingPane(opts) {
  const reasonField = (id, placeholder) =>
    `<input id="${id}" type="text" class="field" maxlength="255" placeholder="${placeholder}">`;
  const read = (id) => document.getElementById(id)?.value || "";
  /* How a refund goes back (Moe 2026-10-25: refunds for any reason). The card through
   * Stripe while it can still take it; otherwise recorded as paid back by check, ACH, Zelle
   * or other, with its reference. Radios, not a <select>. */
  const canCard = Number(opts.cardRefundable) > 0;
  const methodField = () => {
    const card = `<label class="flex items-center gap-2"><input type="radio" name="proc-refund-method" value="card" ${canCard ? "checked" : "disabled"}> Back to the card ${canCard ? `(up to $${opts.cardRefundable})` : "(nothing left to refund on it)"}</label>`;
    const others = (opts.methods || []).map(([value, label], i) =>
      `<label class="flex items-center gap-2"><input type="radio" name="proc-refund-method" value="${value}" ${!canCard && i === 0 ? "checked" : ""}> ${value === "other" ? "Paid back another way" : value === "check" ? "Paid back by check" : `Paid back by ${label}`}</label>`).join("");
    return `<fieldset class="grid gap-1.5 text-[13px] mb-2"><legend class="sr-only">How it goes back</legend>${card}${others}</fieldset><input id="proc-refund-ref" type="text" class="field" maxlength="120" placeholder="Reference: check #, trace or confirmation">`;
  };
  const method = () => document.querySelector('input[name="proc-refund-method"]:checked')?.value || "card";
  return {
    busy: false,
    async _post(url, data, done) {
      this.busy = true;
      try {
        await postForm(url, data);
        Alpine.store("toast").push({ type: "success", title: done });
        window.location.reload();
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't go through." });
        throw e;
      } finally {
        this.busy = false;
      }
    },
    _process(data, done) {
      return this._post(opts.urls.process, { expected: opts.difference, ...data }, done).catch(() => {});
    },
    /* The server's own refusal, said before any confirm opens (PROC-02): processing waits
     * for someone to keep or change the overtime suggestion. */
    _undecided() {
      if (!opts.overtimeUndecided) return false;
      Alpine.store("toast").push({
        type: "danger",
        title: "Decide the overtime first: keep or change the suggestion.",
      });
      return true;
    },
    processNone() {
      if (this._undecided()) return;
      Alpine.store("modal").confirm({
        title: "Process this trip?",
        message: "Nothing is owed either way. Processing locks the customer side of the trip.",
        variant: "gold",
        confirmText: "Process",
        onConfirm: () => this._process({}, "Processed"),
      });
    },
    processInvoice() {
      if (this._undecided()) return;
      Alpine.store("modal").confirm({
        title: "Process this trip?",
        message: `Nothing is charged: the $${opts.difference} goes on the account's next invoice. Processing locks the customer side of the trip.`,
        variant: "gold",
        confirmText: "Process",
        onConfirm: () => this._process({ collect: "invoice" }, "Processed for the invoice"),
      });
    },
    processCard() {
      if (this._undecided()) return;
      /* Part or all of it may come out of the cleaning hold (or a capture processing adopts):
       * say so rather than "charged now" (HOLD-07, HOLD-12). */
      const fromHold = Number(opts.fromHold) || 0;
      const fromCard = Number(opts.fromCard) || 0;
      const verb = fromHold > 0 ? "Collect" : "Charge";
      let message = `What the trip still owes, charged now to ${opts.card}.`;
      if (fromHold > 0 && fromCard > 0) {
        message = `$${opts.fromHold} from the cleaning hold, $${opts.fromCard} charged now to ${opts.card}.`;
      } else if (fromHold > 0) {
        message = "All of it from the cleaning hold; the card isn't charged again.";
      }
      Alpine.store("modal").confirm({
        title: `${verb} $${opts.difference}?`,
        message: `${message} Then the trip is locked.`,
        variant: "gold",
        confirmText: `${verb} $${opts.difference}`,
        onConfirm: () => this._process(
          { collect: "card" },
          `${fromHold > 0 ? "Collected" : "Charged"} $${opts.difference} and processed`,
        ),
      });
    },
    processLink() {
      if (this._undecided()) return;
      Alpine.store("modal").confirm({
        title: "Send the payment link?",
        message: `The customer gets a link to pay $${opts.difference} for this trip. The trip is locked now; the money lands when they pay.`,
        variant: "gold",
        confirmText: "Send link and process",
        onConfirm: () => this._process({ collect: "link" }, "Payment link sent; processed"),
      });
    },
    processRefund() {
      if (this._undecided()) return;
      const amount = Math.abs(Number(opts.difference)).toFixed(2);
      Alpine.store("modal").show({
        title: `Refund $${amount}?`,
        html: `${methodField()}<div class="mt-2">${reasonField("proc-refund-reason", "Why (the customer sees this on the receipt)")}</div>`,
        variant: "danger",
        confirmText: `Refund $${amount}`,
        showCancel: true,
        onConfirm: () => this._process({
          collect: "refund",
          reason: read("proc-refund-reason"),
          method: method(),
          reference: read("proc-refund-ref"),
        }, `Refunded $${amount} and processed`),
      });
    },
    processKeep() {
      if (this._undecided()) return;
      const amount = Math.abs(Number(opts.difference)).toFixed(2);
      Alpine.store("modal").show({
        title: `Hold $${amount} as credit?`,
        html: `<p class="text-[13px] text-muted mb-2">Nothing goes back now. The $${amount} stays on the books as money owed to the customer until it is refunded (Refund, from Processed). Say why.</p>${reasonField("proc-keep-reason", "e.g. Customer asked to roll it to the June booking")}`,
        variant: "gold",
        confirmText: "Hold and process",
        showCancel: true,
        onConfirm: () => this._process({ collect: "keep", reason: read("proc-keep-reason") }, "Processed; credit held"),
      });
    },
    setStatus(value, label) {
      if (value === "late_cancel" || value === "no_show") {
        return tripCancelStatus(opts.urls.status, value);
      }
      Alpine.store("modal").confirm({
        title: `Mark this trip ${label}?`,
        message: "No final status was recorded for this trip. This records what happened.",
        variant: "gold",
        confirmText: `Mark ${label}`,
        onConfirm: () => this._post(opts.urls.status, { status: value }, `Marked ${label}`).catch(() => {}),
      });
    },
    unlock() {
      Alpine.store("modal").show({
        title: "Unlock this trip?",
        html: `<p class="text-[13px] text-muted mb-2">Its times and price become editable again. The reason is recorded.</p>${reasonField("proc-unlock-reason", "e.g. Customer called about the wait")}`,
        variant: "danger",
        confirmText: "Unlock",
        showCancel: true,
        onConfirm: () => this._post(opts.urls.unlock, { reason: read("proc-unlock-reason") }, "Unlocked").catch(() => {}),
      });
    },
    addCharge() {
      Alpine.store("modal").show({
        title: "Add a charge",
        html: `<div class="grid gap-2"><input id="proc-charge-label" type="text" class="field" maxlength="80" placeholder="What for (the customer sees this, e.g. Cleaning)"><input id="proc-charge-amount" type="text" inputmode="decimal" class="field num" placeholder="Amount"></div><p class="text-[12px] text-muted mt-2">${opts.onAccount ? "Nothing is charged: it goes on the account's next invoice." : opts.cardOnFile ? "Charged to " + opts.card + "." : "No card on file: the customer gets a payment link."}</p>`,
        variant: "gold",
        confirmText: opts.onAccount ? "Add" : "Add and charge",
        showCancel: true,
        onConfirm: () => this._post(opts.urls.charge, {
          label: read("proc-charge-label"),
          amount: read("proc-charge-amount"),
          collect: opts.onAccount ? "invoice" : opts.cardOnFile ? "card" : "link",
        }, "Charge added").catch(() => {}),
      });
    },
    refund() {
      Alpine.store("modal").show({
        title: "Refund this trip",
        html: `<p class="text-[12px] text-muted mb-2">Up to $${opts.paidForTrip}, for any reason. The trip gets a credit line for it, so what it owes doesn't change.</p><div class="grid gap-2 mb-2"><input id="proc-refund-amount" type="text" inputmode="decimal" class="field num" placeholder="Amount">${reasonField("proc-refund-why", "Why (the customer sees this on the receipt)")}</div>${methodField()}`,
        variant: "danger",
        confirmText: "Refund",
        showCancel: true,
        onConfirm: () => this._post(opts.urls.refund, {
          amount: read("proc-refund-amount"),
          reason: read("proc-refund-why"),
          method: method(),
          reference: read("proc-refund-ref"),
        }, "Refunded").catch(() => {}),
      });
    },
  };
}
window.processingPane = processingPane;

/* Photos on a trip review (APC-95): the picked images go up as one multipart POST (postForm
   only sends text), then the pane reloads to show them; a refusal is a toast. */
function reviewPhotos(url) {
  return {
    busy: false,
    async upload(input) {
      const files = Array.from(input.files || []);
      if (!files.length || this.busy) return;
      const body = new FormData();
      files.forEach((file) => body.append("photos", file));
      this.busy = true;
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body,
        });
        const json = await resp.json().catch(() => ({}));
        if (!resp.ok || json.ok === false) throw new Error(json.error || "The photos didn't upload.");
        window.location.reload();
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "The photos didn't upload." });
      } finally {
        this.busy = false;
        input.value = "";
      }
    },
  };
}
window.reviewPhotos = reviewPhotos;

/* One trip's vendor invoice on the Needs vendor bill view (APC-104): the trip pane's form
   (components/payable_invoice_form.html) posting to payable_invoice. Approve and Mark paid
   stay on the trip's pane; once saved, the row says so and the trip leaves the view. */
function vendorBillRow(opts) {
  return {
    invoiceNumber: opts.number || "",
    invoiceAmount: "",
    saving: false,
    saved: null,
    async saveInvoice(form) {
      if (!String(this.invoiceAmount).trim()) {
        Alpine.store("toast").push({ type: "danger", title: "Enter the invoice amount." });
        return;
      }
      const body = new FormData(form);
      body.set("invoice_number", this.invoiceNumber || "");
      body.set("invoice_amount", this.invoiceAmount);
      this.saving = true;
      try {
        const resp = await fetch(opts.url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body,
        });
        const json = await resp.json().catch(() => ({}));
        if (!resp.ok || json.ok === false) throw new Error(json.error || "That didn't save.");
        this.saved = json.payable;
        Alpine.store("toast").push({ type: "success", title: "Invoice saved" });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "That didn't save." });
      } finally {
        this.saving = false;
      }
    },
  };
}
window.vendorBillRow = vendorBillRow;

/* A vendor bill's actions (APC-61): record the invoice, approve, mark paid, push to
   QuickBooks. Shared by the trip pane's farm-out payable (tripReviewForm spreads it in) and
   every greeter bill (payableRow), over components/payable_panel.html. `opts.payable` is
   `payables.payable_json`; `opts.urls` its invoice / approve / paid endpoints; `methodId`
   the panel's Paid-by select; `payee` who the confirm dialogs name. */
function payableActions(opts) {
  const payee = opts.payee || "the affiliate";
  return {
    payable: opts.payable,
    invoiceNumber: opts.payable ? opts.payable.invoice_number : "",
    invoiceAmount: opts.payable ? opts.payable.invoice_amount || "" : "",
    approvalNote: "",
    paidReference: "",
    saving: false,
    error: "",
    async _payableAction(url, body, done) {
      this.saving = true;
      this.error = "";
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body,
        });
        const json = await resp.json().catch(() => ({}));
        if (!resp.ok || json.ok === false) throw new Error(json.error || "That didn't save.");
        this.payable = json.payable;
        if (opts.changedEvent) this.$dispatch(opts.changedEvent);
        if (done) Alpine.store("toast").push({ type: "success", title: done });
        return json;
      } catch (e) {
        this.error = e.message || "That didn't save.";
        Alpine.store("toast").push({ type: "danger", title: this.error });
        throw e;
      } finally {
        this.saving = false;
      }
    },
    /* APC-74: push this payable's vendor, bill and payment to QuickBooks now. */
    retryPayableSync() {
      const url = this.payable && this.payable.qbo && this.payable.qbo.sync_url;
      if (!url) return;
      /* "Sent" only when the server says everything is there; otherwise its reason (the
         vendor's refusal, a missing setting, a push already in flight). */
      return this._payableAction(url, new FormData(), null)
        .then((json) => {
          if (json && json.reason) Alpine.store("toast").push({ type: "error", title: "Still not in QuickBooks", message: json.reason });
          else Alpine.store("toast").push({ type: "success", title: "Sent to QuickBooks" });
        })
        .catch(() => {});
    },
    saveInvoice(form) {
      const body = new FormData(form);
      body.set("invoice_number", this.invoiceNumber || "");
      body.set("invoice_amount", this.invoiceAmount || "");
      return this._payableAction(opts.urls.invoice, body, "Invoice saved").catch(() => {});
    },
    approvePayable() {
      const p = this.payable;
      const off = p.variance && p.variance !== "0.00";
      if (off && !this.approvalNote.trim()) {
        this.error = "Add a note saying why before approving with a difference.";
        return;
      }
      Alpine.store("modal").confirm({
        title: "Approve this payable?",
        message: `Approve $${p.invoice_amount} to ${payee} (invoice${p.invoice_number ? " #" + p.invoice_number : ""}). `
          + (off ? `That's $${Math.abs(p.variance).toFixed(2)} ${p.variance > 0 ? "more" : "less"} than the $${p.expected} expected. ` : "")
          + "It's recorded as owed; no money moves from here.",
        variant: off ? "danger" : "gold",
        confirmText: "Approve payable",
        onConfirm: () => {
          const body = new FormData();
          body.set("note", this.approvalNote);
          return this._payableAction(opts.urls.approve, body, "Payable approved").catch(() => {});
        },
      });
    },
    markPaid() {
      const field = "#" + (opts.methodId || "payable-method");
      const method = this.$root.querySelector(field)?.value || "";
      if (!method) {
        this.error = `Pick how ${payee} was paid.`;
        return;
      }
      const label = this.$root.querySelector(field + " option:checked")?.textContent || method;
      Alpine.store("modal").confirm({
        title: "Mark this payable paid?",
        message: `Record $${this.payable.invoice_amount} as paid by ${label}${this.paidReference ? " (" + this.paidReference + ")" : ""}. `
          + "This records it; it doesn't send any money.",
        variant: "gold",
        confirmText: "Mark paid",
        onConfirm: () => {
          const body = new FormData();
          body.set("method", method);
          body.set("reference", this.paidReference);
          return this._payableAction(opts.urls.paid, body, "Marked paid").catch(() => {});
        },
      });
    },
  };
}

window.payableActions = payableActions;

/* One greeter's vendor bill on the trip pane or the order page (Task 12): the same panel and
   actions as a farm-out payable, in a scope of its own. */
function payableRow(opts) {
  return payableActions({ ...opts, payee: opts.payee || "the vendor" });
}
window.payableRow = payableRow;

function tripReviewForm(opts) {
  const s = opts.state;
  return {
    state: s,
    times: opts.times,
    billable: s.billable_minutes,
    waived: s.waived,
    waiveReason: opts.waiveReason || "",
    adjusting: false,
    override: s.affiliate_overtime_overridden ? s.affiliate_overtime_amount : "",
    overrideNote: s.override_note || "",
    ...payableActions({ ...opts, urls: opts.payableUrls, changedEvent: "trip-review-changed" }),
    /* Processed (APC-102): times and the overtime decision are read-only. */
    locked: !!opts.locked,
    /* The trip's money (APC-101): what it costs, what was paid for it, the difference. */
    money: opts.money || { line_total: "0.00", allocated: "0.00", difference: "0.00" },
    logging: false,
    issueNote: "",
    busy: false,
    saving: false,
    error: "",
    owes() { return Number(this.money.difference) || 0; },
    hm(minutes) {
      if (minutes === null || minutes === undefined) return "—";
      return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
    },
    async _save(data) {
      this.saving = true;
      this.error = "";
      try {
        const res = await postForm(opts.saveUrl, data);
        this.state = res.review;
        if (res.money) this.money = res.money;
        // The server's figures win: billable tracks the suggestion until someone decides.
        if (!this.state.decided) this.billable = this.state.billable_minutes;
        this._refreshPayable();
        this.$dispatch("trip-review-changed");
        // Processing (APC-102): an overtime decision moves the price lines and what the
        // trip owes, which are server-rendered beside it.
        if (opts.mode === "processing" && ("billable_minutes" in data || "waived" in data)) {
          window.location.reload();
        }
        return true;
      } catch (e) {
        this.error = e.message || "That didn't save.";
      } finally {
        this.saving = false;
      }
    },
    saveTimes() {
      const t = this.times;
      const pickupHalf = !t.pickup_date !== !t.pickup_time;
      const dropoffHalf = !t.dropoff_date !== !t.dropoff_time;
      if (pickupHalf || dropoffHalf) return; // wait for the other half
      this._save({ ...t });
    },
    saveDecision() {
      if (this.waived && !this.waiveReason.trim()) {
        this.error = "Give a reason for waiving the overtime.";
        return;
      }
      // Unticking Waive goes back to the suggestion: the waive left billable at 0 (PROC-02).
      if (!this.waived && this.state.waived) this.billable = this.state.suggested_minutes || 0;
      this._save({
        billable_minutes: this.waived ? 0 : (this.billable || 0),
        waived: this.waived ? "1" : "0",
        waive_reason: this.waiveReason,
      });
    },
    async saveOverride() {
      if (await this._save({ override: this.override ?? "", override_note: this.overrideNote })) {
        this.adjusting = false;
      }
    },
    async clearOverride() {
      if (await this._save({ override: "", override_note: "" })) {
        this.override = "";
        this.overrideNote = "";
      }
    },
    /* The payable's expected amount follows the review until approval; re-read it. */
    _refreshPayable() {
      const p = this.payable;
      if (!p || !["invoice_missing", "awaiting_approval"].includes(p.stage)) return;
      const expected = this.state.expected_affiliate_amount;
      const variance = p.invoice_amount === null ? null : (Number(p.invoice_amount) - Number(expected)).toFixed(2);
      this.payable = { ...p, expected, variance };
    },
    rate(n) {
      this._save({ rating: n });
    },
    _reload() {
      // The processing page renders this fragment itself (APC-102): reload the page.
      if (opts.mode === "processing") return window.location.reload();
      // The panel re-fetches this fragment, so the issue list is the server's.
      this.$dispatch("trip-review-open", { url: opts.reloadUrl });
    },
    async addIssue() {
      const category = this.$root.querySelector("#issue-category")?.value || "";
      const severity = this.$root.querySelector("#issue-severity")?.value || "";
      this.busy = true;
      try {
        await postForm(opts.issueUrl, { category, severity, note: this.issueNote });
        this.$dispatch("trip-review-changed");
        this._reload();
      } catch (e) {
        this.error = e.message || "The issue wasn't logged.";
      } finally {
        this.busy = false;
      }
    },
    async resolveIssue(url) {
      this.busy = true;
      try {
        await postForm(url);
        this.$dispatch("trip-review-changed");
        this._reload();
      } catch (e) {
        this.error = e.message || "Couldn't resolve that issue.";
      } finally {
        this.busy = false;
      }
    },
    complete() {
      const st = this.state;
      const decision = st.waived
        ? "Overtime is waived."
        : st.billable_minutes
          ? `Bill ${st.billable_minutes} min of overtime ($${st.customer_overtime_total}) on the final bill.`
          : "No overtime to bill.";
      Alpine.store("modal").confirm({
        title: "Complete this review?",
        message: `${decision} Completing hands the trip to Accounting.`,
        variant: "gold",
        confirmText: "Complete review",
        onConfirm: async () => {
          try {
            await postForm(opts.completeUrl);
            this.$dispatch("trip-review-changed");
            this.$dispatch("trip-review-close");
          } catch (e) {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Couldn't complete the review" });
          }
        },
      });
    },
  };
}
window.tripReviewForm = tripReviewForm;


/* One checklist (components/task_checklist.html). After any action it re-fetches its own
   fragment and swaps itself out, so the drawer, the trip modal and the order card always
   show what the server has. Skip is inline — this may already be inside $store.modal. */
function taskChecklist(reloadUrl) {
  return {
    busy: false,
    skipping: null,
    note: "",
    error: "",
    async act(url, data = {}) {
      this.busy = true;
      this.error = "";
      try {
        await postForm(url, data);
        await this.reload();
      } catch (e) {
        this.error = e.message || "That didn't save. Try again.";
        this.busy = false;
      }
    },
    skipNow(url) {
      if (!this.note.trim()) return;
      return this.act(url, { note: this.note });
    },
    async reload() {
      const resp = await fetch(reloadUrl, { headers: { "X-Requested-With": "XMLHttpRequest" } });
      if (!resp.ok) throw new Error("Couldn't refresh the checklist.");
      const holder = document.createElement("div");
      holder.innerHTML = (await resp.text()).trim();
      const fresh = holder.querySelector("[data-checklist]");
      if (fresh) this.$root.replaceWith(fresh);
      window.dispatchEvent(new CustomEvent("tasks-changed", { detail: { url: reloadUrl } }));
    },
  };
}
window.taskChecklist = taskChecklist;

/* The checklist icon on a trip line opens that trip's checklist in the modal. */
async function openTripChecklist(url, title) {
  const modal = Alpine.store("modal");
  modal.show({ title, html: '<p class="text-muted text-[13px] mt-3">Loading…</p>', confirmText: "Done", showCancel: false });
  try {
    const resp = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
    if (!resp.ok) throw new Error();
    modal.html = `<div class="mt-3 text-left">${await resp.text()}</div>`;
  } catch (e) {
    modal.html = '<p class="text-rose-600 text-[13px] mt-3">The checklist didn\'t load. Close this and try again.</p>';
  }
}
window.openTripChecklist = openTripChecklist;

/* -------------------------------------------------- billing accounts (customer profile)
   Drives templates/billing/_billing_card.html and its two modals. The modals are x-show
   (never x-if) so the Tom Select terms pickers are in the DOM for initTomSelects() on
   load, and carry no x-transition — see _account_modal.html for the bug that rule is for.

   Every action reloads on success rather than patching the card in place: a new group
   changes the sync chips, the default marker, whether "Remove group" may show at all, and
   Phase 4's figures. Re-rendering one row would have to know all of that; the server
   already does. */
function billingCard(opts = {}) {
  return {
    // APC-42: push one record to QuickBooks now. Synced → reload to show it; still failing →
    // say why (the server's sentence), the row keeps its error.
    retrySync(url) {
      retryQboSync(url);
    },
    tab: opts.initialTab === "accounts" ? "accounts" : "cards",
    modal: null,
    saving: false,
    errors: {},
    account: { mode: "create" },
    group: { mode: "add", id: null },
    urls: opts.urls || {},
    accountTerms: opts.accountTerms || "net_30",
    // Add-group's terms list; editing a group swaps in that row's own (APC-96): each list
    // carries its record's stored term, even one QuickBooks no longer has.
    groupTerms: opts.groupTerms || null,

    init() {
      /* Remembered per viewer; private mode throws on read, and the default handed in
         above (accounts when they have one) is the right answer when it does. */
      try {
        const saved = localStorage.getItem("billing.tab");
        if (saved === "cards" || saved === "accounts") this.tab = saved;
      } catch (e) {}
    },

    go(next) {
      this.tab = next;
      try { localStorage.setItem("billing.tab", next); } catch (e) {}
    },

    close() {
      this.modal = null;
      this.errors = {};
    },

    /* Tom Select owns what the picker shows; setting the <select>'s value alone changes
       nothing on screen. Same reason as the reservation editor's vehicle picker.
       `options` ([value, label] pairs) replaces the list first, when given. */
    _setTerms(id, value, options = null) {
      const el = document.getElementById(id);
      if (!el) return;
      const ts = el.tomselect;
      if (Array.isArray(options)) {
        if (ts) {
          ts.clear(true);
          ts.clearOptions();
          ts.addOptions(options.map(([v, text]) => ({ value: v, text })));
          ts.refreshOptions(false);
        } else {
          el.replaceChildren(...options.map(([v, text]) => new Option(text, v)));
        }
      }
      if (ts) ts.setValue(value || "", true);
      else el.value = value || "";
    },

    openAccount(current = null) {
      this.errors = {};
      this.account.mode = current ? "edit" : "create";
      this.$refs.accountForm.reset();
      this.$refs.accountName.value = current ? current.name : "";
      this._setTerms("billing-account-terms", current ? current.terms : this.accountTerms);
      this.modal = "account";
      this.$nextTick(() => this.$refs.accountName.focus());
    },

    openGroup(current = null) {
      this.errors = {};
      this.group = { mode: current ? "edit" : "add", id: current ? current.id : null };
      this.$refs.groupForm.reset();
      this.$refs.groupName.value = current ? current.name : "";
      this.$refs.groupForm.elements.invoice_email.value = current ? current.email : "";
      this.$refs.groupPo.checked = !!(current && current.po);
      this._setTerms(
        "billing-group-terms",
        current ? current.terms : "",
        (current && current.options) || this.groupTerms,
      );
      this.modal = "group";
      this.$nextTick(() => this.$refs.groupName.focus());
    },

    submitAccount() {
      const url = this.account.mode === "edit" ? this.urls.update : this.urls.create;
      return this._save(url, this.$refs.accountForm);
    },

    submitGroup() {
      const url =
        this.group.mode === "edit" ? this._for(this.urls.group, this.group.id) : this.urls.addGroup;
      return this._save(url, this.$refs.groupForm);
    },

    makeDefault(id) {
      return this._act(this._for(this.urls.groupDefault, id));
    },

    removeGroup(id, name) {
      Alpine.store("modal").confirm({
        title: "Remove this account group?",
        message:
          `“${name}” will no longer be available to invoice against. Orders already ` +
          "billed to it keep their history.",
        variant: "danger",
        confirmText: "Remove group",
        onConfirm: () => this._act(this._for(this.urls.groupDelete, id)),
      });
    },

    /* The reversed URLs carry a 0 where the id goes — the same swap the reservation
       editor's assign endpoints use. */
    _for(url, id) {
      return (url || "").replace("/0/", `/${id}/`);
    },

    async _save(url, form) {
      if (this.saving) return;
      this.saving = true;
      this.errors = {};
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body: new FormData(form),
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) return window.location.reload();
        /* Field errors mark the input and leave the modal open with everything typed
           still in it; a rule refusing the change as a whole is a toast. */
        if (data.errors) this.errors = data.errors;
        else Alpine.store("toast").push({ type: "danger", title: data.error || "Could not save" });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: "Network error — could not save" });
      } finally {
        this.saving = false;
      }
    },

    async _act(url) {
      try {
        await postForm(url);
        window.location.reload();
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: e.message || "Could not save" });
      }
    },
  };
}

/* -------------------------------------------------- staff card payment (Stripe Payment Element) */
function adminCardPay(opts) {
  return {
    stripe: null,
    card: null,
    amount: opts.remaining || "",
    remaining: opts.remaining || "0.00",
    hasCard: !!opts.hasCard,
    cardBrand: opts.cardBrand || "",
    cardLast4: opts.cardLast4 || "",
    replacing: false,
    busy: false,
    error: "",
    mounted: false,

    init() {
      if (!opts.pk || typeof Stripe === "undefined") return;
      this.stripe = Stripe(opts.pk);
      if (!this.hasCard) this.mountElement();
      // Stripe re-themes a mounted element in place — no remount needed.
      this.$watch("$store.theme.mode", (m) => {
        if (this.card) this.card.setTheme(m);
      });
    },

    cents() {
      const n = Math.round(parseFloat(this.amount || "0") * 100);
      return Number.isFinite(n) ? n : 0;
    },

    /* Our own fields, not Stripe's tabbed Payment Element — see apcPay.cardFields for
       why (Bank tab, Link sign-up, Country select, none of them configurable away). */
    mountElement() {
      if (!this.stripe || this.mounted) return;
      this.$nextTick(() => {
        if (!this.$refs.cardFields) return;
        this.card = apcPay.cardFields({
          stripe: this.stripe,
          root: this.$refs.cardFields,
          staff: true,
          appearanceMode: Alpine.store("theme").mode,
          onError: (message) => {
            this.error = message;
          },
        });
      });
      this.mounted = true;
    },

    startReplace() {
      this.replacing = true;
      this.$nextTick(() => this.mountElement());
    },

    parseAmount() {
      const value = parseFloat(this.amount);
      if (!Number.isFinite(value) || value <= 0) {
        this.error = "Enter an amount greater than zero.";
        return null;
      }
      return this.amount;
    },

    async charge() {
      this.error = "";
      const amount = this.parseAmount();
      if (amount == null) return;
      if (this.hasCard && !this.replacing) return this.confirmSavedCharge(amount);
      this.busy = true;
      try {
        if (!this.card) throw new Error("Card fields are not ready.");
        const method = this.card.paymentMethod();  // throws when the name is blank
        const created = await postForm(opts.intentUrl, { amount });
        const { error, paymentIntent } = await this.stripe.confirmCardPayment(
          created.client_secret,
          { payment_method: method, return_url: window.location.href },
        );
        if (error) throw new Error(error.message);
        await postForm(opts.completeUrl, { payment_intent_id: paymentIntent.id });
        window.location.reload();
      } catch (err) {
        this.error = err.message || "Could not charge the card.";
      } finally {
        this.busy = false;
      }
    },

    /* The card on file is charged off-session the moment this posts, so it asks first,
       naming the money and the card, as Refund and Cancel & refund do. What happened comes
       back as a toast on the reloaded page (`_charge_toast` in payments/views.py). */
    confirmSavedCharge(amount) {
      const money = "$" + Number(amount).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      const brand = this.cardBrand ? this.cardBrand.charAt(0).toUpperCase() + this.cardBrand.slice(1) : "Card";
      const card = this.cardLast4 ? `${brand} ••••${this.cardLast4}` : "the card on file";
      Alpine.store("modal").confirm({
        title: `Charge ${money}?`,
        message: `This charges ${money} to ${card} now. Only a refund can undo it.`,
        variant: "gold",
        confirmText: `Charge ${money}`,
        onConfirm: async () => {
          this.busy = true;
          try {
            await postForm(opts.chargeSavedUrl, { amount });
            window.location.reload();
          } catch (err) {
            this.error = err.message || "Could not charge the card.";
            this.busy = false;
          }
        },
      });
    },

    async saveCard() {
      this.error = "";
      if (!this.card) {
        this.error = "Card fields are not ready.";
        return;
      }
      this.busy = true;
      try {
        const { error, paymentMethod } = await this.stripe.createPaymentMethod({
          type: "card",
          ...this.card.paymentMethod(),  // throws when the name is blank
        });
        if (error) throw new Error(error.message);
        const saved = await postForm(opts.saveCardUrl, { payment_method_id: paymentMethod.id });
        this.hasCard = true;
        this.replacing = false;
        this.cardBrand = saved.card_brand || this.cardBrand;
        this.cardLast4 = saved.card_last4 || this.cardLast4;
        Alpine.store("toast").push({
          type: "success",
          title: "Card saved",
          message: "The card is on file for this quote.",
        });
      } catch (err) {
        this.error = err.message || "Could not save the card.";
      } finally {
        this.busy = false;
      }
    },
  };
}
window.adminCardPay = adminCardPay;

/* -------------------------------------------------- send the customer a pay-page link */
/* send() resolves to the endpoint's answer, or undefined when nothing went out, so the
   Payment modal can put the pay link's new label on its button. */
function sendPayLink(url, title) {
  // The link the office can hand over, in both outcomes (the Send quote modal's shape).
  // Built with textContent: the link is server text.
  const showLink = (heading, variant, lead, link) => {
    const wrap = document.createElement("div");
    const intro = document.createElement("p");
    intro.className = "text-[13px] text-muted";
    intro.textContent = lead;
    const url = document.createElement("p");
    url.className = "text-[12px] text-ink break-all mt-3";
    url.textContent = link;
    wrap.append(intro, url);
    // Opened on the next macrotask so the modal that may be closing does not clobber it.
    setTimeout(
      () =>
        Alpine.store("modal").show({
          title: heading,
          variant,
          html: wrap.outerHTML,
          confirmText: "Copy link",
          cancelText: "Close",
          onConfirm: () => {
            if (navigator.clipboard) navigator.clipboard.writeText(link);
            Alpine.store("toast").push({ type: "success", title: "Link copied" });
          },
        }),
      0,
    );
  };
  return {
    busy: false,
    send() {
      if (this.busy) return Promise.resolve();
      this.busy = true;
      return postForm(url, {})
        .then((r) => {
          Alpine.store("toast").push({
            type: "success",
            title: title || "Payment link sent",
            message: "Sent by " + (r.channel === "sms" ? "text message" : "email") + ".",
          });
          if (r.link)
            showLink(
              title || "Payment link sent",
              "success",
              "Sent by " + (r.channel === "sms" ? "text message" : "email") + ". Here is the link if you need it again.",
              r.link,
            );
          return r;
        })
        .catch((e) => {
          const link = e.data && e.data.link;
          if (link) {
            showLink("Payment link not sent", "danger", e.message || "Please try again.", link);
            return;
          }
          Alpine.store("toast").push({
            type: "danger",
            title: "Could not send",
            message: e.message || "Please try again.",
          });
        })
        .finally(() => {
          this.busy = false;
        });
    },
  };
}
window.sendPayLink = sendPayLink;

/* -------------------------------------------------- the order's Payment button + modal */
/* templates/payments/_payment_modal.html (spec 2026-12-04 §5.5). The header button reads
   the order's payment choice; the panel holds payments/_payment_setup.html. Endpoints that
   change the choice answer {label, state}, and refresh() puts them on the button.
   Choosing a saved card reloads: the money card's Take payment reads the order's card. */
function paymentModal(opts) {
  const urls = opts.urls || {};
  const failed = (title) => (e) =>
    Alpine.store("toast").push({ type: "danger", title, message: e.message || "Please try again." });
  return {
    open: false,
    label: opts.label,
    state: opts.state,
    awaiting: !!opts.awaiting,
    busy: false,
    usingCard: "",
    refresh(json) {
      if (!json || !json.label) return;
      this.label = json.label;
      this.state = json.state;
    },
    setAwaiting(on) {
      if (this.busy || !urls.awaiting) return;
      this.busy = true;
      this.awaiting = on;
      postForm(urls.awaiting, { on: on ? "1" : "0" })
        .then((r) => this.refresh(r))
        .catch((e) => {
          this.awaiting = !on;
          failed("Could not change it")(e);
        })
        .finally(() => {
          this.busy = false;
        });
    },
    useCard(paymentMethodId) {
      if (this.busy || !urls.saveCard) return;
      this.busy = true;
      this.usingCard = paymentMethodId;
      postForm(urls.saveCard, { payment_method_id: paymentMethodId })
        .then(() => window.location.reload())
        .catch((e) => {
          failed("Could not use that card")(e);
          this.busy = false;
          this.usingCard = "";
        });
    },
  };
}
window.paymentModal = paymentModal;

/* -------------------------------------------------- card vault (APC-47) */
// Add card: a SetupIntent minted by the server, confirmed here with our own card fields
// (apcPay.cardFields — never the tabbed Payment Element), then read back by the server
// from Stripe. Card data only ever lives in Stripe's iframes.
function cardVault(opts) {
  return {
    adding: false,
    busy: false,
    error: "",
    stripe: null,
    card: null,
    open() {
      this.adding = true;
      this.error = "";
      this.$nextTick(() => {
        if (!this.stripe) this.stripe = Stripe(opts.pk);
        if (!this.card) {
          this.card = apcPay.cardFields({
            stripe: this.stripe,
            root: this.$refs.fields,
            staff: true,
            appearanceMode: Alpine.store("theme").mode,
            onError: (message) => {
              this.error = message;
            },
          });
        }
      });
    },
    save() {
      if (this.busy || !this.card) return;
      let paymentMethod;
      try {
        paymentMethod = this.card.paymentMethod();
      } catch (e) {
        this.error = e.message;
        return;
      }
      if (!this.card.isComplete()) {
        this.error = "Enter the full card number, expiry and CVC.";
        return;
      }
      this.busy = true;
      this.error = "";
      postForm(opts.setupUrl, {})
        .then((r) => this.stripe.confirmCardSetup(r.client_secret, { payment_method: paymentMethod }))
        .then((result) => {
          if (result.error) throw new Error(result.error.message);
          return postForm(opts.completeUrl, { setup_intent: result.setupIntent.id });
        })
        .then(() => window.location.reload())
        .catch((e) => {
          this.error = e.message || "The card could not be saved.";
        })
        .finally(() => {
          this.busy = false;
        });
    },
    makeDefault(url) {
      postForm(url, {})
        .then(() => window.location.reload())
        .catch((e) =>
          Alpine.store("toast").push({ type: "error", title: "Could not change the default", message: e.message }),
        );
    },
    remove(url, label, openOrders) {
      let message = "This card is removed from the customer and from Stripe, and taken off any order that holds it.";
      if (openOrders) {
        const many = openOrders.includes(",");
        message +=
          " " + openOrders + (many ? " still owe a balance; those balances" : " still owes a balance; that balance") +
          " won't be charged automatically until a card is saved on " + (many ? "each order." : "the order.");
      }
      message += " Past charges and refunds are not affected.";
      Alpine.store("modal").confirm({
        title: "Remove " + label + "?",
        message,
        variant: "danger",
        confirmText: "Remove card",
        onConfirm: () =>
          postForm(url, {})
            .then(() => window.location.reload())
            .catch((e) =>
              Alpine.store("toast").push({ type: "error", title: "Could not remove the card", message: e.message }),
            ),
      });
    },
  };
}
window.cardVault = cardVault;

/* -------------------------------------------------- checklistSchedule
 * Settings -> Checklist schedule. The example line under each row is computed server-side by
 * the real due-date resolver; this only asks for a fresh one (debounced) as a value changes,
 * and drives Reset / Reset all. Nothing is saved until the form is submitted.
 */
function checklistSchedule(opts = {}) {
  const timers = new WeakMap();
  // Each row's latest request: a slow answer to an earlier one must not overwrite it.
  const latest = new WeakMap();
  const parts = (row) => ({
    amount: row.querySelector('input[name^="amount__"]'),
    unit: row.querySelector('[name^="unit__"]'),
    example: row.querySelector("[data-example]"),
  });
  return {
    previewUrl: opts.previewUrl,
    queue(event) {
      const row = event.target.closest && event.target.closest("[data-row]");
      if (!row) return;
      clearTimeout(timers.get(row));
      timers.set(row, setTimeout(() => this.refresh(row), 250));
    },
    async refresh(row) {
      const { amount, unit, example } = parts(row);
      const seq = (latest.get(row) || 0) + 1;
      latest.set(row, seq);
      if (amount.value === "") {
        example.textContent = "";
        return;
      }
      const qs = new URLSearchParams({
        key: row.dataset.key,
        variant: row.dataset.variant,
        amount: amount.value,
        unit: unit.value,
      });
      try {
        const res = await fetch(`${this.previewUrl}?${qs}`, { headers: { Accept: "application/json" } });
        const data = await res.json();
        if (latest.get(row) !== seq) return;
        example.textContent = data.ok ? data.text : data.error;
      } catch (e) {
        if (latest.get(row) === seq) example.textContent = "";
      }
    },
    reset(row) {
      const { amount, unit } = parts(row);
      amount.value = row.dataset.defaultAmount;
      if (unit.tomselect) unit.tomselect.setValue(row.dataset.defaultUnit, true);
      else unit.value = row.dataset.defaultUnit;
      this.refresh(row);
    },
    resetAll() {
      Alpine.store("modal").confirm({
        title: "Reset every timing?",
        message: "Every item goes back to its default. Open tasks are re-dated when you save.",
        variant: "gold",
        confirmText: "Reset all",
        onConfirm: () => this.$root.querySelectorAll("[data-row]").forEach((row) => this.reset(row)),
      });
    },
  };
}
window.checklistSchedule = checklistSchedule;

/* -------------------------------------------------- smsSegments
 * How many texts an SMS body takes. GSM-7 text fits 160 characters in one text and 153 per
 * text once split (the extension characters ^{}\[~]|€ take two); anything outside GSM-7
 * (curly quotes, emoji, accented letters it lacks) sends as UCS-2: 70, then 67 per text,
 * counted in UTF-16 units, so an emoji takes two.
 */
const GSM_BASIC =
  "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?" +
  "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà";
const GSM_EXTENDED = "^{}\\[~]|€\f";
function smsSegments(text) {
  let septets = 0;
  let gsm = true;
  for (const ch of text) {
    if (GSM_BASIC.includes(ch)) septets += 1;
    else if (GSM_EXTENDED.includes(ch)) septets += 2;
    else {
      gsm = false;
      break;
    }
  }
  const length = gsm ? septets : text.length;
  const [single, multi] = gsm ? [160, 153] : [70, 67];
  const texts = length === 0 ? 0 : length <= single ? 1 : Math.ceil(length / multi);
  return { chars: text.length, texts, unicode: !gsm };
}
window.smsSegments = smsSegments;

/* -------------------------------------------------- messageEditor
 * Settings -> Messages -> one message (spec C section 6). Who gets it, the trigger and its
 * timing, service types and wording all live in one form; the server renders the preview
 * (with whom it would reach and the fields the trigger can fill) and the timing example, both
 * re-requested (debounced 300 ms) as the Admin edits. Everything lands via textContent.
 */
function messageEditor(state = {}) {
  const DEBOUNCE_MS = 300;
  const timers = {};
  let previewSeq = 0;
  const later = (key, fn) => {
    clearTimeout(timers[key]);
    timers[key] = setTimeout(fn, DEBOUNCE_MS);
  };
  const PASSENGERS =
    "the lead passenger if one is marked, else every passenger with a mobile, else the booking contact";
  return {
    trigger: state.trigger,
    audience: state.audience,
    direction: state.direction || "after",
    sms: !!state.sms,
    email: !!state.email,
    enabled: !!state.enabled,
    picked: state.picked || [],
    services: state.services || [],
    staffEmails: state.staffEmails || [],
    chips: state.chips || [],
    combines: !!state.combines,
    to: [],
    smsTo: "",
    emailTo: "",
    last: "",
    smsText: null,
    // The preview failed and returned no rendered text: the counter stays blank rather
    // than counting the raw wording, placeholders and all.
    smsUnknown: false,
    init() {
      this.updateCounter();
      this.refreshPreview();
      this.$watch("picked", () => this.queuePreview());
      this.$watch("services", () => this.queuePreview());
    },
    get meta() {
      return state.triggers[this.trigger] || { audiences: [], behaviour: [] };
    },
    get isClick() {
      return !!this.meta.click;
    },
    get clickLabel() {
      return this.meta.label || "";
    },
    get hasTiming() {
      return !!this.meta.timing;
    },
    get isDate() {
      return !!this.meta.date;
    },
    get anchorWord() {
      return this.isDate ? `${this.direction} ${this.meta.anchor}` : "after it happens";
    },
    get noTimingText() {
      return this.meta.untimed || "";
    },
    get triggerChanged() {
      return !!state.originalTrigger && this.trigger !== state.originalTrigger;
    },
    get ruleLines() {
      // The trigger's per-day line only while the draft really combines (the server says,
      // from its wording, audience and built-in rules, with each preview).
      const own = (this.meta.behaviour || []).filter(
        (line) => this.combines || line !== this.meta.combineLine,
      );
      return own.concat(this.triggerChanged ? [] : state.builtIns || []);
    },
    get emailOnly() {
      return this.email && !this.sms;
    },
    get hiddenNote() {
      return this.emailOnly && (this.audience === "customer" || this.audience === "affiliate");
    },
    get hiddenText() {
      return "Passengers and drivers only get texts, so they're hidden while this message is email-only.";
    },
    get chosen() {
      const textOnly = state.textOnly || [];
      return this.picked.filter(
        (key) => (state.audienceKeys[this.audience] || []).includes(key) && !(this.emailOnly && textOnly.includes(key)),
      );
    },
    get whoLine() {
      if (this.audience === "staff") {
        return "Goes to the staff emails above. Staff messages are never held for quiet hours.";
      }
      if (!this.chosen.length) {
        return "Nobody is ticked, so this message won't send. It shows as a problem on the Messages page.";
      }
      const parts = this.chosen.map((key) => {
        if (key === "passengers") return PASSENGERS;
        if (key === "driver") return "the driver's cell on the assignment";
        if (key === "company") return "the affiliate company's phone and email";
        return `the ${(state.labels[key] || key).toLowerCase()}`;
      });
      let line = `Goes to ${parts.join("; plus ")}.`;
      if (this.audience === "customer") line += " Farmed-in orders send to the sending operator instead.";
      return line;
    },
    get serviceLine() {
      return this.services.length
        ? "Only for trips with one of these service types."
        : "None picked, so it goes for every service type.";
    },
    get chipGroups() {
      const groups = [];
      for (const chip of this.chips) {
        let group = groups.find((g) => g.name === chip.group);
        if (!group) groups.push((group = { name: chip.group, chips: [] }));
        group.chips.push(chip);
      }
      return groups;
    },
    allowed(audience) {
      return (this.meta.audiences || []).includes(audience);
    },
    setAudience(audience) {
      if (!this.allowed(audience) || audience === this.audience) return;
      this.audience = audience;
      this.picked = audience === "planner" ? ["planner"] : [];
      this.queuePreview();
    },
    setTrigger(key) {
      if (!key || key === this.trigger || !state.triggers[key]) return;
      this.trigger = key;
      if (!this.allowed(this.audience)) this.setAudience(this.meta.audiences[0]);
      if (!this.isDate) this.direction = "after";
      this.queueTiming();
      this.queuePreview();
    },
    setDirection(value) {
      this.direction = value;
      this.queueTiming();
    },
    addStaffEmail() {
      const input = this.$refs.staffInput;
      const value = (input.value || "").trim().replace(/,$/, "");
      if (value && !this.staffEmails.includes(value)) this.staffEmails.push(value);
      input.value = "";
      this.queuePreview();
    },
    removeStaffEmail(index) {
      this.staffEmails.splice(index, 1);
      this.queuePreview();
    },
    box(name) {
      return this.$root.querySelector(`[name="${name}"]`);
    },
    target() {
      const boxes = [];
      if (this.sms) boxes.push("sms_body");
      if (this.email) boxes.push("subject", "email_body");
      const name = boxes.includes(this.last) ? this.last : boxes[0];
      return name ? this.box(name) : null;
    },
    insert(key) {
      const el = this.target();
      if (!el) return;
      el.focus();
      el.setRangeText(`{${key}}`, el.selectionStart, el.selectionEnd, "end");
      el.dispatchEvent(new Event("input", { bubbles: true }));
    },
    queue(event) {
      const name = event.target.name;
      if (name === "timing_amount" || name === "timing_unit") {
        this.queueTiming();
        return;
      }
      if (name === "sms_body") this.updateCounter();
      if (name === "enabled" || name === "trigger" || !name) return;
      this.queuePreview();
    },
    queuePreview() {
      later("preview", () => this.refreshPreview());
    },
    queueTiming() {
      later("timing", () => this.refreshTiming());
    },
    updateCounter() {
      const counter = this.$root.querySelector("[data-counter]");
      const box = this.box("sms_body");
      if (!counter || !box) return;
      if (this.smsUnknown) {
        counter.textContent = "";
        return;
      }
      const text = this.smsText !== null ? this.smsText : box.value;
      const { chars: n, texts, unicode } = smsSegments(text);
      const note = unicode ? " (special characters: fewer per text)" : "";
      counter.textContent = `${n} character${n === 1 ? "" : "s"} · ${texts} text${texts === 1 ? "" : "s"}${note}`;
    },
    async refreshPreview() {
      const form = this.$root.querySelector("#message-form");
      const body = new URLSearchParams(new FormData(form));
      const seq = ++previewSeq;
      const error = this.$root.querySelector("[data-preview-error]");
      const label = this.$root.querySelector("[data-sample-label]");
      const fail = (text, data) => {
        error.textContent = text;
        error.classList.remove("hidden");
        label.classList.add("hidden");
        // Count the rendered text when the failed answer still carried one.
        const sms = data && typeof data.sms === "string" ? data.sms : null;
        this.smsText = sms;
        this.smsUnknown = sms === null;
        this.updateCounter();
      };
      try {
        const res = await fetch(state.previewUrl, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body,
        });
        const data = await res.json().catch(() => null);
        if (seq !== previewSeq) return;
        if (data && data.fields) this.chips = data.fields;
        if (!data || (!data.ok && !data.errors)) {
          fail("Preview unavailable. Check the text and try again.", data);
          return;
        }
        if (!data.ok) {
          fail(Object.values(data.errors)[0] || "Preview unavailable. Check the text and try again.", data);
          return;
        }
        error.classList.add("hidden");
        error.textContent = "";
        label.classList.toggle("hidden", data.source !== "Sample order");
        for (const channel of ["email", "sms"]) {
          const pane = this.$root.querySelector(`[data-preview="${channel}"]`);
          if (pane) pane.textContent = data[channel];
        }
        this.combines = !!data.combines;
        this.to = data.to || [];
        this.smsTo = data.sms_to || "";
        this.emailTo = data.email_to || "";
        this.smsText = data.sms;
        this.smsUnknown = false;
      } catch (e) {
        if (seq === previewSeq) fail("Preview unavailable. Check the text and try again.");
        return;
      }
      this.updateCounter();
    },
    async refreshTiming() {
      const example = this.$root.querySelector("[data-example]");
      const amount = this.box("timing_amount");
      const unit = this.box("timing_unit");
      if (!this.hasTiming || !amount || amount.value === "") {
        example.textContent = "";
        return;
      }
      const qs = new URLSearchParams({
        trigger: this.trigger,
        direction: this.direction,
        amount: amount.value,
        unit: unit ? unit.value : "",
      });
      try {
        const res = await fetch(`${state.timingUrl}?${qs}`, { headers: { Accept: "application/json" } });
        const data = await res.json();
        example.textContent = data.ok ? data.text : data.error || "Example unavailable.";
      } catch (e) {
        example.textContent = "Example unavailable.";
      }
    },
    confirmReset() {
      Alpine.store("modal").confirm({
        title: "Reset to the original?",
        message: "Its wording, people, timing, trigger, service types and switch go back to how the message came.",
        variant: "gold",
        confirmText: "Reset",
        onConfirm: () => document.getElementById("message-reset-form").submit(),
      });
    },
    confirmArchive() {
      Alpine.store("modal").confirm({
        title: "Archive this message?",
        message: "It stops sending and leaves the Messages page. Anything already sent keeps its history.",
        variant: "danger",
        confirmText: "Archive",
        onConfirm: () => document.getElementById("message-archive-form").submit(),
      });
    },
  };
}
window.messageEditor = messageEditor;

/* -------------------------------------------------- quoteWorkspace */
/* -------------------------------------------------- quoteWorkspace
 * The quote screen around the trips: the header's autosave, Send quote, Copy to dates and
 * Duplicate. The editor itself is reservationEditor() below, opened by a window event.
 */
function quoteWorkspace(opts = {}) {
  return {
    leadId: opts.leadId,
    updateUrl: opts.updateUrl,
    sendQuoteUrl: opts.sendQuoteUrl,
    leadId: opts.leadId,
    updateUrl: opts.updateUrl,
    saveUrl: opts.saveUrl,
    sendQuoteUrl: opts.sendQuoteUrl,
    acUrl: opts.acUrl,
    // The seeded Private/tail-number carrier's pk (2026-08-29 §3) — lets the Verify gate
    // recognise it client-side the same way `Stop.verify_available` does server-side.
    // One trip to reopen the editor on straight after load — Create Return Trip (APC-15)
    // redirects here with ?edit=<pk> so the dispatcher lands on the new trip's blank date.
    // PricingConfig's default vendor share, pre-filled on a new trip (spec 2026-09-05 §3.4).
    // What a new trip starts with on this lead. Empty except on a wedding, whose trips
    // the office builds by hand — all on the same day, all the same occasion.
    header: opts.header || {},
    depositPct: 50,
    sending: false,
    // The wedding's Edit details modal. Opens itself when the workspace was reached
    // with ?wedding=1, i.e. straight from the New wedding button.
    weddingOpen: !!opts.weddingOpen,
    // How many vehicles the open trip's linked set had when the editor opened (APC-14).
    // 1 means it stands alone. Kept off `draft` because it is not part of the payload —
    // `draft.quantity` is the target size, this is where it started, and the difference
    // is what decides whether saving grows a set, shrinks one, or leaves it be.
    // Set once the agent gives the drop-off a day / a time of its own; until then each
    // follows the pickup.  Component state, not draft state — neither may ride along in
    // the save payload.
    _saved: null,

    // The header phone is a <phone-input> on x-model="header.phone": leaving it with a new
    // number saves it, unless it can't be dialled. Then it is flagged and kept out of every
    // save until fixed, so it never takes another field's edit down with it.
    phoneInvalid: false,
    onPhoneChange(e) {
      const el = e.target;
      this.phoneInvalid = !el.isValid();
      el.input.classList.toggle("field-error", this.phoneInvalid);
      if (this.phoneInvalid) {
        Alpine.store("toast").push({
          type: "danger",
          title: "Invalid phone number",
          message: "Check the number for the country you selected.",
        });
        return;
      }
      this.saveHeader().then((ok) => ok || el.uncommit());
    },

    saveHeader() {
      const changed = {};
      for (const [key, value] of Object.entries(this.header)) {
        if (key === "phone" && this.phoneInvalid) continue;
        if (!this._saved || this._saved[key] !== value) changed[key] = value;
      }
      // Resolves to whether the save was taken (true when there was nothing to save), so
      // a <phone-input> whose change ran it can be uncommitted and retried on leaving.
      if (Object.keys(changed).length === 0) return Promise.resolve(true);

      const body = new URLSearchParams(changed);
      return fetch(this.updateUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": getCookie("csrftoken"),
        },
        body,
      }).then((r) => {
        if (r.ok) {
          // What was posted, not the whole header: a flagged phone was left out.
          this._saved = { ...this._saved, ...changed };
          Alpine.store("toast").push({ type: "success", title: "Saved" });
          return true;
        }
        r.json()
          .then((d) =>
            Alpine.store("toast").push({
              type: "danger",
              title: "Could not save",
              message: d.error || "",
            }),
          )
          .catch(() =>
            Alpine.store("toast").push({ type: "danger", title: "Could not save" }),
          );
        return false;
      }).catch(() => {
        Alpine.store("toast").push({ type: "danger", title: "Network error — could not save" });
        return false;
      });
    },

    // Channel picker — never window.confirm. Options reflect whichever contact fields are
    // currently on file (booleans only; no contact PII is interpolated into the html string).
    openSendQuoteModal() {
      if (this.sending) return;
      const hasEmail = !!(this.header.email && this.header.email.trim());
      const hasPhone = !!(this.header.phone && this.header.phone.trim());
      const row = (id, label, available) =>
        '<label class="flex items-center gap-2 py-1' + (available ? "" : " opacity-50") + '">' +
        '<input type="checkbox" id="' + id + '"' + (available ? " checked" : " disabled") + '> ' +
        label + (available ? "" : ' <span class="text-[11px] text-muted">(none on file)</span>') +
        "</label>";
      Alpine.store("modal").show({
        title: "Send quote",
        variant: "gold",
        html:
          '<p class="text-[13px] text-muted mb-2">Choose how to send this quote to the customer.</p>' +
          row("sq-channel-email", "Email", hasEmail) +
          row("sq-channel-sms", "Text message", hasPhone),
        confirmText: "Send",
        showCancel: true,
        cancelText: "Cancel",
        onConfirm: () => {
          const channels = [];
          const emailEl = document.getElementById("sq-channel-email");
          const smsEl = document.getElementById("sq-channel-sms");
          if (emailEl && emailEl.checked) channels.push("email");
          if (smsEl && smsEl.checked) channels.push("sms");
          if (!channels.length) {
            Alpine.store("toast").push({ type: "danger", title: "Choose at least one channel" });
            return;
          }
          return this.sendQuote(channels);
        },
      });
    },

    sendQuote(channels) {
      if (this.sending) return;
      channels = channels && channels.length ? channels : ["email", "sms"];
      this.sending = true;
      const body = new URLSearchParams();
      channels.forEach((c) => body.append("channels", c));
      return fetch(this.sendQuoteUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": getCookie("csrftoken"),
        },
        body,
      })
        .then(async (r) => {
          const data = await r.json().catch(() => ({}));
          if (!data.ok) {
            Alpine.store("toast").push({
              type: "danger", title: "Couldn't send quote",
              message: data.error || "Please try again.",
            });
            return;
          }
          const delivery = data.delivery || {};
          const attempted = Object.keys(delivery);
          const sent = attempted.filter((c) => delivery[c] && delivery[c].sent);
          const failed = attempted.filter((c) => !(delivery[c] && delivery[c].sent));

          if (failed.length === 0) {
            Alpine.store("toast").push({
              type: "success", title: "Quote sent",
              message: "Sent via " + sent.join(" and ") + ".",
            });
            setTimeout(() => window.location.reload(), 800);
            return;
          }

          const failLines = failed
            .map((c) => (
              "<p class='text-[12px] text-rose-600 mt-1'>" + escapeHtml(c) + ": " +
              escapeHtml((delivery[c] && delivery[c].error) || "delivery failed") + "</p>"
            ))
            .join("");
          // This runs inside the promise chain that openSendQuoteModal's onConfirm returns,
          // which the modal store's accept() awaits before calling close(). Opening a second
          // modal here directly would be immediately clobbered by that close() — schedule it
          // for the next macrotask so it lands after accept() is done closing the first one.
          const showFailureModal = () => Alpine.store("modal").show({
            title: sent.length ? "Quote saved — partially delivered" : "Quote saved — but not delivered",
            variant: "danger",
            html:
              "<p class='text-[13px] text-muted'>The deposit link is ready" +
              (sent.length ? ", and sent via " + escapeHtml(sent.join(" and ")) + ", but " : ", but ") +
              "the following didn't go out:</p>" + failLines +
              "<p class='text-[12px] text-muted mt-3'>Copy the link to send manually:</p>" +
              "<p class='text-[12px] text-ink break-all mt-1'>" + escapeHtml(data.link) + "</p>",
            confirmText: "Copy link", cancelText: "Close",
            onConfirm: () => {
              if (navigator.clipboard) navigator.clipboard.writeText(data.link || "");
              window.location.reload();
            },
            onCancel: () => window.location.reload(),
          });
          setTimeout(showFailureModal, 0);
        })
        .catch(() =>
          Alpine.store("toast").push({ type: "danger", title: "Network error — could not send quote" })
        )
        .finally(() => { this.sending = false; });
    },


    money(n) { return "$" + Math.round(n || 0).toLocaleString(); },

    init() {
      // Snapshot so saveHeader() posts only what changed; posting the whole header would
      // let one invalid stored phone 400 every other edit.
      this._saved = { ...this.header };
    },
  };
}
window.quoteWorkspace = quoteWorkspace;

/* ------------------------------------------------- duplicate a trip (APC-14 sibling)
 * Global, not a quoteWorkspace() member: components/trip_line.html renders the same trip
 * on the quote and on the order page, and Alpine falls through to window for a name its
 * own scope does not carry — so one copy serves both.
 */
function duplicateReservation(pk) {
  const submit = (n) => {
    const count = Math.max(1, Math.min(20, Math.floor(Number(n)) || 1));
    const form = document.getElementById(`form-dup-${pk}`);
    if (!form) return;
    form.querySelector('input[name="count"]').value = count;
    form.submit();
  };

  // Chip and box states, written out in full: the JIT only emits classes it can
  // read as literal strings, and these are assembled at runtime.
  const CHIP = "px-2.5 py-1 rounded-lg ring-1 text-[13px] font-semibold transition-colors";
  const CHIP_ON = "bg-goldl ring-gold text-goldd";
  const CHIP_OFF = "ring-line text-ink hover:bg-goldl";
  const BOX = "field text-[13px] text-center";
  const BOX_ON = "ring-gold";
  const BOX_OFF = "text-muted";

  /* The picker is plain DOM, not Alpine: the modal renders `html` through x-html,
   * which Alpine never scans for directives. A chip only *selects* — cloning takes a
   * second, deliberate click on Duplicate, because the chips used to submit on their
   * own click and a mis-aimed ×3 costs four deletes to undo. */
  const dup = {
    count: 1, // what Duplicate will use, unless the box has taken over
    custom: false, // the free-text box owns the count
    input() {
      return document.getElementById("apc-dup-count");
    },
    pick(n) {
      this.count = n;
      this.custom = false;
      // One visible number, so there is never a question of which one Duplicate uses.
      const box = this.input();
      box.value = "";
      box.readOnly = true;
      this.paint();
    },
    /* readOnly, not disabled: a disabled input never receives the click asking for it. */
    useCustom() {
      if (this.custom) return;
      this.custom = true;
      const box = this.input();
      box.readOnly = false;
      // accept() always closes the modal, so a blank box has no second chance to ask.
      box.value = String(this.count);
      box.select();
      this.paint();
    },
    paint() {
      document.querySelectorAll("[data-dup-chip]").forEach((el) => {
        const on = !this.custom && Number(el.dataset.dupChip) === this.count;
        el.className = `${CHIP} ${on ? CHIP_ON : CHIP_OFF}`;
        el.setAttribute("aria-pressed", on ? "true" : "false");
      });
      this.input().className = `${BOX} ${this.custom ? BOX_ON : BOX_OFF}`;
    },
    value() { return this.custom ? this.input().value : this.count; },
  };
  window.__apcDup = dup;

  // ×1 ships already selected — Duplicate means something without touching a chip.
  const chip = (n) =>
    `<button type="button" data-dup-chip="${n}" aria-pressed="${n === 1}"
       onclick="window.__apcDup.pick(${n})"
       class="${CHIP} ${n === 1 ? CHIP_ON : CHIP_OFF}">×${n}</button>`;

  Alpine.store("modal").show({
    variant: "info",
    title: "Duplicate reservation",
    confirmText: "Duplicate",
    html: `
      <p class="text-[13px] leading-relaxed">Add copies of this trip — a wedding
      shuttle running several identical vehicles, say. Each copy stays independently editable.</p>
      <div class="mt-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Number of copies">
        ${[1, 2, 3, 5].map(chip).join("\n            ")}
        <span class="inline-block w-20"><input id="apc-dup-count" type="number" min="1" max="20"
          readonly placeholder="Other" aria-label="A number of copies of your own"
          onfocus="window.__apcDup.useCustom()" onclick="window.__apcDup.useCustom()"
          class="${BOX} ${BOX_OFF}"></span>
      </div>`,
    onConfirm: () => submit(dup.value()),
  });
}
window.duplicateReservation = duplicateReservation;

/* ------------------------------------------- reservationEditor (extracted 2026-09-19)
 * The trip editor, as a component of its own.
 *
 * It used to live inside quoteWorkspace() and read ~45 of its members, so the only screen
 * that could edit a trip was the quote: the order page had to link back to it to change a
 * pickup time, and the dispatch drawer could not offer it at all.
 *
 * Nothing on the page holds a reference to this — a trip line opens it by dispatching
 * `reservation-edit` / `reservation-new` on the window, the same way the drawer is opened.
 * That is what lets any screen listing trips include the modal and open it from whatever
 * Alpine scope its own rows happen to sit in.
 */
function reservationEditor(opts = {}) {
  // The server's transfer stop rule, word for word (apps/reservations/drafts.py).
  const TRANSFER_STOP_LIMIT = "Transfers allow one extra stop. Switch the trip to Hourly to add more.";
  const HOURLY_TO_TRANSFER_STOPS = "Remove extra stops first: a transfer allows one.";
  /* Stop types (APC-143), mirroring Stop.StopType and drafts.STOP_ENDS_MESSAGE. The first
   * stop is always the Pickup and the last the Drop-off; a row between is any of the three. */
  const STOP_ENDS_MESSAGE = "A trip starts with a pickup and ends with a drop-off.";
  const STOP_TYPE_LABELS = { pickup: "Pickup", dropoff: "Drop-off", stop: "Stop" };
  /* A stop's flight side when nobody chose one (models.STOP_DIRECTION_DEFAULT). */
  const STOP_DIRECTION_DEFAULT = { pickup: "arrival", dropoff: "departure", stop: "" };
  const positionType = (i, n) => (i === 0 ? "pickup" : i === n - 1 ? "dropoff" : "stop");
  const newStop = (type) => ({ type, address: "", note: "", name: "", time: "", lat: "", lng: "", airport: "", airportCode: "", hasScheduledService: false, airline: "", flight: "", direction: "", verify: null, verifying: false });
  return {
    leadId: opts.leadId ?? null,
    saveUrl: opts.saveUrl,
    acUrl: opts.acUrl,
    /* Where to fetch one trip's draft, "<pk>" standing in for its id. Set on the dispatch
     * board, which spans every customer and so is handed no trips up front. */
    draftUrl: opts.draftUrl || "",
    /* Whose lead the open trip belongs to. On the board that is not the page's lead —
     * there isn't one — so it comes back with the fetched draft and the save uses it. */
    draftLeadId: null,
    /* Set when the edit was opened from the dispatch drawer: the panel to put back when
     * the editor closes. The drawer is still open underneath — reloading the board out
     * from under the dispatcher would lose the trip they were working. */
    returnDrawerUrl: null,
    savedSomething: false,
    /* The driver section. Its options are fetched when the editor opens rather than
     * serialized into a page that may list twenty trips, and assigning posts to the very
     * endpoints the dispatch drawer posts to — the rules stay in dispatch.services. */
    assignUrls: opts.assignUrls || {},
    /* The shared coverage fragment's HTML, fetched when the editor opens a saved trip.
     * It used to be a JSON payload driving a second set of radio lists here — see
     * templates/dispatch/_coverage_controls.html for why there is only one now. */
    coverageHtml: "",
    privateAirlineId: opts.privateAirlineId ?? null,
    openEditorId: opts.openEditorId ?? null,
    /* The booking contact, named in the passenger-text fallback line. A page holding one
     * lead's trips knows it up front; the dispatch board's fetched draft brings its own. */
    bookingContactName: opts.bookingContactName || "",
    defaultCostRatio: opts.defaultCostRatio ?? 65,
    /* Mirrors TripExtra.Kind and its labels (apps/reservations/models.py). Five kinds, no
     * "Wait time": on a transfer the Overtime line already is the wait. */
    extraKinds: ["cleaning", "tolls", "parking", "credit", "other"],
    extraLabels: { cleaning: "Cleaning fee", tolls: "Tolls", parking: "Parking", credit: "Credit", other: "Custom" },
    tripDefaults: opts.tripDefaults || {},
    reservations: opts.reservations || [],
    vehicles: opts.vehicles || [],
    editorOpen: false,
    draftIsNew: false,
    /* The walk-through (spec 2026-12-04 §5.4). A new trip moves forward one checked step
     * at a time; a saved one opens on step 2 with every step a click away. The labels are
     * repeated in the template's stepper so it renders before Alpine does. */
    steps: [
      { n: 1, label: "Type" },
      { n: 2, label: "When & who" },
      { n: 3, label: "Route" },
      { n: 4, label: "Price" },
    ],
    step: 1,
    furthestStep: 1,
    passengersSkipped: false,
    /* The first field Next found missing ("date", "pickup"…); its hint shows while empty. */
    invalidField: "",
    /* What the trip was when it was opened, for the server's transfer grandfathering:
     * a saved transfer keeps extra stops it already had until one is added. */
    openedType: "",
    cardAtOpen: null,
    stopsAtOpen: 0,
    groupSizeAtOpen: 1,
    applyToGroup: false,
    dropoffPinned: false,
    dropoffTimePinned: false,
    draft: null,
    /* A new trip as it opened, so dismissing can tell an untouched one from one with work in it. */
    pristineDraft: "",
    _stopResults: {},
    /* The route step (option D): one row open at a time (-1 = all folded), and the middle
     * row whose type menu is showing (null = none). Never part of the posted draft. */
    openStop: -1,
    typeMenu: null,
    stopTypes: ["pickup", "dropoff", "stop"],

    blankReservation() {
      const v = this.vehicles.length ? this.vehicles[0] : null;
      return {
        tripType: "transfer", serviceType: this.tripDefaults.serviceType || "",
        date: this.tripDefaults.date || "", time: "",
        dropoffDate: "", dropoffTime: "",
        vehicle: v ? v.id : "",
        pax: 1, quantity: 1, passengerList: [],
        rate: v ? v.rate : 0, hours: "", minHours: v ? v.transferMin : 0,
        travelHours: v ? v.travelHours : 0, garageHours: v ? v.garageHours : 0,
        gratuityPct: 0, gratuityFlat: 0,
        discountPct: 0, discountFlat: 0, discountMode: "flat",
        overtimeHours: 0, extras: [], greeters: [],
        affiliateCost: 0, costRatioPct: this.defaultCostRatio, vendorPayMode: "factor",
        international: false,
        stops: [newStop("pickup"), newStop("dropoff")],
      };
    },
    money(n) { return "$" + Math.round(n || 0).toLocaleString(); },
    /* Cents kept. The cost calculator's whole job is landing on an exact dime, so rounding
     * $1,538.50 to "$1,539" in its own preview would hide the thing being previewed. */
    money2(n) {
      return "$" + (Number(n) || 0).toLocaleString(undefined, {
        minimumFractionDigits: 2, maximumFractionDigits: 2,
      });
    },

    init() {
      this.draft = this.blankReservation();
      // Reopen on the trip named by ?edit=<pk> (Create Return Trip, APC-15).
      if (this.openEditorId != null) {
        this.$nextTick(() => this.editReservation(Number(this.openEditorId)));
      }
    },

    // ---- reservation editor ----
    syncVehicleSelect() {
      this.$nextTick(() => {
        const el = document.getElementById("f-res-vehicle");
        if (el && el.tomselect) el.tomselect.setValue(this.draft.vehicle || "", true);
        // Same trip: the service picker is a Tom Select too, and setValue() is the only
        // way to move it — the underlying <select> is not what the widget renders.
        const st = document.getElementById("f-res-service");
        if (st && st.tomselect) st.tomselect.setValue(this.draft.serviceType || "", true);
      });
    },
    newReservation() {
      this.returnDrawerUrl = null;
      this.draftLeadId = this.leadId;
      this.draft = this.blankReservation();
      this.pristineDraft = this.draftSnapshot();
      this.groupSizeAtOpen = 1;
      this.applyToGroup = false;
      this.dropoffPinned = false;
      this.dropoffTimePinned = false;
      this.draftIsNew = true;
      this.openedType = "";
      this.cardAtOpen = null;
      this.stopsAtOpen = 0;
      this.resetRoute();
      this.resetSteps(1);
      this.editorOpen = true;
      this.syncVehicleSelect();
    },
    /* `step` lets an opener land on the part it is about (Trip review's Edit price → 4). */
    editReservation(id, drawerUrl = null, step = null) {
      this.returnDrawerUrl = drawerUrl || null;
      const r = this.reservations.find((x) => x.id === id);
      if (r) return this.openDraft(r, this.leadId, step);
      // Not one of this page's trips: fetch it, if this screen knows where from.
      if (!this.draftUrl) return;
      fetch(this.draftUrl.replace("0", String(id)), { headers: { "X-Requested-With": "XMLHttpRequest" } })
        .then((res) => {
          if (!res.ok) throw new Error("not found");
          return res.json();
        })
        .then((body) => {
          this.bookingContactName = body.bookingContactName || "";
          this.openDraft(body.draft, body.leadId, step);
        })
        .catch(() =>
          Alpine.store("toast").push({ type: "danger", title: "Could not open that trip" }),
        );
    },
    openDraft(r, leadId, step = null) {
      this.draftLeadId = leadId ?? this.leadId;
      this.draft = JSON.parse(JSON.stringify(r));
      this.draft.quantity = Number(this.draft.quantity) || 1;
      if (!Array.isArray(this.draft.passengerList)) this.draft.passengerList = [];
      this.groupSizeAtOpen = this.draft.quantity;
      this.applyToGroup = false;   // never carried over from the last trip edited
      if (!(Number(this.draft.hours) > 0)) this.draft.hours = "";  // a stored 0 is "no override" — show an empty box, not "0"
      // A stop already linked to a cached flight opens with its pill shown. `pill` comes
      // from the server draft; `verify` is client-only and keyed so any edit reverts it.
      // A draft from before stop types (an open tab, a fetched one) takes them by place.
      const count = this.draft.stops.length;
      this.draft.stops.forEach((s, i) => {
        if (!STOP_TYPE_LABELS[s.type]) s.type = positionType(i, count);
      });
      this.draft.stops.forEach((s, i) => {
        s.verify = s.pill ? { key: this.flightKey(i), pill: s.pill } : null;
        s.verifying = false;
        delete s.pill;
      });
      this.draftIsNew = false;
      if (!Array.isArray(this.draft.extras)) this.draft.extras = [];
      if (!Array.isArray(this.draft.greeters)) this.draft.greeters = [];
      this.draft.greeters.forEach((g) => { g.uid = ++this.greeterUid; });
      if (!(Number(this.draft.overtimeHours) > 0)) this.draft.overtimeHours = 0;
      // The $/% toggle has no column of its own — infer it from which field carries a
      // value, the same precedence the model applies (flat wins).
      this.draft.discountMode = Number(this.draft.discountPct) > 0 ? "pct" : "flat";
      // Open the cost calculator already expanded when this trip was priced from a cost,
      // so the number behind the rate is visible rather than hidden a click away.
      // Flat wins whenever a flat rate is set — the same inference the discount uses.
      this.draft.vendorPayMode = Number(this.draft.affiliateCost) > 0 ? "flat" : "factor";
      if (!(Number(this.draft.costRatioPct) > 0)) this.draft.costRatioPct = this.defaultCostRatio;
      // A stored trip that already ends on another day, or at a time of its own, keeps
      // both through pickup edits.
      this.dropoffPinned = !!this.draft.dropoffDate && this.draft.dropoffDate !== this.draft.date;
      this.dropoffTimePinned =
        !!this.draft.dropoffTime && this.draft.dropoffTime !== this.derivedDropoffTime();
      this.openedType = this.draft.tripType;
      this.cardAtOpen = {
        tripType: this.draft.tripType, vehicle: String(this.draft.vehicle || ""),
        minHours: this.draft.minHours,
      };
      this.stopsAtOpen = this.draft.stops.length;
      this.resetRoute();
      this.resetSteps(Number(step) >= 1 && Number(step) <= this.steps.length ? Number(step) : 2);
      this.editorOpen = true;
      // Older rows can predate the derived drop-off — fill it so the hourly
      // read-out shows the end time instead of the "set a date" prompt.
      this.onHoursChanged();
      this.syncVehicleSelect();
      this.loadCoverage();
    },

    /* ---- steps ----------------------------------------------------------------
     * Every step's fields stay in the DOM (x-show, never x-if) so Tom Select and flatpickr
     * keep their instances; moving between steps only changes which section shows. */
    get isNew() { return this.draftIsNew; },
    resetSteps(n) {
      this.invalidField = "";
      this.passengersSkipped = false;  // asked afresh each time the editor opens a trip
      this.furthestStep = this.draftIsNew ? n : this.steps.length;
      this.showStep(n);
    },
    showStep(n) {
      this.step = n;
      this.furthestStep = Math.max(this.furthestStep, n);
      this._stopResults = {};  // a suggestion list on <body> must not outlive its step
      if (this.$refs && this.$refs.stepBody) this.$refs.stepBody.scrollTop = 0;
    },
    /* The field a step still needs, in the order the agent reads them; "" when done.
     * Only dates, times, vehicle and the route's ends: the rest has a usable default. */
    missingField(n) {
      const d = this.draft;
      if (n === 2) {
        if (!d.date) return "date";
        if (!d.time) return "time";
        if (!d.vehicle) return "vehicle";
      }
      if (n === 3) {
        if (!String(d.stops[0].address || "").trim()) return "pickup";
        if (!String(d.stops[d.stops.length - 1].address || "").trim()) return "dropoff";
      }
      // A Custom extra with an amount needs a name; a blank-amount row is dropped on save.
      if (n === 4 && (d.extras || []).some((x) => x.kind === "other" && Number(x.amount) > 0 && !String(x.label || "").trim())) {
        return "extra-label";
      }
      return "";
    },
    stepValid(n) { return !this.missingField(n); },
    /* A new trip can revisit any step it has reached; a saved one can go anywhere. */
    stepReachable(n) { return !this.draftIsNew || n <= this.furthestStep; },
    stepDone(n) { return n !== this.step && n <= this.furthestStep && this.stepValid(n); },
    /* Forward on a new trip checks each step it passes and stops on the first gap. */
    goTo(n) {
      const forward = n > this.step;
      if (this.draftIsNew && forward) {
        for (let k = this.step; k < n; k++) {
          const missing = this.missingField(k);
          if (missing) {
            this.showStep(k);
            this.markMissing(missing);
            return;
          }
          // Leaving "When & who": ask before a later step can stop the walk.
          if (k === this.step && this.mustAskAboutPassengers()) return this.askAboutPassengers(n);
        }
      } else if (forward && this.mustAskAboutPassengers()) {
        return this.askAboutPassengers(n);
      }
      this.invalidField = "";
      this.showStep(n);
    },
    mustAskAboutPassengers() {
      return this.step === 2 && !this.passengersSkipped && !this.namedPassengerCount();
    },
    /* Leaving "When & who" with nobody named (feedback A8): texts would go to the booking
     * contact, so ask once per opening. After the step's own checks, never on Back, never
     * on Save. Deferred a tick like `dismissEditor`, so no event still in flight reaches
     * the shared modal opened under it. */
    askAboutPassengers(n) {
      setTimeout(() => Alpine.store("modal").confirm({
        title: "No passengers added",
        message: "No passengers are named on this trip. Passenger texts will go to the "
          + "booking contact. Continue without adding one?",
        variant: "gold",
        confirmText: "Continue",
        cancelText: "Add passenger",
        onConfirm: () => { this.passengersSkipped = true; this.goTo(n); },
        onCancel: () => this.focusPassengerName(),
      }), 0);
    },
    /* "Add passenger" on that question: a row to type into, focused. */
    focusPassengerName() {
      if (!this.draft.passengerList.some((p) => !p.name.trim())) return this.addPassenger();
      this.focusPassengerInput((inputs) => inputs.find((el) => !el.value.trim()));
    },
    /* Focus one of the rows' Name fields, once the rows have rendered. */
    focusPassengerInput(pick) {
      if (!this.$nextTick) return;
      this.$nextTick(() => {
        const inputs = this.$root ? this.$root.querySelectorAll('input[aria-label="Passenger name"]') : [];
        const el = pick(Array.from(inputs));
        if (el) el.focus();
      });
    },
    next() { if (this.step < this.steps.length) this.goTo(this.step + 1); },
    /* A step's "Choose a …" error goes as soon as its field has a value (fix round 1),
     * rather than staying until the next Next. Called from each checked field's change. */
    clearFilledError() {
      if (this.invalidField && this.missingField(this.step) !== this.invalidField) this.invalidField = "";
    },
    /* Escape on a time picker can leave its default in the box without firing the input
     * event x-model listens for, so the draft (and the step check) never saw it. On close,
     * a value the draft lacks is handed over as that input event. */
    onPickerClose(el, model) {
      const fp = el && el._flatpickr;
      if (!fp) return;
      fp.config.onClose.push(() => {
        if (el.value !== (model() || "")) el.dispatchEvent(new Event("input", { bubbles: true }));
      });
    },
    markMissing(field) {
      this.invalidField = field;
      // A route end's address lives in its row: open it so the box can take focus.
      if (field === "pickup") this.openStop = 0;
      if (field === "dropoff") this.openStop = this.draft.stops.length - 1;
      if (!this.$nextTick) return;
      this.$nextTick(() => {
        const el = this.$root && this.$root.querySelector(`[data-field="${field}"]`);
        if (!el) return;
        el.scrollIntoView({ block: "nearest" });
        // The address boxes are plain inputs; the pickers would pop open on focus.
        if (el.tagName === "INPUT") el.focus();
      });
    },
    /* The step owning a field the server refused, so the agent sees what to fix. Messages
     * from apps/reservations/drafts.py; anything unlisted leaves the step where it is. */
    stepForError(message) {
      const owners = [
        [TRANSFER_STOP_LIMIT, 3], [HOURLY_TO_TRANSFER_STOPS, 3],
        ["a reservation needs at least a pickup and a drop-off", 3],
        [STOP_ENDS_MESSAGE, 3], ["unknown stop type", 3],
        ["flight number", 3], ["tail number", 3], ["choose an airline", 3],
        ["unknown airport", 3], ["choose arriving or departing", 3],
        ["drop-off must be after pickup", 2], ["invalid date", 2], ["invalid time", 2],
        ["invalid passenger count", 2], ["invalid trip type", 1], ["name the custom extra", 4],
        ["travel and garage time", 4],
        ["an hourly greeter", 4], ["unknown greeter", 4], ["greeter hours", 4], ["greeter prices", 4],
        ["Greeter ", 4], ["invalid greeter", 4],
      ];
      const hit = owners.find(([text]) => message.startsWith(text));
      return hit ? hit[1] : null;
    },

    /* The route row a refused save is about. The server's message names the problem, not
     * the stop, so this finds the first row it can be: a flight number that does not
     * fit, an airport row for airline and airport errors, else a row with no address.
     * -1 = none to point at. */
    stopForError(message) {
      const stops = this.draft.stops;
      const blank = (v) => !String(v || "").trim();
      const find = (test) => stops.findIndex(test);
      const airport = (s) => !!s.airport;
      if (message.startsWith("flight number"))
        return find((s) => airport(s) && !blank(s.flight) && !/^\d{1,6}$/.test(String(s.flight).trim()));
      if (message.startsWith("tail number"))
        return find((s) => airport(s) && !blank(s.flight) && !/^N[0-9A-Z]{1,5}$/i.test(String(s.flight).trim()));
      if (message.startsWith("choose an airline")) return find((s) => airport(s) && s.airline);
      if (message.startsWith("unknown airport")) return find(airport);
      if (message.startsWith("choose arriving or departing"))
        return find((s, i) => airport(s) && !this.isEndStop(i));
      return find((s) => blank(s.address));
    },

    /* ---- passenger list (spec C §1) ----------------------------------------------
     * Who passenger texts reach: the lead if marked, else everyone with a mobile, else
     * the booking contact. The server decides again at send time; this only says so. */
    /* A new row with its Name field focused. Focus left on "+ Add passenger" made every
     * space typed press it again, adding blank rows (fix wave C, M-1). */
    addPassenger() {
      this.draft.passengerList.push({ name: "", mobile: "", lead: false });
      this.focusPassengerInput((inputs) => inputs[inputs.length - 1]);
    },
    removePassenger(i) {
      this.draft.passengerList.splice(i, 1);
    },
    makeLead(p) {
      this.draft.passengerList.forEach((x) => { x.lead = false; });
      p.lead = true;
    },
    /* The row's lead button: marks this passenger (and no one else), or unmarks them. */
    toggleLead(p) {
      if (p.lead) p.lead = false;
      else if (p.mobile.trim()) this.makeLead(p);
    },
    /* A lead needs a mobile to be texted, so clearing the number clears the lead. */
    onPassengerMobile(p) {
      if (!p.mobile.trim()) p.lead = false;
    },
    namedPassengerCount() {
      return this.draft.passengerList.filter((p) => p.name.trim()).length;
    },
    mobilePassengers() {
      return this.draft.passengerList.filter((p) => p.mobile.trim());
    },
    passengerLabel(p) {
      return p.name.trim() || p.mobile.trim();
    },
    leadPassengerLabel() {
      const p = this.draft.passengerList.find((x) => x.lead);
      return p ? this.passengerLabel(p) : "";
    },
    passengerMode() {
      if (this.draft.passengerList.some((p) => p.lead && p.mobile.trim())) return "lead";
      return this.mobilePassengers().length ? "mobiles" : "contact";
    },

    /* ---- coverage ------------------------------------------------------------
     *
     * One fetch of the shared fragment, which brings its own Alpine component and its own
     * endpoints with it. Nothing about assigning lives here any more. */

    loadCoverage() {
      this.coverageHtml = "";
      // Opened from the drawer? That has the same controls already open behind this —
      // don't offer a second live form for the same trip on the same screen.
      if (this.returnDrawerUrl || this.draftIsNew || !this.draft.id) return;
      const url = (this.assignUrls.coverage || "").replace("/0/", `/${this.draft.id}/`);
      if (!url) return;
      fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } })
        .then((r) => (r.ok ? r.text() : ""))
        .then((html) => {
          this.coverageHtml = html;
          // Injected markup is not in the DOM when initTomSelects ran on load, so the
          // pickers inside it would stay plain <select>s without this.
          this.$nextTick(() => initTomSelects(this.$root));
        })
        .catch(() => { /* the trip still edits — coverage just isn't offered */ });
    },

    /* Closing decides what the screen behind has to do about it.
     *
     * From the dispatch drawer, the drawer is still open underneath, so a save puts the
     * fresh panel back into it and the dispatcher carries on where they were. Everywhere
     * else the page lists the trips, so it has to re-read them. Either way, closing
     * without having saved anything leaves the screen alone. */
    closeEditor() {
      this.editorOpen = false;
      this._stopResults = {};  // the suggestion lists live on <body>, outside the editor
      this.cancelRechecks();
      const drawerUrl = this.returnDrawerUrl;
      const saved = this.savedSomething;
      this.returnDrawerUrl = null;
      this.savedSomething = false;
      if (drawerUrl) {
        if (saved) window.dispatchEvent(new CustomEvent("drawer-open", { detail: { url: drawerUrl } }));
        return;
      }
      if (saved) window.location.reload();
    },
    /* The draft as text, less the flight check's client-only state. */
    draftSnapshot() {
      return JSON.stringify(this.draft, (key, value) =>
        key === "verify" || key === "verifying" || key === "autoName" || key === "visited"
          ? undefined : value);
    },
    /* Escape, the backdrop and the header X. A new trip with anything entered asks first: one
     * stray click used to throw the whole walk-through away. A saved trip and an untouched new
     * one close straight away; the footer's Cancel and the Save buttons never come here. */
    dismissEditor() {
      if (!this.editorOpen) return;  // the Escape listener is on the window, open or not
      if (!this.draftIsNew || this.draftSnapshot() === this.pristineDraft) return this.closeEditor();
      // Not in this tick: the Escape that got here is still on its way to the shared modal's
      // own window listener, which would cancel a confirm opened under it.
      setTimeout(() => Alpine.store("modal").confirm({
        title: "Discard this trip?",
        variant: "danger",
        confirmText: "Discard",
        onConfirm: () => this.closeEditor(),
      }), 0);
    },
    /* "Copy Reservation ×N" — the wedding-shuttle case is several identical minibuses on
     * one itinerary (feedback B1). Opens the shared modal (never a native prompt); the
     * chosen count rides on the hidden per-row form, which posts normally. */
    applyVehicleRateCard() {
      const v = this.vehicles.find((x) => String(x.id) === String(this.draft.vehicle));
      // No (active) vehicle → no rate card → no minimum. Min hours is read-only, so a
      // stale number here would be billed with no way to correct it.
      this.draft.minHours = v ? (this.draft.tripType === "hourly" ? v.hourlyMin : v.transferMin) : 0;
      // Travel and garage time come with the rate card and stay editable (APC-142).
      this.draft.travelHours = v ? v.travelHours : 0;
      this.draft.garageHours = v ? v.garageHours : 0;
      if (v) this.draft.rate = v.rate;
      this.cardAtOpen = null;  // the trip is on today's card now, see applyTypeMinimum
      this.onHoursChanged();   // the minimum is what's billed until overridden → end time moves
      this.clearFilledError();
    },
    /* Transfers are same-day unless told otherwise, so the pickup date carries the
       drop-off date with it — one box to fill instead of two.  Give the drop-off its
       own day and it pins: later pickup edits leave it where the agent put it.
       Hourly ignores all of this; there the drop-off is derived from the hours. */
    mirrorDropoffDate() {
      if (this.draft.tripType !== "transfer" || this.dropoffPinned || !this.draft.date) return;
      // Same day — unless the clock has wrapped: an 11:30 PM pickup dropping at 12:30 AM
      // lands tomorrow.
      const d = new Date(this.draft.date + "T00:00");
      if (this.draft.time && this.draft.dropoffTime && this.draft.dropoffTime < this.draft.time) {
        d.setDate(d.getDate() + 1);
      }
      this.draft.dropoffDate = localDate(d);
    },
    onPickupDateChanged() {
      // A pinned drop-off that now falls before the pickup is an impossible trip — let it follow again.
      if (this.dropoffPinned && this.draft.dropoffDate && this.draft.dropoffDate < this.draft.date) {
        this.dropoffPinned = false;
      }
      this.mirrorDropoffDate();
      this.onHoursChanged();
      this.clearFilledError();
    },
    /* An hour covers most point-to-point runs — a starting point to correct, not a
       claim.  It keeps following the pickup until the agent sets a time of their own;
       from then on the time is theirs and nothing moves it.  Tracking (rather than
       filling an empty box once) is what keeps a moved pickup from leaving a drop-off
       stranded before it — a trip that is invalid and nothing here validates. */
    derivedDropoffTime() {
      if (!this.draft.time) return "";
      const start = new Date("2000-01-01T" + this.draft.time);
      return isNaN(start) ? "" : new Date(start.getTime() + 3600000).toTimeString().slice(0, 5);
    },
    onPickupTimeChanged() {
      if (this.draft.tripType === "transfer" && !this.dropoffTimePinned) {
        this.draft.dropoffTime = this.derivedDropoffTime();
      }
      this.mirrorDropoffDate();
      this.onHoursChanged();
      this.clearFilledError();
    },
    onDropoffDateChanged() {
      this.dropoffPinned = !!this.draft.dropoffDate && this.draft.dropoffDate !== this.draft.date;
    },
    onDropoffTimeChanged() {
      this.dropoffTimePinned = this.draft.dropoffTime !== this.derivedDropoffTime();
      this.mirrorDropoffDate();
    },
    onHoursChanged() {              // hourly: derive drop-off from pickup + billed hours
      if (this.draft.tripType !== "hourly") return;
      const hours = this.billedHours(this.draft);
      if (!this.draft.date || !this.draft.time || !hours) return;
      const start = new Date(this.draft.date + "T" + this.draft.time);
      const end = new Date(start.getTime() + hours * 3600000);
      this.draft.dropoffDate = localDate(end);  // not toISOString(): that is the UTC date
      this.draft.dropoffTime = end.toTimeString().slice(0, 5);
    },
    /* A transfer is pickup, drop-off and one extra stop — the rule reservation_save
     * enforces. A trip saved as a transfer with more keeps them until a stop is added,
     * exactly as the server grandfathers it. */
    extraStops() { return this.draft.stops.length - 2; },
    transferGrandfathered() {
      return !this.draftIsNew && this.openedType === "transfer"
        && this.draft.stops.length <= this.stopsAtOpen;
    },
    setDraftType(t) {
      if (t === "transfer" && this.draft.tripType !== "transfer"
          && this.extraStops() >= 2 && !this.transferGrandfathered()) {
        Alpine.store("modal").alert({
          title: "Too many stops for a transfer",
          message: HOURLY_TO_TRANSFER_STOPS,
          variant: "gold",
        });
        return;
      }
      this.draft.tripType = t;
      this.applyTypeMinimum();
    },
    /* Flipping the type swaps the minimum hours and nothing else: the trip keeps the rate,
     * travel and garage time it was quoted at, whatever the vehicle costs today. Back on the
     * type it opened with, it gets its own minimum back. A retired vehicle is not in the
     * list, so its trip keeps the minimum it has: 0 would price the trip at nothing. */
    applyTypeMinimum() {
      const was = this.cardAtOpen;
      const vehicle = String(this.draft.vehicle || "");
      const v = this.vehicles.find((x) => String(x.id) === vehicle);
      if (was && was.tripType === this.draft.tripType && was.vehicle === vehicle) {
        this.draft.minHours = was.minHours;
      } else if (v) {
        this.draft.minHours = this.draft.tripType === "hourly" ? v.hourlyMin : v.transferMin;
      } else if (!vehicle) {
        this.draft.minHours = 0;
      }
      this.onHoursChanged();
      this.clearFilledError();
    },
    /* Add a stop at any gap: `at` is the index the new row takes, between the Pickup and
     * the Drop-off. A transfer allows one extra stop; past that, offer Hourly first. */
    insertStopAt(at) {
      if (this.draft.tripType === "transfer" && this.extraStops() >= 1) {
        Alpine.store("modal").confirm({
          title: "Switch to Hourly?",
          message: "Transfers allow one extra stop. Switch this trip to Hourly?",
          variant: "gold",
          confirmText: "Switch to Hourly",
          onConfirm: () => {
            this.setDraftType("hourly");
            this._insertStop(at);
          },
        });
        return;
      }
      this._insertStop(at);
    },
    /* The route's own "Add stop": a Stop just before the final Drop-off. */
    addStop() { this.insertStopAt(this.draft.stops.length - 1); },
    _insertStop(at) {
      const i = Math.min(Math.max(1, at), this.draft.stops.length - 1);
      if (this.openStop !== -1) this.draft.stops[this.openStop].visited = true;
      this.draft.stops.splice(i, 0, newStop("stop"));
      this._stopResults = {};
      this.typeMenu = null;
      this.openStop = i;
      this.focusStopField(i, "data-stop-input");
    },
    removeStop(i) {
      if (this.isEndStop(i)) return;
      this.draft.stops.splice(i, 1);
      this._stopResults = {};
      this.typeMenu = null;
      this.openStop = -1;
    },
    /* Reorder among the middle rows only: the Pickup stays first and the Drop-off last. */
    moveStop(i, delta) {
      const j = i + delta, last = this.draft.stops.length - 1;
      if (i < 1 || i >= last || j < 1 || j >= last) return;
      const [row] = this.draft.stops.splice(i, 1);
      this.draft.stops.splice(j, 0, row);
      this._stopResults = {};
      if (this.openStop === i) this.openStop = j;
    },
    isEndStop(i) { return i === 0 || i === this.draft.stops.length - 1; },
    stopTypeLabel(t) { return STOP_TYPE_LABELS[t] || ""; },
    /* A middle row's type, from its label's menu. An airport row takes the new type's
     * flight side, as the server would for a row with none (staff can still flip it). */
    setStopType(i, t) {
      this.typeMenu = null;
      if (this.isEndStop(i) || !STOP_TYPE_LABELS[t]) return;
      const s = this.draft.stops[i];
      s.type = t;
      if (s.airport && STOP_DIRECTION_DEFAULT[t]) s.direction = STOP_DIRECTION_DEFAULT[t];
      this.focusStopField(i, "data-stop-type-btn");
    },
    toggleTypeMenu(i) {
      if (this.isEndStop(i)) return;
      this.typeMenu = this.typeMenu === i ? null : i;
      if (this.typeMenu !== null && this.$nextTick) {
        this.$nextTick(() => {
          const menu = document.querySelector && document.querySelector("[data-stop-type-menu]");
          if (!menu) return;
          const item = menu.querySelector('[aria-checked="true"]') || menu.querySelector("button");
          if (item) item.focus();
        });
      }
    },
    /* Escape or a click elsewhere: the menu goes, the row stays as it was. */
    closeTypeMenu(refocus = false) {
      const i = this.typeMenu;
      this.typeMenu = null;
      if (refocus && i !== null) this.focusStopField(i, "data-stop-type-btn");
    },
    /* The menu opens on <body> (the step body scrolls and would cut it off), under its
     * label, or above it when there is no room below. */
    placeTypeMenu(el) {
      if (this.typeMenu === null) return;
      const btn = this.$root && this.$root.querySelector(`[data-stop-type-btn="${this.typeMenu}"]`);
      if (!btn) return;
      const r = btn.getBoundingClientRect();
      const GAP = 4, HEIGHT = el.offsetHeight || 132;
      const up = window.innerHeight - r.bottom - GAP < HEIGHT && r.top > HEIGHT;
      Object.assign(el.style, {
        left: Math.max(8, r.left) + "px",
        top: up ? "" : r.bottom + GAP + "px",
        bottom: up ? window.innerHeight - r.top + GAP + "px" : "",
      });
    },
    /* Arrow keys walk the menu's three items. */
    moveTypeFocus(event, delta) {
      const items = Array.from(event.currentTarget.querySelectorAll("button"));
      const at = items.indexOf(document.activeElement);
      const next = items[(at + delta + items.length) % items.length];
      if (next) next.focus();
    },
    toggleStop(i) {
      this.typeMenu = null;
      if (this.openStop === i) return this.foldStop(i, false);
      if (this.openStop !== -1) this.draft.stops[this.openStop].visited = true;
      this.openStop = i;
    },
    /* Close the open row. With `advance` (the default), open the next row still missing an
     * address, looking below first and then from the top, and put the cursor in it. */
    foldStop(i, advance = true) {
      if (this.openStop !== i) return;
      const stops = this.draft.stops;
      stops[i].visited = true;
      this.closeStopRow(i);
      this.openStop = -1;
      if (!advance) return;
      for (let k = 1; k < stops.length; k++) {
        const j = (i + k) % stops.length;
        if (!String(stops[j].address || "").trim()) {
          this.openStop = j;
          this.focusStopField(j, "data-stop-input");
          return;
        }
      }
    },
    /* Focus left the open row for somewhere else on the page: the row is done. Its own
     * pop-ups (the suggestions, a time picker, the airline list, the type menu) sit on
     * <body> and do not count as leaving; neither does focus going nowhere (a click on
     * plain text, a row being removed). */
    stopFocusOut(i, event) {
      if (this.openStop !== i) return;
      const to = event.relatedTarget;
      if (!to || (event.currentTarget && event.currentTarget.contains(to))) return;
      if (to.closest && to.closest("[data-stop-list], [data-stop-type-menu], .flatpickr-calendar, .ts-dropdown")) return;
      this.foldStop(i, false);
    },
    /* A folded row whose address was left empty. */
    stopMissing(i) {
      const s = this.draft.stops[i];
      return this.openStop !== i && !!s.visited && !String(s.address || "").trim();
    },
    /* The row a trip opens on: the first missing an address, else none. */
    resetRoute() {
      this.typeMenu = null;
      this.openStop = this.draft.stops.findIndex((s) => !String(s.address || "").trim());
    },
    focusStopField(i, attr) {
      if (!this.$nextTick) return;
      this.$nextTick(() => {
        const el = this.$root && this.$root.querySelector(`[${attr}="${i}"]`);
        if (el) el.focus();
      });
    },
    /* The first and last stop happen at the trip's own times — shown against the row
       instead of asking for them twice. The server mirrors them onto the stops. */
    stopTime(i, len) {
      if (i === 0) return staffClock(this.draft.time);
      if (i === len - 1) return staffClock(this.draft.dropoffTime);
      return "";
    },
    /* The time a folded row shows: the trip's own at the ends, a middle stop's own. */
    stopClock(i) {
      const n = this.draft.stops.length, s = this.draft.stops[i];
      if (i === 0 || i === n - 1) return this.stopTime(i, n);
      return s.time ? staffClock(s.time) : "";
    },
    /** Hourly drop-off is derived from hours — read out rather than edited. */
    dropoffLabel() {
      const d = this.draft.dropoffDate, t = this.draft.dropoffTime;
      if (!d || !t) return "";
      const dt = new Date(d + "T" + t);
      if (isNaN(dt)) return "";
      const day = dt.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
      return day + " · " + staffClock(t);
    },

    /* ---- stop address autocomplete (airport-aware; mirrors bookingStops) ---- */
    _stopResults: {},
    stopRow(i) { return this._stopResults[i] || { open: false, list: [], active: -1 }; },
    /* The International trip box changed: a list open under the old scope searches again
     * (type "Heathrow", tick the box, see London without retyping); the rest are dropped. */
    onInternationalChanged() {
      const open = Object.keys(this._stopResults).filter((i) => this._stopResults[i].open);
      this._stopResults = {};
      open.forEach((i) => this.searchStop(Number(i)));
    },
    searchStop(i) {
      const s = this.draft.stops[i];
      const q = (s.address || "").trim();
      if (!q) { this._stopResults[i] = { open: false, list: [], active: -1 }; return; }
      geocodeSearch(this.acUrl, q, null, null, undefined, !!this.draft.international).then((rs) => {
        // A late answer opens nothing it no longer belongs to (fix round 1): the list lives on
        // <body>, so off the Route step it drew as a sliver at the top-left, or over a confirm.
        if (!this.editorOpen || this.step !== 3 || Alpine.store("modal").open) return;
        if (this.draft.stops[i] !== s || (s.address || "").trim() !== q) return;
        const list = rankByProximity(rs, null, null);
        this._stopResults[i] = { open: true, list, active: list.length ? 0 : -1 };
      });
    },
    /* A point of interest names the stop (feedback A4): its name goes in the place-name
     * field ("IAD - Washington Dulles International Airport" for an airport) and its
     * street, when the result has one, in the address. With no street on file the address
     * keeps the place's name ("Washington Dulles International Airport, Dulles, VA"), never
     * a bare "Dulles, VA" staff can't check. Never over a name staff typed: only
     * an empty name, or the one this editor filled in last time for this stop (`autoName`,
     * client-only). A plain street clears that auto-filled name and leaves a typed one.
     * The shared formatAddressLine is untouched: the public widget and portals use it. */
    /* `j` -1 (Enter with the list showing and nothing highlighted) takes the first result. */
    chooseStop(i, j) {
      const row = this.stopRow(i); const r = row.list[j < 0 ? 0 : j]; if (!r) return;
      const s = this.draft.stops[i];
      const place = r.is_airport
        ? [r.airport_code, r.landmark_name].filter(Boolean).join(" - ")
        : r.landmark_name || "";
      const ownName = !!s.autoName && s.name === s.autoName;
      const naming = !!place && (!(s.name || "").trim() || ownName);
      if (naming) {
        s.name = place;
        s.autoName = place;
      } else if (!place) {
        // A street: the place the editor named is gone, so is its name.
        if (ownName) s.name = "";
        s.autoName = "";
      }
      s.address = formatAddressLine(place && r.line1 ? { ...r, landmark_name: "" } : r);
      s.lat = r.latitude || ""; s.lng = r.longitude || "";
      // Picked from the airport directory → the flight row appears for this stop.
      s.airport = r.is_airport ? String(r.airport_id || "") : "";
      s.airportCode = r.is_airport ? (r.airport_code || "") : "";
      // Gates the Verify button (spec 2026-08-29 finding 2) — a real IATA code alone
      // isn't enough; Andrews/Manassas-style fields have one with no flights to look up.
      s.hasScheduledService = r.is_airport ? !!r.has_scheduled_service : false;
      this._stopResults[i] = { open: false, list: [], active: -1 };
      // An airport still needs its flight: stay open on the flight number. A street is
      // done: fold, and move on to the next row missing an address.
      if (r.is_airport) {
        if (!this.isEndStop(i) && !s.direction) s.direction = STOP_DIRECTION_DEFAULT[s.type] || "";
        this.focusStopField(i, "data-stop-flight");
      } else {
        this.foldStop(i);
      }
    },
    closeStopRow(i) { this._stopResults[i] = { open: false, list: [], active: -1 }; },
    /* The suggestion list opens on <body> (x-teleport), so the step body's overflow can't cut
     * it off under the last stop now that the panel fits its content (fix wave C, I-1). It is
     * fixed to its input: under it, or above it when there is too little room below and more
     * above, never taller than the room it has. Called on open, scroll and resize. */
    placeStopList(el, i) {
      if (!this.stopRow(i).open) return;
      const input = this.$root && this.$root.querySelector(`[data-stop-input="${i}"]`);
      if (!input) return;
      const r = input.getBoundingClientRect();
      const GAP = 6, EDGE = 8, TALLEST = 300, ENOUGH = 160;
      const below = window.innerHeight - r.bottom - GAP - EDGE;
      const above = r.top - GAP - EDGE;
      const up = below < ENOUGH && above > below;
      Object.assign(el.style, {
        left: r.left + "px",
        width: r.width + "px",
        top: up ? "" : r.bottom + GAP + "px",
        bottom: up ? window.innerHeight - r.top + GAP + "px" : "",
        maxHeight: Math.min(TALLEST, up ? above : below) + "px",
      });
    },
    /* Typing in the address by hand: it is no longer the airport or the place picked, so
     * the airport fields go, and so does a name the editor filled in for that place. */
    onStopAddressInput(s) {
      s.airport = ""; s.airportCode = "";
      if (s.autoName && s.name === s.autoName) s.name = "";
      s.autoName = "";
      this.clearFilledError();
    },

    /* ---- flight verification (spec 2026-08-29 §7.3) ---- */
    /* The ends are fixed — the Pickup meets an arrival, the Drop-off catches a departure; a
       middle stop is whatever the user toggled, else its type's side. Mirrors
       drafts.parse_draft. */
    stopDirection(i) {
      if (i === 0) return "arrival";
      if (i === this.draft.stops.length - 1) return "departure";
      const s = this.draft.stops[i];
      return s.direction || STOP_DIRECTION_DEFAULT[s.type] || "";
    },
    /* The time a stop's flight is looked up near: its own for a middle stop, else the
       pickup time. Part of the key, so changing it clears the pill and its warning. */
    verifyTime(i) {
      const s = this.draft.stops[i];
      return (i === 0 ? this.draft.time : s.time) || this.draft.time || "";
    },
    /* The day a stop's flight is looked up on: the drop-off's for a departure at the
       drop-off (an overnight run to the airport flies the next morning), else the trip
       date. Same rule as Stop.flight_lookup_date and flights.link_flights. */
    verifyDate(i) {
      const last = i > 0 && i === this.draft.stops.length - 1;
      if (last && this.stopDirection(i) === "departure") {
        return this.draft.dropoffDate || this.draft.date;
      }
      return this.draft.date;
    },
    flightKey(i) {
      const s = this.draft.stops[i];
      return [s.airport, s.airline, s.flight, this.stopDirection(i), this.verifyDate(i),
              this.verifyTime(i)].join("|");
    },
    /* Words the warning under a flight that doesn't fit the stop (Flight.pill): its type. */
    stopPosition(i) { return this.draft.stops[i].type; },
    /* A verified arriving flight on the pickup that lands after the pickup time (owner
     * feedback 2026-12-05). Both are in the airport's clock: the pickup is local to the
     * pickup address, and the pill's `date_local`/`time_local` are local to the airport.
     * A warning only; "Match landing time" (matchLanding) is the one-click fix. */
    pickupBeforeLanding() {
      const p = this.verifyPill(0);
      const hhmm = (t) => {
        const [h, m] = String(t || "").split(":");
        return h && m ? h.padStart(2, "0") + ":" + m.slice(0, 2) : "";
      };
      const timed = ["verified", "on_time", "delayed", "landed"];
      if (!p || p.direction !== "arrival" || !timed.includes(p.state)) return null;
      const lands = hhmm(p.time_local), pickup = hhmm(this.draft.time);
      if (!lands || !p.date_local || !pickup || !this.draft.date) return null;
      if (`${this.draft.date} ${pickup}` >= `${p.date_local} ${lands}`) return null;
      return { code: p.code, lands, abbr: p.tz_abbr || "" };
    },
    landingWarningText() {
      const f = this.pickupBeforeLanding();
      if (!f) return "";
      return `Pickup ${staffClock(this.draft.time)} is before ${f.code} lands at ${f.lands}` +
        (f.abbr ? ` ${f.abbr}.` : ".");
    },
    /* Move the pickup to the landing (date too, for a flight landing after midnight). The
     * drop-off follows as it does for a typed change, and the pill stays: it is the same
     * flight, so it is re-keyed rather than cleared. */
    matchLanding() {
      const flag = this.pickupBeforeLanding();
      if (!flag) return;
      const s = this.draft.stops[0];
      const day = s.verify.pill.date_local;
      if (this.draft.date !== day) {
        this.draft.date = day;
        this.onPickupDateChanged();
      }
      this.draft.time = flag.lands;
      this.onPickupTimeChanged();
      s.verify = { ...s.verify, key: this.flightKey(0) };
    },
    /* The pill shown for a row — only while every value it was checked against is unchanged. */
    verifyPill(i) {
      const v = this.draft.stops[i].verify;
      return v && v.key === this.flightKey(i) ? v.pill : null;
    },
    /* A tail number (the seeded Private carrier) has no scheduled flight number for
       aviationstack to look up — Verify must not be offered (2026-08-29 §3), mirroring
       `Stop.verify_available` server-side. */
    isPrivateAirline(i) {
      const s = this.draft.stops[i];
      return this.privateAirlineId != null && String(s.airline || "") === String(this.privateAirlineId);
    },
    canVerify(i) {
      const s = this.draft.stops[i];
      return !s.verifying
        && !this.isPrivateAirline(i)
        && !!(s.airport && s.hasScheduledService && s.airline && s.flight && this.stopDirection(i) && this.draft.date)
        && this.draft.date >= localDate(new Date());
    },
    verifyReason(i) {
      const s = this.draft.stops[i];
      if (!s.hasScheduledService) return "This airport has no scheduled passenger service";
      if (this.isPrivateAirline(i)) return "Private flights aren't in any airline's schedule to verify";
      if (!s.airline) return "Choose the airline first";
      if (!s.flight) return "Enter the flight number";
      if (!this.stopDirection(i)) return "Choose Arriving or Departing to verify";
      if (!this.draft.date) return "Set the trip date first";
      if (this.draft.date < localDate(new Date())) return "Trip date has passed";
      return "Check this flight with aviationstack";
    },
    async verifyStop(i, recheck = false) {
      const s = this.draft.stops[i];
      const key = this.flightKey(i);
      if (!recheck) this.cancelRechecks(s);  // a manual check replaces a pending one
      if (!this.canVerify(i)) return recheck ? this.endRecheck(s, key) : undefined;
      s.verifying = true;
      const pill = await verifyFlight({
        airport: s.airport, airline: s.airline, flight: s.flight,
        direction: this.stopDirection(i), date: this.verifyDate(i),
        time: this.verifyTime(i), position: this.stopPosition(i), recheck,
      });
      s.verifying = false;
      // No answer: a pending "Still checking" ends either way — a manual check has
      // already cancelled its timer, so nothing else would.
      if (pill) s.verify = { key, pill };
      else this.endRecheck(s, key);
      if (pill && pill.recheck_after && !recheck) this.scheduleRecheck(s, key, pill.recheck_after);
    },
    /* The automatic re-check got no answer (network, a 503, or the stop can't be verified
     * any more): nothing is still checking, so a pill that says so for this key swaps to
     * the final not-found wording the server sent with it. */
    endRecheck(s, key) {
      const v = s.verify;
      if (!v || v.key !== key || !v.pill.recheck_after) return;
      const { recheck_after: _wait, warning_final: final, ...pill } = v.pill;
      s.verify = { key, pill: { ...pill, warning: final || pill.warning } };
    },
    /* "Still checking": the look the other way was refused (aviationstack's ~11 s spacing),
     * so verify this stop once more after the server's delay, by itself. Only while the
     * editor is open and the flight is the one that was checked; its answer is final (the
     * server never asks again on a recheck), so this can't loop. */
    _rechecks: [],  // { id, stop }: at most one per stop
    scheduleRecheck(s, key, seconds) {
      this.cancelRechecks(s);
      const id = setTimeout(() => {
        this._rechecks = this._rechecks.filter((x) => x.id !== id);
        const i = this.draft.stops.indexOf(s);
        if (!this.editorOpen || i < 0 || this.flightKey(i) !== key) return;
        return this.verifyStop(i, true);
      }, seconds * 1000);
      this._rechecks.push({ id, stop: s });
    },
    /* Every pending re-check, or only `stop`'s. */
    cancelRechecks(stop = null) {
      this._rechecks = this._rechecks.filter((x) => {
        if (stop && x.stop !== stop) return true;
        clearTimeout(x.id);
        return false;
      });
    },

    /* Override hours replace the rate-card minimum when set — even downward. */
    billedHours(r) {
      const override = Number(r.hours) || 0;
      return override > 0 ? override : (Number(r.minHours) || 0);
    },
    minApplied(r) { return (Number(r.hours) || 0) <= 0 && (Number(r.minHours) || 0) > 0; },
    noMinimum(r) { return (Number(r.hours) || 0) <= 0 && (Number(r.minHours) || 0) <= 0; },
    /* These mirror `Reservation.subtotal/discount/discounted_base/discounted_rate/
     * overtime_amount/gratuity/extras_total/line_total` in apps/reservations/models.py,
     * which is the source of truth. They drive the editor's live Subtotal and Line total —
     * if they drift from the Python, the agent is quoted one number and the customer is
     * charged another. Change both or neither. */
    cents(n) { return Math.round((Number(n) || 0) * 100) / 100; },
    /* Rate × hours to the cent exactly as Python's `quantize` does it: half to even, on
     * integer cents × hundredths of an hour, so float error can never flip the cent.
     * Quarter hours make half-cent products common ($92.50 × 0.25 = $23.125 → $23.12). */
    atRate(rate, hours) {
      const units = Math.round((Number(rate) || 0) * 100) * Math.round((Number(hours) || 0) * 100);
      const whole = Math.floor(units / 100);
      const rest = units - whole * 100;
      return (rest > 50 || (rest === 50 && whole % 2 === 1) ? whole + 1 : whole) / 100;
    },
    /* Travel and garage time (APC-142): charged at the rate, never billed hours. Each part
     * is cent-rounded and the subtotal is their sum, as in Python. */
    positioningHours(r) { return (Number(r.travelHours) || 0) + (Number(r.garageHours) || 0); },
    resServiceAmount(r) { return this.atRate(r.rate, this.billedHours(r)); },
    resTravel(r) { return this.atRate(r.rate, r.travelHours); },
    resGarage(r) { return this.atRate(r.rate, r.garageHours); },
    resSubtotal(r) { return this.cents(this.resServiceAmount(r) + this.resTravel(r) + this.resGarage(r)); },
    resDiscount(r) {
      const flat = Number(r.discountFlat) || 0;               // flat wins over percent
      if (flat > 0) return flat;
      return this.cents(this.resSubtotal(r) * (Number(r.discountPct) || 0) / 100);
    },
    /* Floored at 0 — a discount over the base must never make the total negative. */
    resDiscountedBase(r) { return this.cents(Math.max(this.resSubtotal(r) - this.resDiscount(r), 0)); },
    /* The hourly rate the customer actually pays, rounded to the cent BEFORE it is
     * multiplied — Python quantizes `discounted_rate` first, so 1100/6 × 2 is 366.66. */
    /* Only the service share of the base counts: travel + garage never raise the overtime rate. */
    resDiscountedRate(r) {
      const billed = this.billedHours(r), subtotal = this.resSubtotal(r);
      if (billed <= 0 || subtotal <= 0) return 0;
      return this.cents(this.resDiscountedBase(r) * this.resServiceAmount(r) / subtotal / billed);
    },
    resOvertime(r) { return this.cents((Number(r.overtimeHours) || 0) * this.resDiscountedRate(r)); },
    /* Two cent-rounded parts, like Python: the base's share plus the overtime's share. */
    resGratuity(r) {
      const flat = Number(r.gratuityFlat) || 0;
      if (flat > 0) return flat;
      const pct = (Number(r.gratuityPct) || 0) / 100;
      return this.cents(this.resDiscountedBase(r) * pct) + this.cents(this.resOvertime(r) * pct);
    },
    resExtras(r) {
      return (r.extras || []).reduce((sum, x) => {
        const amount = Number(x.amount) || 0;
        return sum + (x.kind === "credit" ? -amount : amount);
      }, 0);
    },
    /* One greeter's price, cent-rounded like `Greeter.total`: fixed is the amount, hourly is
     * rate × hours. A greeter is a flat line on the trip: no gratuity, no discount. */
    greeterTotal(g) { return greeterTotalOf(g); },
    resGreeters(r) {
      return (r.greeters || []).reduce((sum, g) => sum + this.greeterTotal(g), 0);
    },
    resTotal(r) {
      return Math.max(this.resDiscountedBase(r) + this.resOvertime(r) + this.resGratuity(r) + this.resExtras(r) + this.resGreeters(r), 0);
    },
    /* "+ Cleaning fee" pre-fills the fee of the vehicle type on the trip (APC-95); no
     * vehicle, or one with no fee, starts the line at 0. A preset carries its fixed name;
     * "+ Custom" starts blank, focused, for the agent to name. */
    addExtra(kind) {
      const v = this.vehicles.find((x) => String(x.id) === String(this.draft.vehicle));
      const amount = kind === "cleaning" && v ? Number(v.cleaningFee) || 0 : 0;
      const label = kind === "other" ? "" : this.extraLabels[kind] || "";
      this.draft.extras.push({ kind, label, amount });
      if (kind === "other" && this.$nextTick) {
        this.$nextTick(() => {
          const boxes = this.$root && this.$root.querySelectorAll("[data-extra-label]");
          if (boxes && boxes.length) boxes[boxes.length - 1].focus();
        });
      }
    },
    removeExtra(i) { this.draft.extras.splice(i, 1); },
    greeterUid: 0,
    addGreeter() {
      this.draft.greeters.push({
        uid: ++this.greeterUid,
        pricing: "fixed", amount: 0, rate: 0, hours: 0,
        firstName: "", lastName: "", email: "", mobile: "", notes: "",
        vendor: "", vendorName: "", payAmount: 0, billed: false, payLocked: false,
      });
      if (this.$nextTick) {
        this.$nextTick(() => {
          const boxes = this.$root && this.$root.querySelectorAll("[data-greeter-amount]");
          if (boxes && boxes.length) boxes[boxes.length - 1].focus();
        });
      }
    },
    removeGreeter(i) {
      const g = this.draft.greeters[i];
      const name = [g.firstName, g.lastName].join(" ").trim();
      Alpine.store("modal").confirm({
        title: "Remove this greeter?",
        message: (name ? name + " and " : "The ") + "greeter's charge come off this trip when you save.",
        variant: "danger",
        confirmText: "Remove greeter",
        onConfirm: () => { this.draft.greeters.splice(i, 1); },
      });
    },

    /* --- price from vendor cost (APC-26 step 3) ---------------------------------
     * `costRatioPct` is the vendor's share of the SELL price, not a margin:
     *     price = cost / (ratio / 100)
     * Mirrors Reservation.target_price / solve_rate_from_cost. The preview runs the same
     * dime rounding the solver does, so what the agent reads here is exactly what gets
     * applied — a preview off by a few cents is the kind of thing nobody reports and
     * everybody stops trusting. */
    roundToDime(n) { return Math.ceil((Number(n) || 0) * 10 - 1e-9) / 10; },
    costTarget(r) {
      const cost = Number(r.affiliateCost) || 0;
      const ratio = Number(r.costRatioPct) || 0;
      if (cost <= 0 || ratio <= 0) return 0;
      return cost / (ratio / 100);
    },
    /* The price actually reachable: solve the rate, round it, multiply back. */
    costPreview(r) {
      const target = this.costTarget(r);
      if (target <= 0) return 0;
      if (this.billedHours(r) <= 0) return target;    // shown, but Apply stays disabled
      const hours = this.billedHours(r) + this.positioningHours(r);  // all charged at the rate
      return this.roundToDime(target / hours) * hours;
    },
    /* What this trip pays its vendor, and what we keep — mirrors Reservation.vendor_pay /
     * quoted_profit / quoted_margin_pct. The factor is a share of the SUBTOTAL, so a
     * discount comes out of our side and gratuity pays nobody a share. */
    vendorPay(r) {
      const flat = Number(r.affiliateCost) || 0;
      if (r.vendorPayMode === "flat" && flat > 0) return flat;
      return this.resSubtotal(r) * (Number(r.costRatioPct) || 0) / 100;
    },
    /* The trip's greeters are ours to sell: their price counts and their pay is a cost. */
    resGreeterPay(r) {
      return (r.greeters || []).reduce((sum, g) => sum + (Number(g.payAmount) || 0), 0);
    },
    keepAmount(r) {
      if (this.resDiscountedBase(r) <= 0) return 0;
      return this.resDiscountedBase(r) - this.vendorPay(r) + this.resGreeters(r) - this.resGreeterPay(r);
    },
    keepMarginPct(r) {
      const base = this.resDiscountedBase(r);
      if (base <= 0) return "0";
      return (this.keepAmount(r) / (base + this.resGreeters(r)) * 100).toFixed(1).replace(/\.0$/, "");
    },
    ratioIsCustom(r) { return Number(r.costRatioPct) !== Number(this.defaultCostRatio); },
    resetCostRatio() { this.draft.costRatioPct = this.defaultCostRatio; },
    /* Factor/Flat writes one field and zeroes the other, so the two existing columns
     * carry the mode with no third field on the model — the discount toggle's trick. */
    setVendorPayMode(mode) {
      this.draft.vendorPayMode = mode;
      if (mode !== "flat") this.draft.affiliateCost = 0;
    },
    applyCostPrice() {
      const billed = this.billedHours(this.draft);
      const target = this.costTarget(this.draft);
      if (target <= 0 || billed <= 0) return;
      this.draft.rate = this.roundToDime(target / (billed + this.positioningHours(this.draft)));
    },
    /* The $/% toggle writes one field and zeroes the other, so the two existing columns
     * carry the mode with no third field on the model. */
    setDiscountMode(mode) {
      this.draft.discountMode = mode;
      if (mode === "pct") this.draft.discountFlat = 0;
      else this.draft.discountPct = 0;
    },
    /* A lower quantity than the set opened with deletes real reservations — ones that may
     * already be assigned to an affiliate or synced to LA. Gate it on the shared modal
     * (never window.confirm); everything else saves straight through. */
    saveReservation(close = true) {
      const target = Math.max(1, Math.floor(Number(this.draft.quantity)) || 1);
      const removing = this.groupSizeAtOpen - target;
      if (removing <= 0) return this._save(close);
      Alpine.store("modal").confirm({
        variant: "danger",
        title: "Remove " + removing + (removing === 1 ? " vehicle?" : " vehicles?"),
        message:
          "Saving with a quantity of " + target + " permanently deletes " + removing +
          " trip" + (removing === 1 ? "" : "s") + " from this group and releases any affiliate offer on them. This cannot be undone.",
        confirmText: "Save and remove",
        onConfirm: () => this._save(close),
      });
    },

    /* Save, then either stay on the trip or hand the screen back. */
    async _save(close) {
      const missing = this.missingField(4);
      if (missing) {
        this.showStep(4);
        return this.markMissing(missing);
      }
      if (!(await this.postReservation())) return;
      this.savedSomething = true;
      if (close) return this.closeEditor();
      // Staying put: the set is now whatever size was just saved, so a second save does
      // not offer to remove the vehicles this one already removed.
      this.groupSizeAtOpen = Math.max(1, Math.floor(Number(this.draft.quantity)) || 1);
      Alpine.store("toast").push({ type: "success", title: "Trip saved" });
    },
    postReservation() {
      const d = JSON.parse(JSON.stringify(this.draft));
      d.stops.forEach((s) => {  // client-only
        delete s.verify; delete s.verifying; delete s.pill; delete s.autoName; delete s.visited;
      });
      // A "+ Tolls" row left blank is not an extra; the server refuses a zero amount.
      d.extras = (d.extras || []).filter((x) => Number(x.amount) > 0);
      (d.greeters || []).forEach((g) => { delete g.uid; });  // client-only row key
      d.lead_id = this.draftLeadId ?? this.leadId;
      d.quantity = Math.max(1, Math.floor(Number(this.draft.quantity)) || 1);
      d.applyToGroup = this.groupSizeAtOpen > 1 && this.applyToGroup;
      if (this.draftIsNew) delete d.id;
      return fetch(this.saveUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: JSON.stringify(d),
      }).then((r) => {
        // Never navigate from here — `closeEditor` decides what the screen behind needs,
        // because a reload would close the dispatch drawer this may have opened from.
        if (r.ok || r.redirected) return true;
        // The server says why (a processed trip is locked, a bad flight number…).
        return r.text().then((message) => {
          const owner = r.status === 400 ? this.stepForError(message) : null;
          if (owner) this.showStep(owner);
          // A route error opens the row it is about, cursor in the field to fix.
          const row = owner === 3 ? this.stopForError(message) : -1;
          if (row !== -1) {
            this.typeMenu = null;
            this.openStop = row;
            const flight = /^(flight|tail) number/.test(message);
            this.focusStopField(row, flight ? "data-stop-flight" : "data-stop-input");
          }
          Alpine.store("toast").push({
            type: "danger",
            title: "Could not save reservation",
            message: r.status === 400 && message.length < 300 ? message : "",
          });
          return false;
        });
      }).catch(() => {
        Alpine.store("toast").push({ type: "danger", title: "Network error — could not save" });
        return false;
      });
    },
  };
}
window.reservationEditor = reservationEditor;


/* --------------------------------------------------------- copyDates shell (APC-17)
 * Which trip the "Copy to dates…" modal is open on. This was three members of
 * quoteWorkspace(), which is why only the quote could offer the control; the modal now
 * carries its own scope and a trip line opens it with
 * `$dispatch("copy-dates-open", { id: <pk>, date: "<ISO>" })`, exactly the way the same
 * line opens the trip editor. The calendar inside is copyDatesForm() below.
 */
function copyDates() {
  return {
    isOpen: false,
    forId: null, // the source trip's pk
    // Its pickup date, ISO — "" when unscheduled, which hides the weekly-repeat mode.
    sourceDate: "",

    show(detail = {}) {
      this.forId = detail.id ?? null;
      this.sourceDate = detail.date || "";
      this.isOpen = true;
    },
  };
}
window.copyDates = copyDates;

/* -------------------------------------------------- copy reservation to dates (APC-17)
 * The "Copy to dates…" modal: an inline flatpickr calendar in mode:"multiple", or a
 * "repeat weekly for N weeks" shortcut off the source trip's date. Both resolve to a
 * plain list of ISO dates rendered as hidden `dates` inputs on the form, which posts
 * normally to reservation_copy_dates. */
function copyDatesForm(opts = {}) {
  return {
    mode: "pick",
    source: opts.source || "",           // source trip's pickup date, ISO ("" = unscheduled)
    max: Number(opts.max) || 20,
    picked: [],                          // ISO strings chosen on the calendar
    weeks: 3,
    _fp: null,

    initCal() {
      this.$nextTick(() => {
        const el = this.$refs.cal;
        if (!el || el._flatpickr || typeof window.flatpickr === "undefined") return;
        this._fp = window.flatpickr(el, {
          mode: "multiple", inline: true, dateFormat: "Y-m-d", minDate: "today",
          onChange: (dates) => {
            this.picked = dates.map((d) => this._fp.formatDate(d, "Y-m-d"));
          },
        });
      });
    },

    // source date + 7·k for k = 1..weeks — same weekday as the source trip.
    get weeklyDates() {
      if (!this.source) return [];
      const base = new Date(this.source + "T00:00");
      const n = Math.max(1, Math.min(Math.floor(Number(this.weeks)) || 1, this.max));
      const out = [];
      for (let k = 1; k <= n; k++) {
        const d = new Date(base);
        d.setDate(d.getDate() + 7 * k);
        out.push(localDate(d));
      }
      return out;
    },

    // What will actually be created: deduped, source's own date dropped, capped.
    get resolvedDates() {
      const raw = this.mode === "weekly" ? this.weeklyDates : this.picked;
      return [...new Set(raw)].filter((d) => d && d !== this.source).sort().slice(0, this.max);
    },
    get overCap() {
      const raw = this.mode === "weekly" ? this.weeklyDates : this.picked;
      return [...new Set(raw)].filter((d) => d && d !== this.source).length > this.max;
    },
    pretty(iso) {
      const d = new Date(iso + "T00:00");
      return d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    },
  };
}
window.copyDatesForm = copyDatesForm;

/* -------------------------------------------------- contact profile */
// Same blur/change-autosave + field-diffing pattern as quoteWorkspace's header
// (only changed fields post to contact_update).
function contactProfile(opts = {}) {
  return {
    updateUrl: opts.updateUrl,
    header: opts.header || {},
    // Channel value -> label, for the header subline and the Details row.
    channelLabels: opts.channelLabels || {},
    _saved: null,
    // Seed what's on the page as already saved, so the first autosave posts only what the
    // user changed. Posting every field from a stale tab would silently undo someone
    // else's edit (e.g. a company's affiliate-account flag, APC-92).
    init() {
      this._saved = { ...this.header };
    },

    saveHeader() {
      const changed = {};
      for (const [key, value] of Object.entries(this.header)) {
        if (!this._saved || this._saved[key] !== value) changed[key] = value;
      }
      if (Object.keys(changed).length === 0) return;

      const body = new URLSearchParams(changed);
      fetch(this.updateUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": getCookie("csrftoken"),
        },
        body,
      }).then((r) => {
        if (r.ok) {
          this._saved = { ...this.header };
          Alpine.store("toast").push({ type: "success", title: "Saved" });
          return;
        }
        // Refused: put back what is actually saved, so the box doesn't keep showing a
        // value the server turned down (CON-03).
        for (const key of Object.keys(changed)) {
          if (this._saved && key in this._saved) this.header[key] = this._saved[key];
        }
        r.json()
          .then((d) =>
            Alpine.store("toast").push({
              type: "danger",
              title: "Could not save",
              message: d.error || "",
            }),
          )
          .catch(() =>
            Alpine.store("toast").push({ type: "danger", title: "Could not save" }),
          );
      }).catch(() =>
        Alpine.store("toast").push({ type: "danger", title: "Network error — could not save" }),
      );
    },
  };
}
window.contactProfile = contactProfile;

/* The profile's phone numbers. Every change answers with the whole list, so the server
 * (which keeps Contact.phone mirroring the texting number) stays the source of truth.
 * One add/edit form serves every row, so its label picker is a single Tom Select. */
function contactPhones(opts = {}) {
  return {
    phones: opts.phones || [],
    addUrl: opts.addUrl,
    rowUrl: opts.rowUrl, // ".../phones/0/update/" — the 0 and the action are swapped in
    formOpen: false,
    editingId: null,
    busy: false,
    form: { number: "", label: "mobile", texting: false },

    urlFor(id, action) {
      return this.rowUrl.replace(/\/0\/update\/$/, `/${id}/${action}/`);
    },
    // The number box is a <phone-input> on x-model="form.number": it holds the E.164
    // number, and its flag and formatting follow whatever openForm() puts there.
    phoneEl() { return this.$refs.numberBox.querySelector("phone-input"); },
    setLabel(value) {
      const el = document.getElementById("cp-label");
      if (el && el.tomselect) el.tomselect.setValue(value, true);
      this.form.label = value;
    },
    openForm(values, id) {
      this.form = { texting: false, ...values };
      this.editingId = id;
      this.setLabel(values.label);
      this.formOpen = true;
      this.$nextTick(() => this.phoneEl().input.focus());
    },
    startAdd() { this.openForm({ number: "", label: "mobile" }, null); },
    startEdit(p) { this.openForm({ number: p.number, label: p.label }, p.id); },
    closeForm() { this.formOpen = false; this.editingId = null; },

    post(url, data = {}) {
      this.busy = true;
      return fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": getCookie("csrftoken"),
        },
        body: new URLSearchParams(data),
      })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok) throw new Error(d.error || "Could not save");
          this.phones = d.phones;
          Alpine.store("toast").push({ type: "success", title: "Saved" });
          return true;
        })
        .catch((err) => {
          Alpine.store("toast").push({ type: "danger", title: "Could not save", message: err.message });
          return false;
        })
        .finally(() => { this.busy = false; });
    },
    submit() {
      if (this.busy || !this.form.number.trim()) return;
      if (!this.phoneEl().isValid()) {
        Alpine.store("toast").push({ type: "danger", title: "Invalid phone number",
          message: "Check the number — US numbers are 10 digits." });
        return;
      }
      // E.164 from the widget; the server normalizes it again either way.
      const data = { number: this.form.number, label: this.form.label };
      const url = this.editingId ? this.urlFor(this.editingId, "update") : this.addUrl;
      if (!this.editingId) data.texting = this.form.texting ? "true" : "false";
      this.post(url, data).then((ok) => ok && this.closeForm());
    },
    useForTexting(p) { this.post(this.urlFor(p.id, "texting")); },
    remove() {
      const id = this.editingId;
      Alpine.store("modal").confirm({
        title: "Remove this number?",
        message: `${this.phoneEl().input.value} comes off this contact.`,
        variant: "danger",
        confirmText: "Remove",
        onConfirm: () => this.post(this.urlFor(id, "delete")).then((ok) => ok && this.closeForm()),
      });
    },
  };
}
window.contactPhones = contactPhones;

/* -------------------------------------------------- inbox */
function inbox(opts = {}) {
  return {
    convoId: opts.selectedId || null,
    channel: "sms",
    body: "",
    sending: false,

    send() {
      const text = this.body.trim();
      if (!text || this.sending) return;
      const form = document.getElementById("composer-form");
      const url = form.action;
      this.sending = true;

      // optimistic append
      const thread = document.getElementById("thread-messages");
      let bubble = null;
      if (thread) {
        bubble = document.createElement("div");
        bubble.className = "flex flex-col items-end";
        bubble.innerHTML =
          '<div class="max-w-[78%] rounded-2xl px-3.5 py-2 text-[12.5px] leading-snug bg-charcoal text-slate-100 rounded-br-sm">' +
          escapeHtml(text) + "</div>";
        thread.appendChild(bubble);
        thread.scrollTop = thread.scrollHeight;
      }

      fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: JSON.stringify({ body: text, channel: this.channel }),
      })
        .then(async (r) => {
          const data = await r.json().catch(() => ({}));
          if (!data.ok) {
            if (bubble) bubble.remove();
            Alpine.store("toast").push({
              type: "danger", title: "Couldn't send message",
              message: data.error || "Please try again.",
            });
            return;
          }
          this.body = "";
        })
        .catch(() => {
          if (bubble) bubble.remove();
          Alpine.store("toast").push({ type: "danger", title: "Network error — could not send" });
        })
        .finally(() => { this.sending = false; });
    },
  };
}
window.inbox = inbox;

/* -------------------------------------------------- an order's Messages card
 * Text or email the customer from their order. The answer is the card's rows, redrawn, so
 * the page (and anything being edited on it) stays as it is. */
function orderMessages(url, channel) {
  return {
    channel,
    body: "",
    sending: false,

    async send() {
      const body = this.body.trim();
      if (!body || this.sending) return;
      this.sending = true;
      try {
        const r = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
          body: JSON.stringify({ body, channel: this.channel }),
        });
        const data = await r.json().catch(() => ({}));
        if (!data.ok) throw new Error(data.error || "Please try again.");
        this.$refs.rows.innerHTML = data.html;
        this.body = "";
        Alpine.store("toast").push({ type: "success", title: "Message sent" });
      } catch (e) {
        Alpine.store("toast").push({
          type: "danger", title: "Couldn't send message", message: e.message,
        });
      } finally {
        this.sending = false;
      }
    },
  };
}
window.orderMessages = orderMessages;

/* -------------------------------------------------- order confirmations (APC-26)
 * Confirm captures a real authorization; Cancel releases it. Both are one-way and both
 * touch the customer's money, so each states plainly what is about to happen and what the
 * customer will be told before it runs. */
function orderConfirmations() {
  return {
    busy: false,

    async post(url, data = {}) {
      this.busy = true;
      try {
        await postForm(url, data);
        window.location.reload();
      } catch (e) {
        // Swallowed, like every other modal action here: `$store.modal.accept()` awaits
        // onConfirm and only reaches close() if it settles, so rethrowing would strand the
        // modal open over the toast (and raise an unhandled rejection). The toast is the
        // report; a reload never happened, so nothing is lost by closing.
        this.busy = false;
        Alpine.store("toast").push({ type: "danger", title: "Could not save", message: e.message });
      }
    },

    confirmOrder(url, quoteNo, held) {
      Alpine.store("modal").confirm({
        title: `Confirm ${quoteNo}?`,
        variant: "gold",
        confirmText: "Confirm & capture",
        message:
          `This captures the ${held} deposit being held, books the order, and sends the ` +
          `customer their confirmation. The trip becomes dispatchable.`,
        onConfirm: () => this.post(url),
      });
    },

    cancelOrder(url, quoteNo, onCancel) {
      Alpine.store("modal").show({
        title: `Cancel ${quoteNo}?`,
        variant: "danger",
        html:
          "<p class='text-[13px] text-muted mb-3'>The authorization is released — no money " +
          "is taken, and the customer is told we could not confirm the trip.</p>" +
          "<label class='block text-[12.5px] font-medium text-ink mb-1'>Reason</label>" +
          "<input type='text' id='order-cancel-reason' class='w-full border border-line rounded-lg px-3 py-2 text-[13px] focus:outline-none focus:ring-2 focus:ring-rose-300' placeholder='e.g. No coach available that day'>",
        confirmText: "Release hold",
        showCancel: true,
        cancelText: "Keep it",
        onCancel,
        onConfirm: () => {
          const reason = (document.getElementById("order-cancel-reason")?.value || "").trim();
          if (!reason) {
            Alpine.store("toast").push({ type: "danger", title: "Give a reason." });
            // A rejected promise keeps the modal open with what was typed.
            return Promise.reject(new Error("Give a reason."));
          }
          return this.post(url, { reason });
        },
      });
    },
  };
}
window.orderConfirmations = orderConfirmations;

/* -------------------------------------------------- pipeline (kanban) */
function pipelineBoard() {
  return {
    dragId: null,
    dragFrom: null,
    dragOver: null,

    onDrag(id, from) {
      this.dragId = id;
      this.dragFrom = from;
    },

    onDrop(to) {
      const id = this.dragId;
      const from = this.dragFrom;
      this.dragId = this.dragFrom = null;
      if (!id || from === to || (from === "engaged" && to === "booked")) return;
      if (to === "lost" && (from === "new" || from === "quoted")) return this.markLost(id);
      if (to === "new" && from === "lost") return this.post(`/portal/leads/${id}/reopen/`);
      if (to === "booked" && (from === "quoted" || from === "new")) return this.markBooked(id);
      const why = {
        new: "Leads return to New only by reopening a lost lead.",
        quoted: "Quoted happens when a quote is sent from the workspace.",
        booked: "Booked happens when the deposit is captured or an admin books the lead.",
        lost: "Mark a quote lost from the workspace, or cancel an order awaiting confirmation from Orders.",
      }[to];
      // An order awaiting confirmation (engaged) holds real money: confirming captures it and cancelling releases
      // it, so both are deliberate actions with their own confirmation, never a drag.
      const message =
        from === "booked"
          ? "Booked orders are cancelled from the Orders console."
          : from === "engaged"
            ? "Open the order to confirm or cancel it."
            : why;
      Alpine.store("toast").push({ type: "info", title: "Can't move quote", message });
    },

    markBooked(id) {
      Alpine.store("modal").confirm({
        title: "Book this order without a payment?",
        variant: "gold",
        confirmText: "Book now",
        message:
          "The 50% deposit stays due — the customer can pay through the link any time, or you can take a card from the quote workspace.",
        onConfirm: () => this.post(`/portal/leads/${id}/mark-booked/`),
      });
    },

    // Reuses the same $store.modal reason-prompt flow as the lead-detail "Mark lost" button.
    markLost(id) {
      Alpine.store("modal").show({
        title: "Mark lead as lost",
        variant: "danger",
        html:
          "<label class='block text-[12.5px] font-medium text-ink mb-1'>Reason (optional)</label>" +
          "<input type='text' id='pipeline-lost-reason' class='w-full border border-line rounded-lg px-3 py-2 text-[13px] focus:outline-none focus:ring-2 focus:ring-rose-300' placeholder='e.g. Booked elsewhere'>",
        confirmText: "Mark lost",
        showCancel: true,
        cancelText: "Cancel",
        onConfirm: () => {
          const el = document.getElementById("pipeline-lost-reason");
          return this.post(`/portal/leads/${id}/mark-lost/`, { reason: el ? el.value : "" });
        },
      });
    },

    async post(url, data = {}) {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRFToken": getCookie("csrftoken"),
          Accept: "application/json",
        },
        body: new URLSearchParams(data),
      });
      const json = await resp.json().catch(() => ({}));
      if (resp.ok && json.ok) {
        window.location.reload();
        return;
      }
      Alpine.store("toast").push({
        type: "danger", title: "Could not update", message: json.error || "Please try again.",
      });
    },
  };
}
window.pipelineBoard = pipelineBoard;

/* -------------------------------------------------- dispatchGrid (APC-24 grid)
   Client-side sort / exceptions-first / density + row selection for the dispatch
   board. Every row is already server-rendered inside a bounded date window, so
   reordering the DOM beats a round-trip. Sort / exceptions-first only run in the
   flat (single-day) view — `sortable` is false when the board is grouped by day.

   Interaction: single click selects (highlights) a row; double-click or Enter on
   the selected row opens the assign drawer; ArrowUp/Down move the selection. */
function dispatchGrid(opts = {}) {
  return {
    sortable: opts.sortable !== false,
    sort: { col: "pu", dir: "asc" },
    exceptionsFirst: false,
    density: "compact",
    /* How this board is currently filtered, and what to fill a remembered range with.
     * The dates are handed over rather than worked out here: the window selects
     * trip-local pickup dates in COMPANY time, which the server already resolves for the
     * view's own default. Deriving a second "today" in the browser is how the two drift. */
    boardState: opts.boardState || {},
    defaultRange: opts.defaultRange || {},
    // Deliberately not remembered — a stored query brings the board back half empty.
    q: "",
    shown: 0,
    total: 0,
    noMatches: false,

    init() {
      this.total = this.shown = this.rows().length;
      this.restorePrefs();
      this.rememberOrRestoreWindow();
      this.openLinkedTrip();
    },

    /* `?trip=<pk>` (the task queue's trip links) opens that trip's drawer on arrival. */
    openLinkedTrip() {
      const id = new URLSearchParams(window.location.search).get("trip");
      if (!id || !/^\d+$/.test(id)) return;
      const tr = this.$root.querySelector(`tr[data-trip="${id}"]`);
      if (tr) this.$nextTick(() => this.open(tr));
    },

    /* ---- what costs nothing: sort, exceptions-first, density ------------------ */

    _read(key) {
      try {
        return JSON.parse(localStorage.getItem(key) || "null");
      } catch (e) {
        return null;  // private mode / blocked storage — the board still has to come up
      }
    },
    _write(key, value) {
      try {
        localStorage.setItem(key, JSON.stringify(value));
      } catch (e) {
        /* nothing to do — the board works, it just won't remember */
      }
    },

    restorePrefs() {
      const p = this._read("dispatch.prefs");
      if (!p) return;
      if (p.density === "comfortable" || p.density === "compact") this.density = p.density;
      this.exceptionsFirst = !!p.exceptionsFirst;
      if (p.sort && p.sort.col) this.sort = { col: p.sort.col, dir: p.sort.dir === "desc" ? "desc" : "asc" };
      // Re-sort now: restoring the column without re-applying it would show the arrow on
      // one header and leave the rows in the server's order underneath it.
      if (this.sortable) this.apply();
    },
    savePrefs() {
      this._write("dispatch.prefs", {
        density: this.density,
        exceptionsFirst: this.exceptionsFirst,
        sort: this.sort,
      });
    },

    /* ---- what costs a fetch: the date window and the filters ------------------ */

    /* A default board is not worth a second request, so only a state a dispatcher
     * actually chose is restored — and only when they arrived with a bare URL, since a
     * querystring means they asked for that window on purpose. */
    isDefault(state) {
      return (state.view || "day") === "day" && !state.vehicle && !state.customer && !state.f;
    },
    rememberOrRestoreWindow() {
      // A deep link to one trip is a visit, not a choice of window — don't remember it.
      if (new URLSearchParams(window.location.search).has("trip")) return;
      if (window.location.search) {
        if (!this.isDefault(this.boardState)) this._write("dispatch.window", this.boardState);
        else this._write("dispatch.window", null);
        return;
      }
      const saved = this._read("dispatch.window");
      if (!saved || this.isDefault(saved)) return;
      const params = new URLSearchParams();
      params.set("view", saved.view || "day");
      // The shape is remembered, the dates are not: a week-old window is a stale board.
      if (saved.view === "range" && this.defaultRange.start) {
        params.set("start", this.defaultRange.start);
        params.set("end", this.defaultRange.end);
      }
      for (const key of ["vehicle", "customer", "f"]) {
        if (saved[key]) params.set(key, saved[key]);
      }
      window.location.replace(`${window.location.pathname}?${params}`);
    },

    /* ---- the keyboard, since a dispatcher lives on it ------------------------- */

    focusSearch(event) {
      if (this._busy()) return;
      if (event) event.preventDefault();
      const box = this.$refs.search;
      if (box) {
        box.focus();
        box.select();
      }
    },

    rows() {
      return Array.from(this.$refs.body.querySelectorAll("tr[data-trip]"));
    },

    visibleRows() {
      return this.rows().filter((r) => !r.hidden);
    },

    // Search: every query word must prefix-match some token on the row (tokens are
    // word-split values from every column — name, ref, route, vehicle, driver, …).
    filter() {
      const terms = this.q
        .trim()
        .toLowerCase()
        .split(/\s+/)
        .filter(Boolean)
        // let a trip id be typed bare: "apc-600142", "600142", "#142" all work
        .map((t) => t.replace(/^(?:#|apc[-\s]?)(?=\d)/, ""));
      let shown = 0;
      this.rows().forEach((tr) => {
        const tokens = (tr.dataset.tokens || "").split(/\s+/);
        const hit = terms.every((t) => tokens.some((tok) => tok.startsWith(t)));
        tr.hidden = !hit;
        if (hit) shown++;
      });
      // collapse day sub-headers that now have no visible rows under them
      this.$refs.body.querySelectorAll("tr[data-group-header]").forEach((h) => {
        let n = h.nextElementSibling;
        let any = false;
        while (n && !n.hasAttribute("data-group-header")) {
          if (n.hasAttribute("data-trip") && !n.hidden) {
            any = true;
            break;
          }
          n = n.nextElementSibling;
        }
        h.hidden = !any;
      });
      const sel = this.selectedRow();
      if (sel && sel.hidden) sel.classList.remove("is-selected");
      this.shown = shown;
      this.noMatches = terms.length > 0 && shown === 0;
    },

    selectedRow() {
      return this.$refs.body.querySelector("tr[data-trip].is-selected");
    },

    // Single click: highlight this row. `.is-selected` drives the CSS.
    select(tr) {
      if (!tr) return;
      const prev = this.selectedRow();
      if (prev && prev !== tr) prev.classList.remove("is-selected");
      tr.classList.add("is-selected");
      tr.scrollIntoView({ block: "nearest" });
    },

    // Double click / Enter: open the drawer for `tr` (and select it).
    open(tr) {
      if (!tr || !tr.dataset.url) return;
      this.select(tr);
      this.$dispatch("drawer-open", { url: tr.dataset.url });
    },

    // True when the grid must not act on the arrow keys / Enter: the user is
    // typing in a filter / date picker / dropdown, or the assign drawer is open.
    _busy() {
      const drawer = document.querySelector("[data-drawer]");
      if (drawer && getComputedStyle(drawer).display !== "none") return true;
      const a = document.activeElement;
      if (!a || a === document.body) return false;
      if (["INPUT", "TEXTAREA", "SELECT"].includes(a.tagName) || a.isContentEditable) return true;
      return !!a.closest(".ts-wrapper, .ts-dropdown, .flatpickr-calendar");
    },

    move(step, event) {
      if (this._busy()) return;
      const rows = this.visibleRows();
      if (!rows.length) return;
      if (event) event.preventDefault();
      const cur = rows.indexOf(this.selectedRow());
      let next = cur === -1 ? (step > 0 ? 0 : rows.length - 1) : cur + step;
      next = Math.max(0, Math.min(rows.length - 1, next));
      this.select(rows[next]);
    },

    enterSelected(event) {
      if (this._busy()) return;
      const tr = this.selectedRow();
      if (!tr) return;
      if (event) event.preventDefault();
      this.open(tr);
    },

    setDensity(value) {
      this.density = value;
      this.savePrefs();
    },

    sortBy(col) {
      if (!this.sortable) return;
      if (this.sort.col === col) this.sort.dir = this.sort.dir === "asc" ? "desc" : "asc";
      else this.sort = { col, dir: "asc" };
      this.savePrefs();
      this.apply();
    },

    // A cell value is compared numerically when both sides parse as finite numbers
    // (pax, total, conf#, PU — the pickup instant in epoch seconds, so trips in different
    // zones sort by when they actually run), lexically otherwise (names, "airport").
    _cmp(a, b, col) {
      const x = a.dataset[col] ?? "";
      const y = b.dataset[col] ?? "";
      const nx = Number(x);
      const ny = Number(y);
      if (x !== "" && y !== "" && Number.isFinite(nx) && Number.isFinite(ny)) return nx - ny;
      return x.localeCompare(y);
    },

    apply() {
      if (!this.sortable) return;
      const body = this.$refs.body;
      const dir = this.sort.dir === "asc" ? 1 : -1;
      let ordered = this.rows()
        .map((row, i) => ({ row, i }))
        .sort((p, q) => this._cmp(p.row, q.row, this.sort.col) * dir || p.i - q.i)
        .map(({ row }) => row);
      if (this.exceptionsFirst) {
        const bad = ordered.filter((r) => r.dataset.exception === "1");
        const rest = ordered.filter((r) => r.dataset.exception !== "1");
        ordered = bad.concat(rest);
      }
      ordered.forEach((row) => body.appendChild(row)); // moves nodes; .is-selected survives
    },
  };
}
window.dispatchGrid = dispatchGrid;

/* -------------------------------------------------- Tom Select auto-init */
/* Tom Select puts a list opened on <body> under its control, always: in the trip editor's
   bottom sheet on a phone that ran the Service list off the bottom of the screen. This
   runs after its own placement (open, window scroll): when the list doesn't fit below and
   there is more room above, it opens above instead, and when it fits neither it is cut to
   the room there is (it scrolls inside). In page coordinates, as Tom Select's are. */
function placeBodyDropdown(ts) {
  const dd = ts.dropdown;
  const content = dd.querySelector(".ts-dropdown-content");
  if (content) content.style.maxHeight = "";
  const rect = ts.control.getBoundingClientRect();
  const gap = 6;  // .ts-dropdown's margin-top in app.css
  const below = window.innerHeight - rect.bottom - gap;
  const above = rect.top - gap;
  const up = dd.offsetHeight > below && above > below;
  dd.classList.toggle("ts-dropdown-up", up);
  const room = up ? above : below;
  if (content && dd.offsetHeight > room) content.style.maxHeight = `${Math.max(96, room - 12)}px`;
  if (up) dd.style.top = `${rect.top + window.scrollY - dd.offsetHeight - gap}px`;
}

function initTomSelects(root = document) {
  if (typeof TomSelect === "undefined") return;
  root.querySelectorAll("select[data-tom]").forEach((el) => {
    if (el.tomselect) return; // already enhanced
    const options = {
      allowEmptyOption: true,
      create: el.dataset.create !== undefined,
      placeholder: el.dataset.placeholder || "Select…",
      maxOptions: 1000,
      // hidePlaceholder is deliberately absent: Tom Select's own default resolves it to
      // `mode !== "multi"`, which is what we want. Hard-coding false left the "Select…"
      // prompt sitting beside the chosen item on every *searchable* single select (the
      // search:"off" ones have no control input, so they never showed it).
      onChange() {
        if (el.dataset.autosubmit !== undefined && el.form) el.form.submit();
      },
    };
    // Only SET controlInput when search is off. Tom Select tests this setting for
    // truthiness, so passing `undefined` to mean "use the default" disables the typing
    // input exactly as `null` does — which silently made every "searchable" select in
    // the app unsearchable. The key must be absent, not undefined.
    if (el.dataset.search === "off") options.controlInput = null;
    // Inside a scrolling panel (the trip editor's step body) the list would be clipped by
    // the panel's overflow: open it on <body> instead (app.css: `body > .ts-dropdown`).
    if (el.dataset.dropdownBody !== undefined) options.dropdownParent = "body";

    /* A row that is more than a label (data-rich). Picking an affiliate means weighing
       their insurance standing and whether they are on GNet, so a dropdown that showed
       the name alone would make the picker prettier and the decision worse. The detail
       rides in `data-data`, which Tom Select parses into the option's own data. */
    if (el.dataset.rich !== undefined) {
      // Tom Select only parses the option JSON when told where it is, and it looks the
      // name up in the option's `dataset`: "data" is `data-data`. Its default is null, and
      // "data-data" would match nothing, so either way the rows drew the label alone.
      options.dataAttr = "data";
      const row = (data, escape, compact) => {
        const alert = data.alert ? ` <span class="ts-badge ts-badge-danger">${escape(data.alert)}</span>` : "";
        const badge = data.badge
          ? ` <span class="ts-badge">${escape(data.badge)}</span>`
          : "";
        const sub =
          data.sub && !compact
            ? `<span class="ts-sub${data.warn ? " ts-sub-warn" : ""}">${escape(data.sub)}</span>`
            : "";
        return `<div><span class="ts-name">${escape(data.text || data.label || "")}</span>${badge}${alert}${sub}</div>`;
      };
      options.render = {
        option: (data, escape) => row(data, escape, false),
        item: (data, escape) => row(data, escape, true),
      };
    }

    /* Create-on-type that reaches the server (data-create-url). Tom Select's own `create`
       invents a client-side option whose value is the typed text; when the thing being
       typed has to become a real row — an affiliate's driver, say — it has to post first
       so the option carries a real id. A failure calls back empty, which leaves the text
       in the box rather than inventing an option that does not exist. */
    if (el.dataset.createUrl) {
      options.create = (input, callback) => {
        fetch(el.dataset.createUrl, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body: new URLSearchParams({ name: input }),
        })
          .then((r) => r.json())
          .then((data) => {
            if (!data.ok) throw new Error(data.error || "Could not add that");
            callback({ value: String(data.id), text: data.name });
          })
          .catch((e) => {
            Alpine.store("toast").push({ type: "danger", title: e.message || "Could not add that" });
            callback();
          });
      };
    }
    new TomSelect(el, options);
    const ts = el.tomselect;
    if (options.dropdownParent === "body" && ts?.positionDropdown) {
      const stock = ts.positionDropdown.bind(ts);
      ts.positionDropdown = () => {
        stock();
        placeBodyDropdown(ts);
      };
    }
    /* Enter in the search box picks or closes; it never submits the form around it. Tom
       Select handles Enter itself when an option is highlighted (this listener runs after
       its own); with nothing highlighted the keydown reached the browser's implicit
       submission and posted the whole form (SET-19, the New vendor Vehicle types). */
    ts?.control_input?.addEventListener?.("keydown", (e) => {
      if (e.key !== "Enter") return;
      e.preventDefault();
      if (ts.isOpen && !ts.activeOption) ts.close();
    });
    for (const target of [ts?.control, ts?.control_input]) {
      if (!target) continue;
      for (const attr of ["aria-label", "aria-labelledby"]) {
        if (el.hasAttribute(attr)) target.setAttribute(attr, el.getAttribute(attr));
      }
    }
  });
}
document.addEventListener("DOMContentLoaded", () => { initTomSelects(); initAutogrow(); });

/* Textareas that grow with their content, capped so a long note can't push the
   rest of the form off screen. Opens at its `rows` height. */
function initAutogrow(root = document) {
  root.querySelectorAll("textarea[data-autogrow]").forEach((el) => {
    if (el._autogrow) return;
    el._autogrow = true;
    const line = parseFloat(getComputedStyle(el).lineHeight) || 20;
    const max = line * 8;
    const grow = () => {
      // A field with no layout (the hero hides step 2 behind x-show, and deferred
      // Alpine applies that before this runs) reports scrollHeight 0, so sizing it
      // pins the textarea to its padding and it never recovers.
      if (!el.offsetParent && !el.offsetHeight) return;
      el.style.height = "auto";
      el.style.height = Math.min(el.scrollHeight, max) + "px";
      el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
    };
    el.addEventListener("input", grow);
    // Measure once the field is actually rendered — revealing a step resizes it from
    // zero, which is the only moment the deferred first measurement can happen.
    if (typeof ResizeObserver === "function") {
      const ro = new ResizeObserver(() => {
        if (!el.offsetParent && !el.offsetHeight) return;
        ro.disconnect();
        grow();
      });
      ro.observe(el);
    }
    grow();
  });
}
window.initAutogrow = initAutogrow;
window.initTomSelects = initTomSelects;

/* -------------------------------------------- <phone-input> (feedback wave D, 2026-12-04)
 * Every phone field in the app: `<phone-input name="phone" value="…">` in a plain form,
 * `<phone-input x-model="p.mobile">` in an Alpine component, the same widget either way.
 * Light DOM, so the `.iti` theme in app.css and Tailwind apply as usual. Inside it renders:
 *   - the `<input type="tel">` intl-tel-input enhances. `field-id` becomes its id (a
 *     `<label for>` keeps working), `input-class` its classes (default `field w-full`);
 *     placeholder, required, disabled, aria-label / -invalid / -describedby and the public
 *     forms' `data-fv` / `data-pristine-*` rules are copied onto it;
 *   - with a `name`, a hidden input holding what posts: the E.164 number, or the text as
 *     typed when it cannot be read, so the server's own check still sees it.
 * `value` reads that same E.164-or-text; set, it loads a number through setNumber() so the
 * flag and formatting follow, and like a native input a program setting it fires nothing.
 * The user changing the number or the country fires ONE bubbling `input` from the element;
 * focus leaving the field (its flag and country list included) with a new number fires one
 * `change`. Both are CustomEvents whose `detail` is the value, which is what Alpine 3.14's
 * x-model reads (it writes back through `value`). The inner input's own input/change carry
 * the formatted national text, so they are stopped here.
 *
 * intl-tel-input 29 renamed `fixDropdownWidth` to `matchDropdownWidth` and
 * `autoPlaceholder: "polite"` to `placeholderNumberPolicy: "POLITE"`; the old names were
 * dropped with an "Unknown option" warning. The country list opens on <body>
 * (`dropdownParent`), out of reach of a modal's scroll container, at z-65 (app.css); while
 * it is open it is the top Escape layer (markEscapeLayer, above), so Escape shuts only it.
 * The WithUtils bundle carries libphonenumber, so getNumber()/isValidNumber() are
 * synchronous. Without the library (CDN down) the box is a plain tel input that still
 * mirrors its text into the hidden field and the events.
 */
const PHONE_ITI_OPTIONS = {
  initialCountry: "us", // always US: no initialCountryLookup, never geo-locate
  strictMode: true,
  matchDropdownWidth: false, // size the country list to its content, not the narrow input
  // A real, country-appropriate example number as the placeholder when the field has none.
  placeholderNumberPolicy: "POLITE",
};
const PHONE_FORWARDED = ["placeholder", "required", "disabled", "aria-label", "aria-invalid", "aria-describedby"];
const PHONE_LIST_LAYER = 65; // the body-parented Tom Select dropdown and address list's z

class PhoneInput extends HTMLElement {
  static get observedAttributes() { return ["disabled"]; }

  connectedCallback() {
    // A `value` set before this class was defined is an own property hiding the accessor.
    if (Object.prototype.hasOwnProperty.call(this, "value")) {
      const early = this.value;
      delete this.value;
      this._pending = early == null ? "" : String(early);
    }
    if (!this._input) this._render();
    if (!this._live) this._enhance();
  }

  // Moving the element is a disconnect then a connect in one task: only a removal tears down.
  disconnectedCallback() {
    queueMicrotask(() => { if (!this.isConnected) this._teardown(); });
  }

  attributeChangedCallback(name, _old, value) {
    if (name !== "disabled" || !this._input) return;
    this._input.toggleAttribute("disabled", value !== null);
    if (this._iti) this._iti.setDisabled(value !== null);
  }

  /** The box the user types in, for a caller marking it (`field-error`) or focusing it. */
  get input() { return this._input || null; }

  get value() {
    if (!this._live) return this._pending ?? (this._input ? this._read() : this.getAttribute("value") || "");
    return this._read();
  }

  set value(v) {
    const next = v == null ? "" : String(v);
    if (!this._live) { this._pending = next; return; }
    if (next === this._read()) return;
    this._load(next);
  }

  /** True when empty, or when libphonenumber reads a valid number (or isn't there to ask). */
  isValid() {
    if (!this._input || !this._input.value.trim() || !this._iti) return true;
    return this._iti.isValidNumber() !== false;
  }

  /** The E.164 number when it is a valid one, else "". */
  e164() {
    return this._iti && this._input.value.trim() && this.isValid() ? this._iti.getNumber() : "";
  }

  /** Has the user changed the number since it was drawn, or last set by a program? */
  get edited() { return !!this._live && this._read() !== this._drawn; }

  /* E.164 when libphonenumber reads a valid number. Otherwise the text itself: getNumber()
     still answers for a number it can't read ("555-0100 ext 4" → "+15550100"), and posting
     that guess would change a stored number nobody touched. Until the user edits the box,
     that text is the value as it was given, not the library's reformatting of it. */
  _read() {
    const raw = this._input.value.trim();
    if (!raw) return "";
    if (!this._iti) return raw;
    const valid = this._iti.isValidNumber();
    if (valid === null) return this._iti.getNumber() || raw;
    if (valid) return this._iti.getNumber();
    return raw === this._drawnText && this._given ? this._given : raw;
  }

  _render() {
    const input = document.createElement("input");
    input.setAttribute("type", "tel");
    input.setAttribute("autocomplete", "tel");
    input.setAttribute("class", this.getAttribute("input-class") || "field w-full");
    if (this.hasAttribute("field-id")) input.setAttribute("id", this.getAttribute("field-id"));
    for (const { name, value } of Array.from(this.attributes)) {
      if (PHONE_FORWARDED.includes(name) || name === "data-fv" || name.startsWith("data-pristine-")) {
        input.setAttribute(name, value);
      }
    }
    input.value = this.getAttribute("value") || "";
    this._given = input.value.trim();
    this.appendChild(input);
    this._input = input;
    if (this.hasAttribute("name")) {
      this._hidden = document.createElement("input");
      this._hidden.setAttribute("type", "hidden");
      this._hidden.setAttribute("name", this.getAttribute("name"));
      this.appendChild(this._hidden);
    }
  }

  _enhance() {
    const input = this._input;
    this._live = new AbortController();
    const signal = this._live.signal;
    if (typeof window.intlTelInput === "function") {
      this._iti = window.intlTelInput(input, { ...PHONE_ITI_OPTIONS, dropdownParent: document.body });
    }
    // Bound after the library's own listeners, so its formatting and country switch have run.
    input.addEventListener("input", (e) => {
      e.stopPropagation();
      if (!this._quiet) this._changed();
    }, { signal });
    input.addEventListener("change", (e) => e.stopPropagation(), { signal });
    this.addEventListener("focusout", (e) => this._leave(e), { signal });
    input.addEventListener("open:countryselector", () => this._listOpen(true), { signal });
    input.addEventListener("close:countryselector", () => this._listClosed(), { signal });
    const pending = this._pending;
    this._pending = undefined;
    if (pending !== undefined && pending !== this._read()) this._load(pending);
    else this._settle();
  }

  _teardown() {
    this._listOpen(false);
    if (this._live) this._live.abort();
    if (this._iti) this._iti.destroy();
    this._iti = null;
    this._live = null;
  }

  _load(value) {
    this._given = value.trim();
    this._quiet = true;
    try {
      if (this._iti) this._iti.setNumber(value);
      else this._input.value = value;
    } finally {
      this._quiet = false;
    }
    this._settle();
  }

  /* A number now on the box that the user did not type: nothing to report or commit. */
  _settle() {
    this._drawnText = this._input.value.trim();
    this._mirror();
    this._drawn = this._committed = this._read();
  }

  _mirror() {
    if (this._hidden) this._hidden.value = this._read();
    this._last = this._state();
  }

  _state() {
    const country = this._iti && this._iti.getSelectedCountry();
    return `${this._read()}|${(country && country.iso2) || ""}`;
  }

  _changed() {
    if (this._state() === this._last) return;
    this._mirror();
    this._emit("input");
  }

  /** For a host whose save behind `change` failed: the next leave reports the value again. */
  uncommit() { this._committed = null; }

  _leave(e) {
    const to = e.relatedTarget;
    if (to && (this.contains(to) || (to.closest && to.closest(".iti--detached-country-selector")))) return;
    this._commit();
  }

  _commit() {
    const value = this._read();
    if (value === this._committed) return;
    this._committed = value;
    this._emit("change");
  }

  /* The list sits on <body>, so focus leaving from its search box never reaches _leave.
     After a pick the library focuses the box again (29.1.2 #selectListItem), and leaving
     that commits as usual; when the list shut with focus somewhere else (a click outside),
     the field has been left now. Checked a tick later, once focus has landed. */
  _listClosed() {
    this._listOpen(false);
    setTimeout(() => {
      if (this._live && !this.contains(document.activeElement)) this._commit();
    }, 0);
  }

  _emit(type) {
    this.dispatchEvent(new CustomEvent(type, { bubbles: true, detail: this._read() }));
  }

  _listOpen(open) {
    if (open && !this._onEscape) {
      this._onEscape = (e) => {
        if (e.key !== "Escape") return;
        markEscapeLayer(e, PHONE_LIST_LAYER);
        // In the list or on the flag the library shuts it and stops the key itself.
        const own = e.target && e.target.closest && e.target.closest(".iti__country-selector, .iti__selected-country");
        if (own) return;
        e.stopPropagation();
        if (this._iti) this._iti.closeCountrySelector();
      };
      window.addEventListener("keydown", this._onEscape, true);
    } else if (!open && this._onEscape) {
      window.removeEventListener("keydown", this._onEscape, true);
      this._onEscape = null;
    }
  }
}
customElements.define("phone-input", PhoneInput);

// Plain (non-Alpine) forms, e.g. the New-lead modal, post normally. The hidden field
// already holds the E.164 number; what is left is blocking one that cannot be dialled.
// Only one the user edited: a number drawn from the server and left alone is the server's
// call (the Account page must still save a name with an old, undialable number on file).
document.addEventListener("submit", (e) => {
  const form = e.target;
  if (!form.querySelectorAll) return;
  // The public forms show a bad number inline (publicForm, below) and have already
  // stopped the post. Without Pristine (CDN down) nothing checked it, so they fall back
  // to the toast.
  if (form.hasAttribute("data-fv-form") && window.Pristine) return;
  form.querySelectorAll("phone-input").forEach((el) => {
    // Customer-facing forms post and show the server's error inline under the field.
    if (el.hasAttribute("server-validates")) return;
    const bad = el.edited && !el.isValid();
    if (el.input) el.input.classList.toggle("field-error", bad);
    if (!bad) return;
    e.preventDefault();
    Alpine.store("toast").push({
      type: "danger",
      title: "Invalid phone number",
      message: "Check the number for the country you selected.",
    });
  });
});

/* ---------------------------------------------- public form validation (2026-11-22)
 * The three public lead forms (booking request, schedule a call, wedding planner) share
 * one behaviour over Pristine — docs/superpowers/specs/2026-11-22-public-form-validation-design.md:
 *   - an error appears only when the visitor leaves a field they have typed in, or
 *     presses Next / Submit. Typing never adds one;
 *   - it clears the moment the field is valid again, while they are still typing.
 * Pristine's own live mode re-validates on every keystroke, so it runs with live OFF and
 * the timing above is ours, delegated from the form root. A field opts in with `data-fv`
 * and carries its rules and copy as attributes (required, type="email", min, max,
 * data-pristine-*-message). Errors land in `.fv-msg` inside the field's `.fv` wrapper —
 * the same element the server renders through components/field_error.html.
 */
const FV_CONFIG = {
  classTo: "fv",
  errorClass: "fv-invalid",
  successClass: "fv-valid",
  // Must equal classTo: Pristine 1.1.0 dereferences a missing wrapper otherwise.
  errorTextParent: "fv",
  errorTextTag: "p",
  errorTextClass: "fv-msg",
};

if (window.Pristine) {
  // `data-pristine-phone`: the <phone-input> check every phone field uses. `this` is the
  // box inside the element, where the rule was copied.
  window.Pristine.addValidator(
    "phone",
    function () {
      const el = this.closest("phone-input");
      return !el || el.isValid();
    },
    "That number doesn't look right.",
    2,
    false,
  );
}

/** flatpickr hides the real input and shows a copy; the copy is what the visitor sees.
 *  A <phone-input> is the box inside it, where its rules were copied. */
function fvVisible(el) {
  if (el && el.localName === "phone-input") return el.input || el;
  return (el && el._flatpickr && el._flatpickr.altInput) || el;
}

/**
 * Validation for one public form. `check(fields)` is each form's Next/Submit gate,
 * `serverError(el, message)` shows a message the server sent back as JSON and says
 * whether it could. Without Pristine (CDN down) every check passes, the server still
 * validates, and serverError() returns false so the caller shows the message itself.
 */
function publicForm(root) {
  if (!window.Pristine) return { check: () => true, serverError: () => false, visible: fvVisible };
  let pristine = null;

  // Built on first use rather than in Alpine's init(): Alpine starts before flatpickr and
  // intl-tel-input have run, and Pristine collects its fields once, when constructed.
  function build() {
    if (pristine) return pristine;
    root.querySelectorAll("[data-fv]").forEach((el) => {
      const shown = fvVisible(el);
      if (shown !== el) {
        // flatpickr's real input is type=hidden now, which Pristine skips; the rules
        // move to the copy the visitor actually picks into.
        for (const attr of Array.from(el.attributes)) {
          if (attr.name === "required" || attr.name.startsWith("data-pristine-")) {
            shown.setAttribute(attr.name, attr.value);
          }
        }
      }
      shown.dataset.fvField = "1";
    });
    pristine = new window.Pristine(root, FV_CONFIG, false);
    return pristine;
  }

  function fieldFor(target) {
    const el = fvVisible(target);
    return el && el.dataset && el.dataset.fvField ? el : null;
  }

  // Typing (or picking) never adds an error; it only clears one that is now fixed.
  function onEdit(e) {
    build();
    const field = fieldFor(e.target);
    if (!field) return;
    field.dataset.fvTyped = "1";
    if (field.getAttribute("aria-invalid") === "true" && pristine.validate(field, true)) {
      pristine.validate(field);
    }
  }

  // Leaving a field checks it, once the visitor has typed in it. A phone's flag button
  // sits in its <phone-input> and its country list opens on <body>: moving between them
  // is still the phone field (choosing the country is how a wrong number gets fixed),
  // so it is checked only when focus leaves both.
  function onLeave(e) {
    build();
    const wrap = e.target.closest && e.target.closest("phone-input");
    const field = fieldFor(wrap || e.target);
    if (!field || !field.dataset.fvTyped) return;
    const to = e.relatedTarget;
    if (wrap && to && (wrap.contains(to) || (to.closest && to.closest(".iti--detached-country-selector")))) return;
    pristine.validate(field);
  }

  // A <phone-input> fires its own input when the country changes, too. Its change is it
  // being left, including from its country list on <body>, where no focusout reaches here.
  root.addEventListener("input", onEdit);
  root.addEventListener("change", onEdit);
  root.addEventListener("change", (e) => { if (e.target.localName === "phone-input") onLeave(e); });
  root.addEventListener("focusout", onLeave);

  return {
    check(fields) {
      build();
      const shown = fields.filter(Boolean).map(fvVisible);
      const ok = pristine.validate(shown);
      if (!ok) {
        const first = shown.find((el) => el.getAttribute("aria-invalid") === "true");
        if (first) {
          first.focus({ preventScroll: true });
          first.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      }
      return ok;
    },
    serverError(el, message) {
      build();
      const field = fvVisible(el);
      field.pristine.errors = [];
      pristine.addError(field, message);
      return true;
    },
    visible: fvVisible,
  };
}
window.publicForm = publicForm;

/* -------------------------------------------------------- flatpickr auto-init
 * One options object for the whole app: the portal's pickers must read exactly
 * like the public booking widget's (theme lives in app.css, `.flatpickr-*`).
 * `data-fp-past` drops the no-past-dates rule — back-office trips are sometimes
 * entered, or corrected, after they ran.
 *
 * Escape inside a picker must not also close the dialog around it. flatpickr's own
 * Escape handler sits on document and runs before any window listener, so by the
 * time a modal sees the key its calendar is already shut and undetectable — stamp
 * the close instead, and let the modal ask whether one just happened.
 *
 * `disableMobile`: left to itself flatpickr swaps in the browser's native date/time
 * input on any phone or tablet, so customers saw the OS calendar on the wedding form.
 * Every date and time in the app uses this calendar, on every device. */
let fpClosedAt = 0;
const FP_BASE = { disableMobile: true, onClose: () => { fpClosedAt = Date.now(); } };
window.fpJustClosed = () => Date.now() - fpClosedAt < 250;

/* A calendar closes itself the moment you click a day; the time row has no such
 * gesture — nudging hours and minutes never ends, so Escape or a click outside was
 * the only way out and agents sat there looking for the exit. Give every time picker
 * an explicit Done. */
function fpAddDone(fp) {
  const panel = fp.calendarContainer;
  if (!panel || panel.querySelector(".fp-done")) return;
  const done = document.createElement("button");
  done.type = "button";
  done.className = "fp-done";
  done.textContent = "Done";
  done.addEventListener("click", () => fp.close());
  panel.appendChild(done);
}

const FP_DATE = { ...FP_BASE, altInput: true, altFormat: "F j, Y", dateFormat: "Y-m-d", minDate: "today" };
const FP_TIME = { ...FP_BASE, enableTime: true, noCalendar: true, dateFormat: "H:i", altInput: true, altFormat: "h:i K", time_24hr: false,
                  onReady: (dates, str, fp) => fpAddDone(fp) };
/* Staff read and pick the 24-hour clock; customers keep AM/PM. The staff shell
 * (base.html) marks <html data-clock="24">, so every picker on a staff page is
 * 24-hour without asking and a public page never is. */
const FP_TIME_24 = { ...FP_TIME, altFormat: "H:i", time_24hr: true };

/** Matches inside `root` plus `root` itself, so x-for rows can pass their own input. */
function fpTargets(root, selector) {
  const found = Array.from(root.querySelectorAll ? root.querySelectorAll(selector) : []);
  if (root.matches && root.matches(selector)) found.unshift(root);
  return found;
}

function initFlatpickr(root = document) {
  if (typeof window.flatpickr === "undefined") return;
  fpTargets(root, "input[data-flatpickr]").forEach((el) => {
    if (el._flatpickr) return;
    const opts = { ...FP_DATE };
    if (el.hasAttribute("data-fp-past")) delete opts.minDate;
    window.flatpickr(el, opts);
  });
  const opts = document.documentElement.dataset.clock === "24" ? FP_TIME_24 : FP_TIME;
  fpTargets(root, "input[data-flatpickr-time]").forEach((el) => {
    if (el._flatpickr) return;
    window.flatpickr(el, opts);
  });
}
document.addEventListener("DOMContentLoaded", () => initFlatpickr());
window.initFlatpickr = initFlatpickr;

/* Alpine writes straight to input.value, which the visible altInput never sees —
 * so a picker in reused markup (the reservation editor, an x-for stop row) keeps
 * showing the previous trip's date. Call from x-effect to repaint it. */
function fpSync(el, value) {
  const fp = el && el._flatpickr;
  if (!fp) return;
  // Compare against what flatpickr has *parsed*, never el.value: Alpine writes the
  // raw model straight onto the (now hidden) input, so el.value already matches
  // while the visible altInput is still blank.
  const shown = fp.selectedDates.length
    ? fp.formatDate(fp.selectedDates[0], fp.config.dateFormat)
    : "";
  if ((value || "") === shown) return;
  if (value) fp.setDate(value, false);
  else fp.clear(false);
}
window.fpSync = fpSync;

/* The same altInput divergence, for the disabled state. flatpickr copies the input's
 * attributes once at init, so a later `:disabled` lands on the hidden real input while
 * the visible altInput stays live and still opens the picker. The altInput inherits the
 * original's className, so `disabled:opacity-50` greys it out on its own — nothing to
 * toggle here but the property itself. */
function fpDisabled(el, disabled) {
  const fp = el && el._flatpickr;
  if (!fp || !fp.altInput) return;
  fp.altInput.disabled = !!disabled;
  if (disabled) fp.close();
}
window.fpDisabled = fpDisabled;

/** The staff clock (`apps/core/clock.py`'s twin): "9:05" → "09:05", "17:35" stays.
 * Empty for anything unparseable. */
function staffClock(hhmm) {
  const [h, m] = String(hhmm || "").split(":").map(Number);
  if (!Number.isInteger(h) || !Number.isInteger(m)) return "";
  return String(h).padStart(2, "0") + ":" + String(m).padStart(2, "0");
}
window.staffClock = staffClock;

/* ---------------------------------------------- flight verification (spec 2026-08-29) */
/* Tailwind only emits classes it finds as literals: keep every chip/icon class string
   whole here, never assembled. The server picks `chip`/`icon` per state (Flight.pill()). */
const FLIGHT_CHIP_BASE =
  "inline-flex items-center gap-1 text-[11px] font-semibold px-2 py-0.5 rounded-full num whitespace-nowrap";
window.FLIGHT_CHIP_BASE = FLIGHT_CHIP_BASE;

/** POST one flight to the verify endpoint. Resolves to the pill dict, or null after a toast. */
async function verifyFlight(payload) {
  const meta = document.querySelector('meta[name="flight-verify-url"]');
  if (!meta || !meta.content) return null;
  let status = 0, data = {};
  try {
    const resp = await fetch(meta.content, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken") },
      body: JSON.stringify(payload),
    });
    status = resp.status;
    data = await resp.json().catch(() => ({}));
  } catch (e) {
    Alpine.store("toast").push({ type: "danger", title: "Network error — could not verify the flight" });
    return null;
  }
  if (status !== 200) {
    Alpine.store("toast").push({
      type: status === 503 ? "info" : "danger",
      title: data.error || "Could not verify the flight",
      timeout: 7000,
    });
    return null;
  }
  return data;
}
window.verifyFlight = verifyFlight;

/** Dispatch drawer block: pill + detail + a Refresh that honours the re-check window. */
function flightStatus(opts = {}) {
  return {
    payload: opts.payload || {},
    pill: opts.initial || null,
    label: opts.label || "",
    enabled: !!opts.enabled,
    busy: false,
    now: Date.now(),
    _timer: null,
    init() { this._timer = setInterval(() => { this.now = Date.now(); }, 15000); },
    destroy() { clearInterval(this._timer); },
    get waitMinutes() {
      if (!this.pill || !this.pill.refresh_allowed_at) return 0;
      const ms = Date.parse(this.pill.refresh_allowed_at) - this.now;
      return ms > 0 ? Math.ceil(ms / 60000) : 0;
    },
    get canCheck() {
      return this.enabled && !this.busy && !!this.payload.direction && !!this.payload.date && this.waitMinutes === 0;
    },
    get reason() {
      if (!this.payload.direction) return "Set Arriving/Departing in the editor";
      if (!this.payload.date) return "Set the trip date first";
      if (this.waitMinutes) return "Cached — next check allowed in " + this.waitMinutes + " min";
      return "Check this flight with aviationstack";
    },
    get buttonLabel() {
      if (!this.pill) return "Verify";
      const verb = this.pill.source === "flights" ? "Refresh" : "Re-check";
      const m = this.waitMinutes;
      if (!m) return verb;
      return verb + " in " + (m >= 60 ? Math.ceil(m / 60) + " h" : m + " min");
    },
    async check() {
      if (!this.canCheck) return;
      this.busy = true;
      const pill = await verifyFlight(this.payload);
      this.busy = false;
      if (pill) this.pill = pill;
    },
  };
}
window.flightStatus = flightStatus;

/** YYYY-MM-DD from a Date's LOCAL components. `toISOString()` gives the UTC date,
 *  which is tomorrow for any evening pickup in the US. */
function localDate(d) {
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}
window.localDate = localDate;

/* -------------------------------------------------- image upload (settings)
 * A styled dropzone layered over a real <input type="file"> — the input still
 * carries the value and submits normally; this only adds preview + drag/drop.
 * Preview mirrors the customer-facing vehicle card: the photo sits contained on
 * a tile, so the admin sees exactly what the customer will.
 */
function imageUpload(existingUrl) {
  return {
    existing: existingUrl || "",
    preview: existingUrl || "",
    filename: "",
    picked: false, // a new file was chosen this session
    dragging: false,
    _blobUrl: "", // object URL we own and must revoke

    init() {
      this.input = this.$root.querySelector('input[type="file"]');
      if (this.input) this.input.addEventListener("change", () => this.onChange());
    },

    onDrop(e) {
      this.dragging = false;
      const files = e.dataTransfer && e.dataTransfer.files;
      if (!files || !files.length || !this.input) return;
      // Hand the dropped file to the real input so the form submits it unchanged.
      this.input.files = files;
      this.onChange();
    },

    onChange() {
      const file = this.input.files && this.input.files[0];
      this._releaseBlob();
      if (!file) {
        this.revert();
        return;
      }
      this._blobUrl = URL.createObjectURL(file);
      this.preview = this._blobUrl;
      this.filename = file.name;
      this.picked = true;
    },

    clear() {
      if (this.input) this.input.value = "";
      this._releaseBlob();
      this.revert();
    },

    revert() {
      this.preview = this.existing;
      this.filename = "";
      this.picked = false;
    },

    _releaseBlob() {
      if (this._blobUrl) {
        URL.revokeObjectURL(this._blobUrl);
        this._blobUrl = "";
      }
    },
  };
}
window.imageUpload = imageUpload;

/* ------------------------------------------------ smart-address (reusable) */
/* Address ranking — all tunable constants here, no magic numbers in the scorer. */
// score = upstream index (relevance) + a continuous per-mile distance penalty, so the
// closest match wins at ANY distance while a strong upstream #0 still surfaces. Coordless
// results get no distance term (keep their upstream rank). Tune DIST_WEIGHT up to favor local more.
const SMART_ADDRESS_RANKING = { INDEX_WEIGHT: 1.0, DIST_WEIGHT: 0.003, TOP_N: 8 };

function haversineMiles(a, b) {
  if (a.lat == null || a.lon == null || b.lat == null || b.lon == null || Number.isNaN(b.lat) || Number.isNaN(b.lon)) {
    return Infinity;
  }
  const R = 3958.8, rad = (d) => (d * Math.PI) / 180;
  const dLat = rad(b.lat - a.lat), dLon = rad(b.lon - a.lon);
  const s = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLon / 2) ** 2;
  return R * 2 * Math.atan2(Math.sqrt(s), Math.sqrt(1 - s));
}

function smartAddress(opts = {}) {
  return {
    updateUrl: opts.updateUrl,
    acUrl: opts.acUrl,
    fields: opts.fields || {},
    query: "",
    results: [],
    open: false,
    loading: false,
    active: -1,
    _raw: [],
    biasLat: opts.fallbackLat ?? null,
    biasLon: opts.fallbackLon ?? null,
    _saved: null,
    /* Search worldwide instead of US-only. Never saved: a saved foreign address opens ticked. */
    international: false,

    init() {
      this._saved = JSON.stringify(this.fields);
      this.international = !!(this.fields.country || "").trim() && !this.isUS(this.fields.country);
      this.$nextTick(() => this.syncStateSelect());
    },

    isUS(c) {
      return ["US", "United States", "United States of America"].includes((c || "").trim());
    },

    // Reflect fields.state in the (Tom Select) state dropdown — scoped to THIS component's root so
    // primary/billing don't collide. create=1 means a value not in the list is accepted.
    // Tom Select's setValue() only shows a value that is already a registered option — it never
    // creates one on its own (createItem() only runs from interactive click/enter). Legacy
    // addresses may carry a full state name (e.g. "Virginia") that isn't in us_states, so register
    // it as a synthetic option first or the widget silently blanks instead of showing it.
    syncStateSelect() {
      const el = this.$root && this.$root.querySelector("select[data-tom]");
      if (!el || !el.tomselect) return;
      const ts = el.tomselect;
      const v = this.fields.state;
      if (!v) {
        ts.clear(true); // a later pick with no state must not leave the prior state showing
        return;
      }
      if (!ts.options[v]) ts.addOption({ value: v, text: v });
      ts.setValue(v, true);
    },

    // ---- read-only display (sa-view block) ----
    hasAddress() {
      const f = this.fields;
      return !!(f.landmark_name || f.line1 || f.line2 || f.city || f.state || f.postal);
    },
    streetLine() {
      return [this.fields.line1, this.fields.line2].filter(Boolean).join(", ");
    },
    cityLine() {
      const f = this.fields;
      const statePostal = [f.state, f.postal].filter(Boolean).join(" ");
      return [f.city, statePostal].filter(Boolean).join(", ");
    },

    // Airports are held out of the proximity sort and always lead — see partitionAirports.
    rank(results) {
      const cfg = SMART_ADDRESS_RANKING;
      const [airports, rest] = partitionAirports(results);
      // Worldwide: no pull toward the home area, or Paris, VA outranks Paris, France.
      const center = this.international ? { lat: null, lon: null } : { lat: this.biasLat, lon: this.biasLon };
      const ranked = rest
        .map((r, i) => {
          const d = haversineMiles(center, { lat: parseFloat(r.latitude), lon: parseFloat(r.longitude) });
          const distTerm = Number.isFinite(d) ? d * cfg.DIST_WEIGHT : 0;
          return { r, s: i * cfg.INDEX_WEIGHT + distTerm };
        })
        .sort((a, b) => a.s - b.s)
        .map((x) => x.r);
      return airports.concat(ranked).slice(0, cfg.TOP_N);
    },

    search() {
      const q = this.query.trim();
      if (!q) { this.results = []; this._raw = []; this.open = false; return; }
      this.loading = true; this.open = true;
      let url = `${this.acUrl}?q=${encodeURIComponent(q)}`;
      if (this.biasLat != null && this.biasLon != null) url += `&lat=${this.biasLat}&lon=${this.biasLon}`;
      if (this.international) url += "&intl=1";
      fetch(url, { headers: { "X-Requested-With": "fetch" } })
        .then((r) => r.json())
        .then((d) => { this._raw = d.results || []; this.results = this.rank(this._raw); this.active = this.results.length ? 0 : -1; })
        .catch(() => { this.results = []; this._raw = []; })
        .finally(() => { this.loading = false; });
    },
    move(delta) {
      if (!this.results.length) return;
      this.active = (this.active + delta + this.results.length) % this.results.length;
    },
    choose(i) {
      const r = this.results[i]; if (!r) return;
      // Populate the bound fields from the picked result; the search box value is discarded.
      for (const k of Object.keys(this.fields)) if (k in r) this.fields[k] = r[k] ?? "";
      this.syncStateSelect();
      this.query = ""; this.closeResults();
      this.saveAll();
    },
    closeResults() { this.open = false; this.results = []; this.active = -1; },

    save(/* field */) { this.saveAll(); },  // per-field blur → persist the whole group (simple + safe)
    saveAll() {
      const snapshot = JSON.stringify(this.fields);
      if (snapshot === this._saved) return;
      const body = new URLSearchParams();
      for (const [k, v] of Object.entries(this.fields)) body.append(k, v ?? "");
      fetch(this.updateUrl, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded", "X-CSRFToken": getCookie("csrftoken") },
        body,
      }).then((r) => {
        if (r.ok) { this._saved = snapshot; Alpine.store("toast").push({ type: "success", title: "Address saved" }); return; }
        Alpine.store("toast").push({ type: "danger", title: "Could not save address" });
      }).catch(() => Alpine.store("toast").push({ type: "danger", title: "Network error — address not saved" }));
    },
  };
}

/* ---------------------------------------------- public booking autocomplete */
/* Shared low-level fetch against the PUBLIC geocode proxy — no auth, no auto-save. */
/* `intl` searches worldwide; the server is US-only otherwise (the public proxy ignores it). */
function geocodeSearch(acUrl, q, biasLat, biasLon, signal, intl = false) {
  q = (q || "").trim();
  if (!q) return Promise.resolve([]);
  let url = `${acUrl}?q=${encodeURIComponent(q)}`;
  if (biasLat != null && biasLon != null) url += `&lat=${biasLat}&lon=${biasLon}`;
  if (intl) url += "&intl=1";
  return fetch(url, { headers: { "X-Requested-With": "fetch" }, signal })
    .then((r) => r.json())
    .then((d) => d.results || [])
    .catch((e) => {
      if (e.name === "AbortError") throw e; // caller drops it; do not clear results
      return [];
    });
}
window.geocodeSearch = geocodeSearch;

/* One-line label from a decomposed LocationIQ result (see geocoding._decompose). */
function formatAddressLine(r) {
  const head = r.landmark_name || r.line1 || "";
  const cityState = [r.city, [r.state, r.postal].filter(Boolean).join(" ")].filter(Boolean).join(", ");
  const line = [head, cityState].filter(Boolean).join(", ");
  return line || r.display_name || "";
}
window.formatAddressLine = formatAddressLine;

/* Split airport results (server-ranked, must stay on top) from the rest. The proximity
   sort below would otherwise sink an airport beneath any closer street address — and the
   TOP_N truncation could drop it entirely. */
function partitionAirports(results) {
  const airports = [], rest = [];
  for (const r of results) (r.is_airport ? airports : rest).push(r);
  return [airports, rest];
}

/* Reorder autocomplete results by proximity to a bias center (mirrors smartAddress.rank).
   With no center (geolocation denied and no fallback) it preserves the server order.
   Airports are held out of the sort and always lead. */
function rankByProximity(results, lat, lon) {
  const cfg = SMART_ADDRESS_RANKING;
  const [airports, rest] = partitionAirports(results);
  if (lat == null || lon == null) return airports.concat(rest).slice(0, cfg.TOP_N);
  const center = { lat, lon };
  const ranked = rest
    .map((r, i) => {
      const d = haversineMiles(center, { lat: parseFloat(r.latitude), lon: parseFloat(r.longitude) });
      const distTerm = Number.isFinite(d) ? d * cfg.DIST_WEIGHT : 0;
      return { r, s: i * cfg.INDEX_WEIGHT + distTerm };
    })
    .sort((a, b) => a.s - b.s)
    .map((x) => x.r);
  return airports.concat(ranked).slice(0, cfg.TOP_N);
}

/* NOTE: address suggestions are biased by ADDRESS_BIAS_CENTER (settings → every
   widget's fallbackLat/fallbackLon), never by the browser's geolocation API. We
   deliberately do not prompt: every trip we quote happens in the DMV, so the
   service-area center already describes where the addresses are, and a visitor
   browsing from another metro would have been biased to the wrong one. */

/* Single-line address input for the public booking form (pickup / drop-off). */
function addressAutocomplete(opts = {}) {
  return {
    acUrl: opts.acUrl,
    value: opts.value || "",
    lat: opts.lat || "",
    lng: opts.lng || "",
    display: opts.display || "",
    airport: opts.airport || "",
    results: [],
    open: false,
    active: -1,
    loading: false,
    biasLat: opts.fallbackLat ?? null,
    biasLon: opts.fallbackLon ?? null,
    _raw: [],
    _ctl: null,
    search() {
      // Not an airport any more → the flight row hides; empty it so a stale value
      // never reaches the server under a field the visitor can't see.
      this.airport = "";
      const root = this.$root || this.$el;
      const flight = root?.querySelector('input[name$="_flight"]'); if (flight) flight.value = "";
      const sel = root?.querySelector('select[name$="_airline"]'); if (sel?.tomselect) sel.tomselect.clear(true);
      const q = this.value.trim();
      this._ctl?.abort();
      if (!q) { this.results = []; this._raw = []; this.open = false; this.loading = false; return; }
      this._ctl = new AbortController();
      this.loading = true; this.open = true;
      geocodeSearch(this.acUrl, q, this.biasLat, this.biasLon, this._ctl.signal).then((rs) => {
        this._raw = rs;
        this.results = rankByProximity(rs, this.biasLat, this.biasLon);
        this.active = this.results.length ? 0 : -1;
        this.loading = false;
      }).catch(() => { /* superseded by a newer keystroke — leave state alone */ });
    },
    statusText() {
      if (this.loading) return "Searching addresses";
      if (!this.results.length) return this.value ? "No matches" : "";
      return `${this.results.length} address suggestions available`;
    },
    move(d) {
      if (!this.results.length) return;
      this.active = (this.active + d + this.results.length) % this.results.length;
    },
    choose(i) {
      const r = this.results[i]; if (!r) return;
      this.value = formatAddressLine(r);
      this.lat = r.latitude || ""; this.lng = r.longitude || ""; this.display = r.display_name || "";
      this.airport = r.is_airport ? String(r.airport_id || "") : "";
      this.closeResults();
    },
    closeResults() { this.open = false; this.results = []; this.active = -1; },
  };
}
window.addressAutocomplete = addressAutocomplete;

/* Public quote form. Owns the trip-type toggle everywhere, and (when twoStep is set,
   i.e. the homepage hero) the two-step progressive disclosure. */
function quoteSteps(opts = {}) {
  return {
    twoStep: !!opts.twoStep,
    tripType: opts.tripType || "transfer",
    // On a server-side error re-render, open the step holding the first error.
    // name/email/phone are the only server-required fields, so that is step 2.
    step: opts.twoStep && !opts.hasErrors ? 1 : 2,
    // Snapshotted when step 1 is cleared. It cannot be a lazy x-text call: summary()
    // reads field values straight off the DOM, which Alpine's reactivity cannot see,
    // so x-text would only re-run when some *other* reactive prop changed and would
    // render a stale trip.
    summaryText: "",
    _onPop: null,

    // APC-5 / feedback A2: Back off step 2 returns to step 1, not off the page — the
    // browser's Back button and the on-page one share the popstate route. The DOM inputs
    // sit under x-show (never removed), so stepping back and forth keeps what was typed,
    // and the browser's bfcache covers a full navigation away and back.
    init() {
      this.fv = publicForm(this.$root);
      if (!this.twoStep) return;
      this._onPop = (e) => { this.step = (e.state && e.state.quoteStep) || 1; };
      window.addEventListener("popstate", this._onPop);
      history.replaceState({ ...history.state, quoteStep: 1 }, "");
      if (this.step === 2) history.pushState({ ...history.state, quoteStep: 2 }, "");
    },
    destroy() {
      if (this._onPop) window.removeEventListener("popstate", this._onPop);
    },

    submitLabel() {
      if (!this.twoStep) return "Request a quote";
      return this.step === 1 ? "Get my quote" : "Send my request";
    },

    // $root, never $el: Alpine resolves $el to the element the expression runs on,
    // which for @click is the button — a button contains no fields, so every lookup
    // would come back null and the gate would silently pass.
    fields(...names) {
      return names.map((name) => this.$root.querySelector(`[name="${name}"]`));
    },

    // The trip. Each field's rules and copy live on the input; hours only when hourly.
    stepOneFields() {
      const names = ["pickup", "dropoff", "pickup_date", "pickup_time", "passengers"];
      if (this.tripType === "hourly") names.push("hours");
      return this.fields(...names);
    },

    stepTwoFields() {
      return this.fields("name", "email", "phone");
    },

    validateStepOne() {
      return this.fv.check(this.stepOneFields());
    },

    onSubmit(e) {
      if (!this.twoStep || this.step === 2) {
        // The hero already cleared step 1 on its way here; the one-step form checks it now.
        const fields = this.twoStep
          ? this.stepTwoFields()
          : [...this.stepOneFields(), ...this.stepTwoFields()];
        if (!this.fv.check(fields)) e.preventDefault();
        return;
      }
      e.preventDefault();
      if (!this.validateStepOne()) return;
      this.summaryText = this.summary();
      this.step = 2;
      history.pushState({ ...history.state, quoteStep: 2 }, "");
    },

    back() {
      // popstate flips step back to 1 and keeps the browser Back button in sync.
      if (this.step === 2) history.back();
    },

    // Reads flatpickr's altInput display values, not the raw Y-m-d / H:i.
    summary() {
      const val = (name) => {
        const el = this.$root.querySelector(`[name="${name}"]`); // see validateStepOne
        if (!el) return "";
        return (el._flatpickr?.altInput?.value || el.value || "").trim();
      };
      const label = this.tripType === "hourly" ? "Hourly" : "Transfer";
      // Stops live in a nested bookingStops component, so read the serialised
      // hidden field rather than reaching into its state.
      let stops = 0;
      try {
        stops = (JSON.parse(val("stops_json") || "[]") || []).length;
      } catch (e) {
        stops = 0;
      }
      const route = [
        val("pickup"),
        stops ? `${stops} stop${stops === 1 ? "" : "s"}` : null,
        val("dropoff"),
      ].filter(Boolean).join(" → ");
      const when = [val("pickup_date"), val("pickup_time")].filter(Boolean).join(", ");
      const pax = val("passengers");
      const parts = [label, route, when];
      if (this.tripType === "hourly" && val("hours")) parts.push(`${val("hours")} hrs`);
      if (pax) parts.push(`${pax} passenger${pax === "1" ? "" : "s"}`);
      return parts.filter(Boolean).join(" · ");
    },
  };
}
window.quoteSteps = quoteSteps;

/* Repeater for optional in-between stops; serializes to one hidden stops_json field. */
function bookingStops(opts = {}) {
  return {
    acUrl: opts.acUrl,
    stops: [],
    _r: {}, // per-row results cache keyed by index
    biasLat: opts.fallbackLat ?? null,
    biasLon: opts.fallbackLon ?? null,
    max: 4,
    canAdd() { return this.stops.length < this.max; },
    add() {
      if (!this.canAdd()) return;
      this.stops.push({ address: "", lat: "", lng: "", display: "", airport: "", airline: "", flight: "", direction: "" });
    },
    remove(i) { this.stops.splice(i, 1); },
    // Reassign rather than mutate: rowState() hands back a throwaway object when the
    // row has no cached results yet, so mutating that would silently go nowhere.
    move(i, d) {
      const st = this._r[i];
      if (!st || !st.list.length) return;
      this._r[i] = { ...st, active: ((st.active ?? -1) + d + st.list.length) % st.list.length };
    },
    chooseActive(i) {
      const st = this._r[i];
      if (st && st.active >= 0) this.choose(i, st.active);
    },
    search(i) {
      const s = this.stops[i];
      // Not an airport any more → the flight row hides; empty it so a stale value
      // never reaches the server under a row the visitor can't see. The picker itself
      // resyncs via the row's x-effect (keyed rows get reused by Alpine when an
      // earlier stop is removed, so the DOM select must follow this stop's own data,
      // not stay pinned to whatever stop last owned that row).
      s.airport = ""; s.airline = ""; s.flight = ""; s.direction = "";
      const q = (s.address || "").trim();
      if (!q) { this._r[i] = { open: false, list: [], active: -1 }; return; }
      geocodeSearch(this.acUrl, q, this.biasLat, this.biasLon).then((rs) => {
        const list = rankByProximity(rs, this.biasLat, this.biasLon);
        this._r[i] = { open: true, list, active: list.length ? 0 : -1 };
      });
    },
    rowState(i) { return this._r[i] || { open: false, list: [], active: -1 }; },
    choose(i, j) {
      const rs = this.rowState(i); const r = rs.list[j]; if (!r) return;
      const s = this.stops[i];
      s.address = formatAddressLine(r);
      s.lat = r.latitude || ""; s.lng = r.longitude || ""; s.display = r.display_name || "";
      s.airport = r.is_airport ? String(r.airport_id || "") : "";
      this._r[i] = { open: false, list: [], active: -1 };
    },
    closeRow(i) { this._r[i] = { open: false, list: [], active: -1 }; },
    json() {
      return JSON.stringify(
        this.stops
          .filter((s) => (s.address || "").trim())
          .map((s) => ({
            address: s.address,
            lat: s.lat || null,
            lng: s.lng || null,
            display: s.display,
            airport: s.airport || null,
            airline: s.airline || null,
            flight: s.flight || "",
            direction: s.direction || "",
          })),
      );
    },
  };
}
window.bookingStops = bookingStops;

window.smartAddress = smartAddress;

/* ------------------------------------------- customer search (contact modal)
 * Type-ahead over existing customers for the New booking / New lead modal.
 * Picking one links the lead to that contact (hidden `contact_id`) and pre-fills the
 * form; the server then treats any edit as a deliberate profile update.
 *
 * The fields are plain inputs shared with the create-a-new-customer path, so this
 * writes to them by id rather than owning them with x-model. The phone is the exception:
 * a <phone-input> on x-model="phone", whose flag and formatting follow the number set.
 */
function contactPicker(opts = {}) {
  return {
    searchUrl: opts.searchUrl,
    preset: opts.preset || null, // a contact_search row to open already linked to
    idPrefix: opts.idPrefix || "nl", // matches id_prefix on components/customer_picker.html
    query: "",
    results: [],
    open: false,
    loading: false,
    active: -1,
    selected: null,
    hint: null, // an existing customer matching the typed phone/email
    phone: "",

    fieldEl(name) {
      return document.getElementById(`${this.idPrefix}-${name}`);
    },
    setField(name, value) {
      if (name === "phone") { this.phone = value || ""; return; }
      const el = this.fieldEl(name);
      if (el) el.value = value || "";
    },
    readField(name) {
      if (name === "phone") return this.phone.trim();
      const el = this.fieldEl(name);
      return el ? el.value.trim() : "";
    },

    subtitle(r) {
      return [r.company, r.phone, r.email].filter(Boolean).join(" · ");
    },
    leadCount(r) {
      if (!r || !r.leads) return "New contact";
      return r.leads === 1 ? "1 lead" : `${r.leads} leads`;
    },

    search() {
      const q = this.query.trim();
      if (!q) { this.closeResults(); return; }
      this.loading = true; this.open = true;
      fetch(`${this.searchUrl}?q=${encodeURIComponent(q)}`, { headers: { "X-Requested-With": "fetch" } })
        .then((r) => r.json())
        .then((d) => { this.results = d.results || []; this.active = this.results.length ? 0 : -1; })
        .catch(() => { this.results = []; this.active = -1; })
        .finally(() => { this.loading = false; });
    },

    /* Does the typed phone/email already belong to someone? Answered server-side —
     * find_match owns the E.164-vs-raw rules and must not be reimplemented here. */
    checkMatch() {
      if (this.selected) return;
      const phone = this.readField("phone");
      const email = this.readField("email");
      if (!phone && !email) { this.hint = null; return; }
      const qs = new URLSearchParams({ phone, email });
      fetch(`${this.searchUrl}?${qs}`, { headers: { "X-Requested-With": "fetch" } })
        .then((r) => r.json())
        .then((d) => { this.hint = d.match || null; })
        .catch(() => { this.hint = null; });
    },

    move(delta) {
      if (!this.results.length) return;
      this.active = (this.active + delta + this.results.length) % this.results.length;
    },
    choose(i) {
      const r = this.results[i];
      if (!r) return;
      this.link(r);
    },
    useHint() {
      if (this.hint) this.link(this.hint);
    },
    link(r) {
      this.selected = r;
      this.hint = null;
      this.setField("name", r.name);
      this.setField("company", r.company);
      this.setField("phone", r.phone);
      this.setField("email", r.email);
      this.query = "";
      this.closeResults();
    },
    /* Unlink clears the linked customer's details too (LEAD-02): left on screen, their
     * email or phone matched the new lead straight back to the customer just unlinked. */
    unlink() {
      this.selected = null;
      for (const f of ["name", "company", "phone", "email"]) this.setField(f, "");
      this.$nextTick(() => this.fieldEl("name")?.focus());
    },

    closeResults() { this.open = false; this.results = []; this.active = -1; },

    usePreset() {
      if (this.preset && !this.selected) this.$nextTick(() => this.link(this.preset));
    },
    /* A reopened modal starts clean — otherwise the next booking silently inherits the
     * last one's customer, which is the one mistake this feature must not introduce. */
    reset() {
      this.selected = null; this.hint = null; this.query = "";
      this.closeResults();
      for (const f of ["name", "company", "phone", "email"]) this.setField(f, "");
    },
  };
}
window.contactPicker = contactPicker;

/* ------------------------------------------------------- wedding intake (2026-08-30)
 * The customer describes their wedding and reviews what they told us. Seven steps, all
 * state client-side, ONE post at the end — the same shape as quoteSteps() above, just
 * longer. Nothing is derived from the answers (retired 2026-09-19): the office builds
 * the trips. The review step's labels repeat apps/public/wedding.py:wedding_answers,
 * which is the authority for the categories and wording — change one, change the other.
 *
 * In the office (`portal`) there are no steps at all: every category shows at once in
 * the workspace's Edit details modal, and showStep() is what makes the shared step
 * partials serve both.
 */
const WEDDING_STEPS = ["date", "venue", "who", "hotels", "times", "review", "contact"];
/* The categories an answer can be edited under — the steps minus review and contact. */
const WEDDING_CATEGORIES = ["date", "venue", "who", "hotels", "times"];
/* What a gated step needs, shown under Continue once it is pressed without it. */
const WEDDING_STEP_MESSAGES = {
  date: "Pick your wedding date to continue.",
  venue: "Choose your venue, or type its name.",
  who: "Pick at least one group to continue.",
  hotels: "Add a hotel, or choose “We haven't booked hotels yet.”",
};
/* Tabler icon inner-markup (outline, stroke-width 2), matched to `static/icons/`.
 * The template supplies the <svg> wrapper (h-[22px] w-[22px], currentColor). */
const WEDDING_GROUPS = [
  {
    key: "guests", title: "Our guests", hint: "Shuttles between hotels and the venue",
    icon: '<path d="M10 13a2 2 0 1 0 4 0a2 2 0 0 0 -4 0"/><path d="M8 21v-1a2 2 0 0 1 2 -2h4a2 2 0 0 1 2 2v1"/><path d="M15 5a2 2 0 1 0 4 0a2 2 0 0 0 -4 0"/><path d="M17 10h2a2 2 0 0 1 2 2v1"/><path d="M5 5a2 2 0 1 0 4 0a2 2 0 0 0 -4 0"/><path d="M3 13v-1a2 2 0 0 1 2 -2h2"/>',
  },
  {
    key: "party", title: "The wedding party", hint: "Bridesmaids, groomsmen, the two of you",
    icon: '<path d="M4 5h2"/><path d="M5 4v2"/><path d="M11.5 4l-.5 2"/><path d="M18 5h2"/><path d="M19 4v2"/><path d="M15 9l-1 1"/><path d="M18 13l2 -.5"/><path d="M18 19h2"/><path d="M19 18v2"/><path d="M14 16.518l-6.518 -6.518l-4.39 9.58a1 1 0 0 0 1.329 1.329l9.579 -4.39z"/>',
  },
  {
    key: "family", title: "Family & VIPs", hint: "Parents, grandparents, close family",
    icon: '<path d="M9 7m-4 0a4 4 0 1 0 8 0a4 4 0 1 0 -8 0"/><path d="M3 21v-2a4 4 0 0 1 4 -4h4a4 4 0 0 1 4 4v2"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/><path d="M21 21v-2a4 4 0 0 0 -3 -3.85"/>',
  },
  {
    key: "couple", title: "Just the two of us", hint: "A private car for the exit",
    icon: '<path d="M7 17m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0"/><path d="M17 17m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0"/><path d="M5 17h-2v-6l2 -5h9l4 5h1a2 2 0 0 1 2 2v4h-2m-4 0h-6m-6 -6h15m-6 0v-5"/>',
  },
];

function weddingPlanner(opts = {}) {
  const saved = opts.resume || null;
  return {
    venuesUrl: opts.venuesUrl,
    groupsMeta: WEDDING_GROUPS,
    steps: WEDDING_STEPS,
    resumed: !!(saved && saved.resume),
    quoteNo: (saved && saved.quote_no) || "",
    // Portal mode (the office's Edit details): the lead already has a contact, there is
    // nothing to review before sending, and every category is on screen at once. An
    // explicit option, NOT something read off the saved answers — a brand-new wedding
    // started from the New wedding button has none, and it is just as much the office's.
    portal: !!opts.portal,

    step: 0,
    // Steps where Continue was pressed unanswered; see stepError.
    attempted: {},
    date: (saved && saved.wedding_date) || "",
    venue: (saved && saved.venue) || null,
    venueName: (saved && saved.venue_name) || "",
    sameSite: saved ? saved.same_site !== false : true,
    ceremony: (saved && saved.ceremony) || null,
    ceremonyName: (saved && saved.ceremony && saved.ceremony.name) || "",
    who: (saved && saved.groups) || [],
    counts: {
      guests: (saved && saved.guest_count) || 100,
      party: (saved && saved.party_count) || 12,
      family: (saved && saved.family_count) || 8,
    },
    hotels: (saved && saved.hotels) || [],
    hotelsTbd: !!(saved && saved.hotels_tbd),
    ceremonyTime: (saved && saved.ceremony_time) || "16:00",
    endTime: (saved && saved.end_time) || "23:00",
    timesTbd: !!(saved && saved.times_tbd),
    notes: (saved && saved.notes) || "",
    contact: {
      name: (saved && saved.name) || "",
      email: (saved && saved.email) || "",
      phone: (saved && saved.phone) || "",
    },
    submitting: false,

    // typeahead
    query: { venue: "", ceremony: "", hotel: "" },
    results: { venue: [], ceremony: [], hotel: [] },
    open: { venue: false, ceremony: false, hotel: false },
    active: { venue: -1, ceremony: -1, hotel: -1 },
    _ctl: {},

    // APC-5 / feedback A2: keep the browser's Back button and the on-page one on one
    // route, and don't lose answers when the visitor navigates away and returns.
    _storageKey: "apc-wedding-plan-v1",
    _onPop: null,
    _onHide: null,

    init() {
      // The office has no steps, so no history to keep and no draft to restore.
      if (this.portal) return;
      this.fv = publicForm(this.$root);
      // A customer's resume link drops straight onto the review of what they told us. A
      // brand-new visit rehydrates whatever a previous, abandoned visit had entered.
      if (this.resumed) this.step = WEDDING_STEPS.indexOf("review");
      else this._restore();
      // Seed the entry for the step we open on. The first Back then leaves the page
      // (correct — Back off step 1 goes home) and every later Back walks one step.
      history.replaceState({ ...history.state, weddingStep: this.step }, "");
      this._onPop = (e) => this._goto((e.state && e.state.weddingStep) || 0, false);
      this._onHide = () => this._persist();
      window.addEventListener("popstate", this._onPop);
      window.addEventListener("pagehide", this._onHide);
      this.track(this.stepName);
    },
    destroy() {
      if (this._onPop) window.removeEventListener("popstate", this._onPop);
      if (this._onHide) window.removeEventListener("pagehide", this._onHide);
    },

    /* Save / restore the whole answer set so a full navigation away and back doesn't
     * wipe it (A2). sessionStorage, not local: it is this visit's draft, not a
     * cross-session one — the emailed resume link is the durable path. */
    _persist() {
      if (this._submitted) return;
      try {
        sessionStorage.setItem(this._storageKey, JSON.stringify({
          step: this.step, date: this.date, venue: this.venue, venueName: this.venueName,
          sameSite: this.sameSite, ceremony: this.ceremony, ceremonyName: this.ceremonyName,
          who: this.who, counts: this.counts, hotels: this.hotels, hotelsTbd: this.hotelsTbd,
          ceremonyTime: this.ceremonyTime, endTime: this.endTime, timesTbd: this.timesTbd,
          notes: this.notes, contact: this.contact,
        }));
      } catch (e) { /* private mode / quota — the flow still works, just no local resume */ }
    },
    _restore() {
      let s = null;
      try { s = JSON.parse(sessionStorage.getItem(this._storageKey) || "null"); } catch (e) { s = null; }
      if (!s) return;
      this.date = s.date || "";
      this.venue = s.venue || null;
      this.venueName = s.venueName || "";
      this.sameSite = s.sameSite !== false;
      this.ceremony = s.ceremony || null;
      this.ceremonyName = s.ceremonyName || "";
      this.who = Array.isArray(s.who) ? s.who : [];
      this.counts = s.counts || this.counts;
      this.hotels = Array.isArray(s.hotels) ? s.hotels : [];
      this.hotelsTbd = !!s.hotelsTbd;
      this.ceremonyTime = s.ceremonyTime || "16:00";
      this.endTime = s.endTime || "23:00";
      this.timesTbd = !!s.timesTbd;
      this.notes = s.notes || "";
      this.contact = s.contact || this.contact;
      this.step = Math.min(Math.max(s.step || 0, 0), WEDDING_STEPS.length - 1);
    },
    _clearPersist() {
      try { sessionStorage.removeItem(this._storageKey); } catch (e) { /* nothing to clear */ }
    },

    /* ------------------------------------------------------------------ step model */
    get stepName() { return WEDDING_STEPS[this.step]; },
    // Nobody is being collected from a hotel, so don't ask which hotel.
    get needsHotels() { return this.who.includes("guests") || this.who.includes("family"); },
    get visibleSteps() {
      return WEDDING_STEPS.filter((s) => s !== "hotels" || this.needsHotels);
    },
    /* Whether a step partial is on screen. The website shows the current step; the
     * office shows every category it would have asked about, all at once. */
    showStep(name) {
      if (!this.portal) return this.stepName === name;
      return WEDDING_CATEGORIES.includes(name) && (name !== "hotels" || this.needsHotels);
    },
    /* The review step's "Change" links. A forward push, so Back returns to the review. */
    editStep(name) { this._goto(WEDDING_STEPS.indexOf(name)); },
    /* The office saves every category in one go, so it needs all of them answered. */
    get canSave() {
      return !!(this.date && (this.venue || this.venueName.trim()) && this.who.length
        && (!this.needsHotels || this.hotelsTbd || this.hotels.length));
    },
    get stepNumber() { return this.visibleSteps.indexOf(this.stepName) + 1; },
    get stepCount() { return this.visibleSteps.length; },
    railState(name) {
      const here = this.visibleSteps.indexOf(this.stepName);
      const i = this.visibleSteps.indexOf(name);
      return i < here ? "done" : i === here ? "on" : "";
    },

    canAdvance() {
      switch (this.stepName) {
        case "date": return !!this.date;
        case "venue": return !!(this.venue || this.venueName.trim());
        case "who": return this.who.length > 0;
        // "We haven't booked hotels yet" is a real answer, not a skip — 43% of
        // inquiries are six months out and genuinely cannot answer this.
        case "hotels": return this.hotelsTbd || this.hotels.length > 0;
        case "contact":
          return !!(this.contact.name.trim() && this.contact.email.trim());
        default: return true;
      }
    },

    /* Why Continue did nothing. Empty until it is pressed on an unanswered step, and
     * empty again the moment the step is answered. Contact's fields speak for themselves
     * (publicForm), so it has no entry here. */
    get stepError() {
      const name = this.stepName;
      if (!this.attempted[name] || this.canAdvance()) return "";
      return WEDDING_STEP_MESSAGES[name] || "";
    },

    /* The one place `step` moves. next(), the on-page Back button, and the browser's
     * Back button all land here; `push` writes a history entry (a forward move),
     * popstate replays one that already exists (APC-5 / A2). */
    _goto(i, push = true) {
      i = Math.max(0, Math.min(i, WEDDING_STEPS.length - 1));
      if (i === this.step) return;
      if (i > this.step) this.track(this.stepName, "completed");
      this.step = i;
      if (push) history.pushState({ ...history.state, weddingStep: i }, "", `#${this.stepName}`);
      this._persist();
      this.track(this.stepName);
      window.scrollTo({ top: 0, behavior: "smooth" });
    },
    next() {
      if (!this.canAdvance()) {
        this.attempted[this.stepName] = true;
        return;
      }
      let i = this.step + 1;
      while (i < WEDDING_STEPS.length && !this.visibleSteps.includes(WEDDING_STEPS[i])) i++;
      this._goto(Math.min(i, WEDDING_STEPS.length - 1));
    },
    back() {
      // Drive it through the browser so the on-page button and the browser Back button
      // are one path — popstate restores the previous step. Off step 0 nothing to pop.
      if (this.step > 0) history.back();
    },

    /* Step-level drop-off is the only way to tell whether the deep path is worth its
     * length (spec §7.3). No analytics vendor is installed yet, so this pushes to a
     * dataLayer and fires a DOM event — whatever tag manager arrives later picks both up
     * with no further work here. */
    track(step, phase = "viewed") {
      const detail = { event: "wedding_step", step, phase };
      (window.dataLayer = window.dataLayer || []).push(detail);
      window.dispatchEvent(new CustomEvent("wedding-step", { detail }));
    },

    /* ------------------------------------------------------------------- formatting */
    pad(n) { return String(n).padStart(2, "0"); },
    fmtTime(hhmm) {
      if (!hhmm) return "—";
      const [h, m] = hhmm.split(":").map(Number);
      const hour = h % 12 || 12;
      return `${hour}:${this.pad(m)} ${h >= 12 ? "PM" : "AM"}`;
    },
    fmtDate(iso) {
      if (!iso) return "—";
      // Noon, not midnight: a date-only string parses as UTC, and midnight UTC is the
      // previous day everywhere west of Greenwich — including every customer we have.
      return new Date(`${iso}T12:00:00`).toLocaleDateString("en-US",
        { weekday: "long", month: "long", day: "numeric", year: "numeric" });
    },
    daysOut(iso) {
      if (!iso) return null;
      const then = new Date(`${iso}T12:00:00`);
      const now = new Date();
      return Math.round((then - new Date(now.getFullYear(), now.getMonth(), now.getDate(), 12))
        / 86400000);
    },
    get leadTimeNote() {
      const days = this.daysOut(this.date);
      if (days === null) return null;
      if (days < 0) return { tone: "warn", text: "That date has already passed — double-check the year." };
      if (days < 45) return { tone: "warn", text: `That's ${days} days away. We'll flag this as time-sensitive and call you today.` };
      if (days < 200) return { tone: "gold", text: `About ${Math.round(days / 30)} months out — a good time to lock in a Saturday.` };
      return { tone: "info", text: "That's over a year out. We'll only ask what you already know — you can fill in the rest later." };
    },

    /* ------------------------------------------------------------------- places */
    siteName(place, typed, fallback) {
      if (place) return place.name;
      return (typed || "").trim() || fallback;
    },
    siteLine(place) {
      return place ? (place.location_line || place.sub || "") : "";
    },
    get venueLabel() { return this.siteName(this.venue, this.venueName, "Your venue"); },
    get ceremonyLabel() {
      if (this.sameSite) return this.venueLabel;
      return this.siteName(this.ceremony, this.ceremonyName, "Ceremony site");
    },

    /* ------------------------------------------------------------------ answers */
    bump(key, delta) {
      this.counts[key] = Math.max(1, Math.min(400, (this.counts[key] || 1) + delta));
    },
    setCount(key, value) {
      this.counts[key] = Math.max(1, Math.min(400, parseInt(value, 10) || 1));
    },
    toggleGroup(key) {
      this.who = this.who.includes(key) ? this.who.filter((k) => k !== key) : this.who.concat(key);
    },
    setSameSite(value) {
      this.sameSite = value;
      if (value) { this.ceremony = null; this.ceremonyName = ""; }
    },
    toggleHotelsTbd() {
      this.hotelsTbd = !this.hotelsTbd;
      if (this.hotelsTbd) this.hotels = [];
    },
    toggleTimesTbd() {
      this.timesTbd = !this.timesTbd;
      if (this.timesTbd) { this.ceremonyTime = "16:00"; this.endTime = "23:00"; }
    },
    removeHotel(i) { this.hotels.splice(i, 1); },
    clearPlace(kind) {
      const field = kind === "venue" ? "venue" : "ceremony";
      if (field === "venue") { this.venue = null; this.venueName = ""; }
      else { this.ceremony = null; this.ceremonyName = ""; }
      // "Change" reveals the same typeahead input. Wipe every trace of the previous
      // pick — the query text, the cached result list, an in-flight request, the
      // open/active flags — so the first keystroke of a new name runs a clean search
      // instead of racing a stale AbortController or reopening the old dropdown.
      this.resetField(field);
    },
    resetField(field) {
      this._ctl[field]?.abort();
      this._ctl[field] = null;
      this.query[field] = "";
      this.results[field] = [];
      this.active[field] = -1;
      this.open[field] = false;
    },

    /* ------------------------------------------------------------------ typeahead */
    kindFor(field) { return field === "hotel" ? "hotel" : field === "ceremony" ? "church" : "venue"; },
    search(field) {
      if (field === "venue") this.venueName = this.query.venue;
      if (field === "ceremony") this.ceremonyName = this.query.ceremony;
      const q = (this.query[field] || "").trim();
      this._ctl[field]?.abort();
      if (q.length < 2) { this.results[field] = []; this.open[field] = false; return; }
      this._ctl[field] = new AbortController();
      const params = new URLSearchParams({ q, kind: this.kindFor(field) });
      fetch(`${this.venuesUrl}?${params}`, { signal: this._ctl[field].signal })
        .then((r) => r.json())
        .then((d) => {
          this.results[field] = d.results || [];
          this.active[field] = this.results[field].length ? 0 : -1;
          this.open[field] = this.results[field].length > 0;
        })
        .catch(() => { /* superseded by a newer keystroke — leave state alone */ });
    },
    move(field, delta) {
      const list = this.results[field];
      if (!list.length) return;
      this.active[field] = (this.active[field] + delta + list.length) % list.length;
    },
    chooseActive(field) {
      if (this.active[field] >= 0) this.pick(field, this.results[field][this.active[field]]);
    },
    pick(field, place) {
      if (!place) return;
      if (field === "venue") { this.venue = place; this.venueName = place.name; }
      else if (field === "ceremony") { this.ceremony = place; this.ceremonyName = place.name; }
      else if (!this.hotels.some((h) => h.name === place.name)) {
        this.hotels.push(place);
        this.hotelsTbd = false;
      }
      this.query[field] = field === "hotel" ? "" : place.name;
      this.closeResults(field);
    },
    closeResults(field) { this.open[field] = false; this.active[field] = -1; },

    /* ----------------------------------------------------------------- submission */
    get groupsCsv() { return this.who.join(","); },
    get hotelsJson() {
      return JSON.stringify(this.hotels.map((h) => ({ venue_id: h.id || null, name: h.name })));
    },
    /* The review step's cards. Their labels repeat wedding.py:wedding_answers (the
     * confirmation page and email) — change one, change the other. */
    get reviewDay() {
      if (!this.date) return "—";
      return new Date(`${this.date}T12:00:00`).toLocaleDateString("en-US",
        { weekday: "long", month: "long", day: "numeric" });
    },
    get reviewDayNote() {
      const days = this.daysOut(this.date);
      if (days === null) return "";
      const year = this.date.slice(0, 4);
      if (days < 0) return year;
      const away = days === 0 ? "Today" : days === 1 ? "Tomorrow"
        : days < 60 ? `${days} days away` : `About ${Math.round(days / 30)} months away`;
      return `${year} · ${away}`;
    },
    get riderGroups() {
      const labels = { guests: "Guests riding the shuttle", party: "Wedding party", family: "Family & VIPs" };
      const groups = Object.keys(labels).filter((k) => this.who.includes(k))
        .map((k) => ({ key: k, label: labels[k], count: this.counts[k], couple: false }));
      if (this.who.includes("couple")) {
        groups.push({ key: "couple", label: "The two of you", count: 2, couple: true });
      }
      return groups;
    },
    get riderTotal() { return this.riderGroups.reduce((sum, g) => sum + g.count, 0); },
    onSubmit(e) {
      // Only the contact step posts. Enter in an earlier step's input must not check
      // (and paint) contact fields the visitor has not reached yet.
      if (this.stepName !== "contact") { e.preventDefault(); return; }
      const contact = this.$root.querySelectorAll("#wp-name, #wp-email, #wp-phone");
      if (!this.fv.check([...contact])) { e.preventDefault(); return; }
      this.track("contact", "completed");
      this.submitting = true;
      // The details are being sent — drop the local draft so returning to
      // /weddings/plan/ starts fresh rather than resurrecting a submitted wedding.
      this._submitted = true;
      this._clearPersist();
    },
  };
}
window.weddingPlanner = weddingPlanner;

/* --------------------------------------------------- hero service picker (2026-08-30)
 * Four cards; two of them swap the EXISTING booking widget in place rather than
 * navigating, so a visitor can still request a quote without leaving the hero.
 *
 * The cards are real links (see components/service_picker.html) — this only intercepts
 * the two that have somewhere in-page to go.
 */
const SERVICE_HEADINGS = {
  airport: "Your airport transfer",
  corporate: "Your corporate trip",
};

function servicePicker(opts = {}) {
  return {
    services: opts.services || {},
    mode: "picker",
    heading: "Get a quote",

    choose(slug) {
      this.mode = "form";
      this.heading = SERVICE_HEADINGS[slug] || "Get a quote";
      // $nextTick, not immediately: the widget is inside an x-show that has only just
      // flipped, and Tom Select measures a hidden control as zero-width.
      this.$nextTick(() => this.preselect(this.services[slug]));
    },

    /* Set the widget's occasion. Tom Select owns the rendered control, so a bare
     * select.value assignment would update the form but leave the visible item on
     * "Select an occasion". */
    preselect(pk) {
      const select = this.$refs.widget?.querySelector('select[name="service_type"]');
      if (!select) return;
      if (select.tomselect) select.tomselect.setValue(String(pk || ""), true);
      else select.value = String(pk || "");
    },

    reset() {
      this.mode = "picker";
      this.preselect("");
    },
  };
}
window.servicePicker = servicePicker;

/* ------------------------------------ public booking panel (Calendly Scheduling API)
 *
 * Our own two-pane booking UI: details on the left, availability on the right. It
 * books through /schedule/book/, which calls Calendly's API — Calendly still owns the
 * calendar, the invite email, reminders, reschedule and cancel.
 *
 * Calendly's own popup remains loaded as the fallback (window.openCalendlyPopup, in
 * public/_calendly.html). Losing our endpoints must not cost the booking path.
 */
function scheduleBooking(opts = {}) {
  return {
    slotsUrl: opts.slotsUrl || "",
    bookUrl: opts.bookUrl || "",
    days: 45,

    isOpen: false,
    phase: "idle", // idle | loading | ready | error | done
    view: "date",  // date | time — pick a day first, the way Calendly's own page does
    month: "",     // YYYY-MM currently shown
    selectedDay: "",  // local day key of the chosen date
    busy: false,
    offerPopup: false,
    notice: "",
    errors: {},

    slots: [],
    questions: [],
    answers: {},
    // sms_consent starts false and is never pre-ticked — see the panel template.
    form: { name: "", email: "", start_time: "", sms_consent: false },
    tz: "America/New_York",

    init() {
      /* A click that landed before Alpine finished booting still counts. app.js is a
         plain script but Alpine is deferred, so the CTA can fire open-scheduler with
         nothing listening yet — and the button would look simply broken. */
      if (window.__schedulerPending) this.$nextTick(() => this.openPanel());

      // Name / email / phone; the slot and Calendly's own questions stay in `errors`.
      this.fv = publicForm(this.$root);

      this.month = this.monthKey(new Date());

      /* The VISITOR's zone, not the company's. Everything on the All Pro Charter side
         stays America/New_York, but a grid rendered in Eastern to someone in Denver is
         a call they will miss by two hours. They can override it below. */
      try {
        this.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || this.tz;
      } catch (e) {
        /* Fall back to Eastern rather than guessing. */
      }
    },

    openPanel() {
      window.__schedulerPending = false;
      this.isOpen = true;
      document.body.style.overflow = "hidden";
      this.$nextTick(() => this.syncTimezonePicker());
      // "error" retries too: a visitor who hit a blip and came back deserves a fresh
      // attempt rather than the state that failed them.
      if (this.phase === "idle" || this.phase === "error") this.loadInitial();
    },

    closePanel() {
      this.isOpen = false;
      document.body.style.overflow = "";
    },

    /* ---- timezone -------------------------------------------------------- */

    /** Point the Tom Select at the detected zone, adding it if we don't list it. */
    syncTimezonePicker() {
      const select = this.$el.querySelector('select[name="timezone"]');
      if (!select) return;
      const ts = select.tomselect;
      const known = Array.from(select.options).some((o) => o.value === this.tz);
      if (!known && this.tz) {
        if (ts) ts.addOption({ value: this.tz, text: this.tz });
        else select.add(new Option(this.tz, this.tz));
      }
      if (ts) ts.setValue(this.tz, true);
      else select.value = this.tz;

      if (!select._schedBound) {
        select._schedBound = true;
        // Tom Select fires `change` on the original select it wraps.
        select.addEventListener("change", () => {
          this.tz = select.value || this.tz;
        });
      }
    },

    /** `date` formatted in the visitor's zone, falling back if the zone is unusable. */
    fmt(date, options) {
      try {
        return new Intl.DateTimeFormat("en-US", { timeZone: this.tz, ...options }).format(date);
      } catch (e) {
        return new Intl.DateTimeFormat("en-US", options).format(date);
      }
    },

    /** "EDT" / "PST" for a given moment — never a fixed string. */
    abbr(date) {
      try {
        const parts = new Intl.DateTimeFormat("en-US", {
          timeZone: this.tz,
          timeZoneName: "short",
        }).formatToParts(date);
        return (parts.find((p) => p.type === "timeZoneName") || {}).value || "";
      } catch (e) {
        return "";
      }
    },

    get tzAbbreviation() {
      const first = this.slots.length ? new Date(this.slots[0].start) : new Date();
      return this.abbr(first);
    },

    /* ---- slots ------------------------------------------------------------ */

    get dayGroups() {
      const groups = new Map();
      for (const slot of this.slots) {
        const when = new Date(slot.start);
        if (isNaN(when.getTime())) continue;
        /* Group AFTER converting to the visitor's zone. Grouping on the UTC date puts
           an 8pm Eastern slot under tomorrow's heading for anyone west of us. */
        const key = this.dayKey(when);
        if (!groups.has(key)) {
          groups.set(key, {
            key,
            label: this.fmt(when, { weekday: "long", month: "short", day: "numeric" }),
            abbr: this.abbr(when),
            slots: [],
          });
        }
        groups.get(key).slots.push({
          start: slot.start,
          held: !!slot.held,
          label: this.fmt(when, { hour: "numeric", minute: "2-digit" }),
        });
      }
      return Array.from(groups.values());
    },

    get slotCount() {
      return this.slots.length;
    },

    /* ---- the calendar --------------------------------------------------- */

    /** YYYY-MM for a Date, read in the VISITOR's zone — the month they see. */
    monthKey(date) {
      const parts = this.fmt(date, { year: "numeric", month: "2-digit" }).split("/");
      return parts.length === 2 ? `${parts[1]}-${parts[0]}` : "";
    },

    /** Stable local-day key, so a slot lands on the day the visitor would call it. */
    dayKey(date) {
      return this.fmt(date, { year: "numeric", month: "2-digit", day: "2-digit" });
    },

    get weekdayNames() {
      return ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    },

    get monthLabel() {
      const [y, m] = this.month.split("-").map(Number);
      if (!y) return "";
      return new Intl.DateTimeFormat("en-US", { month: "long", year: "numeric" }).format(
        new Date(y, m - 1, 1)
      );
    },

    /** Local days with at least one slot nobody else is holding. */
    get openDays() {
      const open = {};
      for (const group of this.dayGroups) {
        if (group.slots.some((s) => !s.held)) open[group.key] = group.slots;
      }
      return open;
    },

    /* Scoped to the month on screen. The fetched window is padded a day at each end so
       local days at the boundaries are complete, and those neighbours must not count
       towards "is there anything to click here". */
    get openDayCount() {
      return this.monthCells.filter((c) => c.day && c.open).length;
    },

    /* Leading blanks then one cell per day, so the 1st sits under its real weekday.
       `open` drives both the styling and the disabled state — the client works Monday
       to Thursday, and a calendar that let you click Friday would be lying. */
    get monthCells() {
      const [y, m] = this.month.split("-").map(Number);
      if (!y) return [];
      const first = new Date(y, m - 1, 1);
      const daysInMonth = new Date(y, m, 0).getDate();
      const cells = [];
      for (let i = 0; i < first.getDay(); i += 1) cells.push({ day: null });
      const open = this.openDays;
      for (let day = 1; day <= daysInMonth; day += 1) {
        const key = `${String(m).padStart(2, "0")}/${String(day).padStart(2, "0")}/${y}`;
        cells.push({
          day,
          key,
          open: !!open[key],
          label: new Intl.DateTimeFormat("en-US", {
            weekday: "long",
            month: "long",
            day: "numeric",
          }).format(new Date(y, m - 1, day)),
        });
      }
      return cells;
    },

    /** No arrowing back into months that are already over. */
    get canGoBack() {
      return this.month > this.monthKey(new Date());
    },

    stepMonth(delta) {
      const [y, m] = this.month.split("-").map(Number);
      const moved = new Date(y, m - 1 + delta, 1);
      this.month = `${moved.getFullYear()}-${String(moved.getMonth() + 1).padStart(2, "0")}`;
      this.selectedDay = "";
      this.view = "date";
    },

    shiftMonth(delta) {
      if (delta < 0 && !this.canGoBack) return;
      this.stepMonth(delta);
      // A month the visitor asked for by name is shown as-is, empty or not — skipping
      // past it would fight the arrow they just pressed.
      this.loadMonth();
    },

    chooseDay(cell) {
      if (!cell.open) return;
      this.selectedDay = cell.key;
      this.view = "time";
    },

    get selectedDaySlots() {
      const group = this.dayGroups.find((g) => g.key === this.selectedDay);
      return group ? group.slots : [];
    },

    get selectedDayLabel() {
      const group = this.dayGroups.find((g) => g.key === this.selectedDay);
      return group ? group.label : "";
    },

    /** YYYY-MM of the earliest day that has something bookable, from what we hold. */
    firstOpenMonth() {
      for (const group of this.dayGroups) {
        if (group.slots.some((s) => !s.held)) {
          // dayKey is en-US MM/DD/YYYY.
          return `${group.key.slice(6, 10)}-${group.key.slice(0, 2)}`;
        }
      }
      return "";
    },

    /* Opening fetches one rolling window rather than a calendar month, because the
       month to show is not known until we know where the availability is. Late in a
       month there is often nothing left in it, and opening onto a dead calendar reads
       as "they have no availability" rather than "look at next month" — but asking for
       this month, discovering it is spent and then asking for the next one cost a
       second round trip and several wasted seconds. One window answers both. */
    async loadInitial() {
      this.phase = "loading";
      try {
        const resp = await fetch(`${this.slotsUrl}?days=${this.days}`, {
          headers: { Accept: "application/json" },
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) return this.fallbackToPopup();
        this.slots = data.slots || [];
        this.questions = data.questions || [];
        this.phase = "ready";
        this.month = this.firstOpenMonth() || this.monthKey(new Date());
        this.$nextTick(() => {
          if (window.initFlatpickr) window.initFlatpickr(this.$el);
        });
      } catch (e) {
        this.fallbackToPopup();
      }
    },

    /** One calendar month, for the arrows. */
    async loadMonth() {
      this.phase = "loading";
      try {
        const resp = await fetch(`${this.slotsUrl}?month=${encodeURIComponent(this.month)}`, {
          headers: { Accept: "application/json" },
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) return this.fallbackToPopup();
        this.slots = data.slots || [];
        this.questions = data.questions || [];
        this.phase = "ready";
        // The question fields only exist now, so their pickers are initialised now.
        this.$nextTick(() => {
          if (window.initFlatpickr) window.initFlatpickr(this.$el);
        });
      } catch (e) {
        this.fallbackToPopup();
      }
    },

    /** Hand over to Calendly's own popup. Returns false if its script never loaded. */
    fallbackToPopup() {
      if (window.openCalendlyPopup && window.openCalendlyPopup()) {
        // Back to idle before closing, or reopening our panel later would find it
        // parked on whatever phase failed — a loading skeleton that never resolves.
        this.phase = "idle";
        this.closePanel();
        return true;
      }
      this.phase = "error";
      return false;
    },

    pick(slot) {
      if (slot.held) return;
      this.form.start_time = slot.start;
      this.errors = { ...this.errors, start_time: "" };
      const when = new Date(slot.start);
      this.notice = `${this.fmt(when, {
        weekday: "long",
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      })} ${this.abbr(when)}`;
    },

    /* ---- questions --------------------------------------------------------- */

    /* Built from the LIVE event type, never a copy of it: `position` is what Calendly
       matches answers on and the client can reorder his questions whenever he likes.
       A phone_number question is not shown — it is answered from the phone field we
       already validate, rather than asking for the same number twice (decision 1). */
    get visibleQuestions() {
      return (this.questions || [])
        .filter((q) => q.type !== "phone_number")
        .map((q) => ({
          position: q.position,
          label: q.name || "",
          required: !!q.required,
          /* Calendly has no date question type, so the intent has to be read off the
             wording. Getting it wrong costs a picker, not an answer — the field still
             submits whatever the visitor typed. */
          kind: q.type === "text" ? "text" : /date/i.test(q.name || "") ? "date" : "line",
        }));
    },

    /* ---- submit ------------------------------------------------------------ */

    // The <phone-input>'s value: E.164, or the text as typed when it can't be read.
    phone() {
      return this.$refs.phone ? this.$refs.phone.value : "";
    },

    contactFields() {
      return [this.$refs.name, this.$refs.email, this.$refs.phone];
    },

    /** What publicForm cannot see: the chosen slot and Calendly's own questions. */
    localErrors() {
      const found = {};
      if (!this.form.start_time) found.start_time = "Pick a time.";
      for (const q of this.visibleQuestions) {
        if (q.required && !String(this.answers[q.position] || "").trim()) {
          found["q" + q.position] = `${q.label} is required.`;
        }
      }
      return found;
    },

    async submit() {
      if (this.busy) return;
      this.offerPopup = false;
      // Both checks run, so every problem shows at once rather than one per press.
      const fieldsOk = this.fv.check(this.contactFields());
      const found = this.localErrors();
      if (!fieldsOk || Object.keys(found).length) {
        this.errors = found;
        return;
      }

      const phone = this.phone();
      this.errors = {};
      this.busy = true;
      const body = {
        name: this.form.name.trim(),
        email: this.form.email.trim(),
        phone,
        timezone: this.tz,
        start_time: this.form.start_time,
        // So a lost race hands back the month we are showing, not a rolling window.
        month: this.month,
      };
      if (this.form.sms_consent) body.sms_consent = "1";
      for (const q of this.questions) {
        body["q" + q.position] =
          q.type === "phone_number" ? phone : String(this.answers[q.position] || "");
      }

      try {
        const resp = await fetch(this.bookUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-CSRFToken": getCookie("csrftoken"),
            Accept: "application/json",
          },
          body: new URLSearchParams(body),
        });
        const data = await resp.json().catch(() => ({}));

        if (resp.ok && data.redirect) {
          this.phase = "done";
          window.location.href = data.redirect;
          return;
        }
        if (resp.status === 409) {
          /* The slot went — either to another of our visitors or to someone booking on
             calendly.com. The server sends a refreshed grid so this costs no round
             trip, and the selection is cleared so the next click is deliberate. */
          this.slots = data.slots && data.slots.length ? data.slots : this.slots;
          this.form.start_time = "";
          this.phase = "ready";
          // If that was the day's last slot, the day is gone — send them back to the
          // calendar rather than leaving them staring at an empty column.
          if (!this.selectedDaySlots.length) this.view = "date";
          this.notice = data.error || "That time just went — here are the next available.";
          return;
        }
        if (resp.status === 400 && data.errors) {
          this.errors = this.serverErrors(data.errors);
          return;
        }
        this.notice = data.error || "We couldn't complete that booking.";
        this.offerPopup = true;
      } catch (e) {
        this.notice = "Network error — please try again.";
        this.offerPopup = true;
      } finally {
        this.busy = false;
      }
    },

    /** Server error keys onto field keys; `questions` arrives as a list. Name, email
     *  and phone go under their fields through publicForm, the rest into `errors`. */
    serverErrors(errors) {
      const [name, email, phone] = this.contactFields();
      const fields = { name, email, phone };
      const mapped = {};
      const unplaced = [];
      for (const [key, value] of Object.entries(errors)) {
        const message = Array.isArray(value) ? value.join(" ") : value;
        if (!fields[key]) mapped[key] = message;
        else if (!this.fv.serverError(fields[key], message)) unplaced.push(message);
      }
      // No validation library, so no slot under those fields: say it in the footer.
      if (unplaced.length) this.notice = unplaced.join(" ");
      return mapped;
    },
  };
}
window.scheduleBooking = scheduleBooking;

/** Opened from the CTA on any public page — see templates/public/_call_cta.html.
 *  The flag covers the gap before deferred Alpine has bound its listener; the panel
 *  clears it as soon as it opens, whichever of the two got there first. */
function openScheduler() {
  window.__schedulerPending = true;
  window.dispatchEvent(new CustomEvent("open-scheduler"));
}
window.openScheduler = openScheduler;

/* ------------------------------------------- customer portal: Trips (mockup 2)
 * One GET form holds every filter. A change refetches the table alone (`?fragment=1`,
 * its first page of rows) and puts the filters in the address bar. "Show more" fetches the
 * next page only (`&page=N`) and appends its rows; the server leaves the heading off a
 * group that carries on from the page above, so a group never splits or repeats. The count
 * and the foot total are the whole filtered set's and stay as the first page drew them.
 * Ticked rows (id -> cents) survive "Show more" and clear when a filter changes; the box
 * in the header is ticked when every row on the page is. The date field is a flatpickr
 * range whose text comes back from the server ("Oct 1 – Nov 20, 2026"). */
/* `customer_required` answers a customer page's own requests with a 401 once the session
   has ended. Reload the whole page then, so sign-in brings the customer back to it, never to
   a fragment of it (and never a redirect followed into the sign-in page's HTML). */
const CUSTOMER_AJAX = { "X-Requested-With": "XMLHttpRequest" };
const customerSignedOut = (resp) => resp.status === 401 || resp.redirected;

/* Save "Your reference" on trips `ids` through `customers:set_reference`. Resolves with
   the answer once saved (with `rows`, it carries those trips' table rows redrawn). Rejects
   with "signed out" after reloading the page when the session has ended (or something
   other than the endpoint answered), and with "not saved" otherwise. */
async function saveCustomerReference(referenceUrl, ids, value, { rows = false } = {}) {
  const resp = await fetch(referenceUrl, {
    method: "POST",
    headers: {
      ...CUSTOMER_AJAX,
      Accept: "application/json",
      "Content-Type": "application/x-www-form-urlencoded",
      "X-CSRFToken": getCookie("csrftoken"),
    },
    body: new URLSearchParams({ ids: ids.join(","), value, ...(rows ? { rows: "1" } : {}) }),
  }).catch(() => null);
  const json = resp && !customerSignedOut(resp) ? await resp.json().catch(() => null) : null;
  if (resp && (customerSignedOut(resp) || (resp.ok && json === null))) {
    window.location.reload();
    throw new Error("signed out");
  }
  if (!resp || !resp.ok || !json.ok) throw new Error("not saved");
  return json;
}

function customerTrips({ url, referenceUrl }) {
  const isoDay = (iso) => {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(y, m - 1, d);
  };
  const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
  return {
    loading: false,
    picked: {},
    rows: 0,
    start: "",
    end: "",
    page: 1,
    _last: "",
    _shown: "",
    _seq: 0,
    _fp: null,

    init() {
      const form = this.$refs.form;
      this.start = form.elements.start.value;
      this.end = form.elements.end.value;
      this._last = this._shown = this._query();
      this._countRows();
      if (typeof window.flatpickr === "undefined") return;
      const text = this.$refs.range.value;
      this._fp = window.flatpickr(this.$refs.range, {
        ...FP_BASE,
        mode: "range",
        dateFormat: "M j, Y",
        locale: { rangeSeparator: " – " },
        defaultDate: [this.start, this.end].filter(Boolean).map(isoDay),
        onClose: (dates, str, fp) => {
          FP_BASE.onClose();
          if (!dates.length) return;
          const iso = (d) => fp.formatDate(d, "Y-m-d");
          this.setRange(iso(dates[0]), iso(dates[dates.length - 1]), { picked: true });
        },
      });
      this.$refs.range.value = text;
    },

    get count() {
      return Object.keys(this.picked).length;
    },
    get sum() {
      return money.format(Object.values(this.picked).reduce((a, b) => a + b, 0) / 100);
    },
    /* Every row on the page is ticked (the header box; some but not all draws it half). */
    get allPicked() {
      return this.rows > 0 && this.count === this.rows;
    },

    _query() {
      const params = new URLSearchParams(new FormData(this.$refs.form));
      for (const [key, value] of [...params]) if (!value) params.delete(key);
      return params.toString();
    },

    _countRows() {
      this.rows = this.$refs.table.querySelectorAll("input[data-pick]").length;
    },

    /* The table alone for `query`, at `page`. Resolves with its HTML, or with null when
       the session has ended (the page reloads) or a newer fetch has started since. */
    async _fetch(query, page, seq) {
      const params = [query, page > 1 ? `page=${page}` : "", "fragment=1"].filter(Boolean);
      const resp = await fetch(`${url}?${params.join("&")}`, {
        headers: { ...CUSTOMER_AJAX, Accept: "text/html" },
      });
      if (customerSignedOut(resp)) {
        window.location.reload();
        return null;
      }
      if (!resp.ok) throw new Error(resp.statusText);
      const html = await resp.text();
      return seq === this._seq ? html : null;
    },

    _failed(seq) {
      if (seq !== this._seq) return;
      Alpine.store("toast").push({ type: "danger", title: "Your trips didn't load. Try again." });
    },

    /* A filter changed (or `force`): draw the first page again and forget the ticks. */
    async refresh({ force = false } = {}) {
      const query = this._query();
      if (query === this._last && !force) return;
      this._last = query;
      this.picked = {};
      const seq = ++this._seq;
      this.loading = true;
      try {
        const html = await this._fetch(query, 1, seq);
        if (html === null) return;
        this.page = 1;
        this._shown = query;
        this.$refs.table.innerHTML = html;
        this._countRows();
        this.$refs.range.value = this.$refs.table.firstElementChild?.dataset.rangeText || "";
        history.replaceState(null, "", query ? `${url}?${query}` : url);
      } catch (e) {
        if (seq === this._seq) this._last = "";
        this._failed(seq);
      } finally {
        if (seq === this._seq) this.loading = false;
      }
    },

    /* Fetch the next page and append its rows to the table and to the stacked list. */
    async showMore() {
      if (this.loading) return;
      const seq = ++this._seq;
      this.loading = true;
      try {
        const html = await this._fetch(this._shown, this.page + 1, seq);
        if (html === null) return;
        const more = this._parse(html);
        for (const kind of ["table", "cards"]) {
          const from = more.querySelector(`[data-rows="${kind}"]`);
          const into = this.$refs.table.querySelector(`[data-rows="${kind}"]`);
          if (from && into) into.append(...from.children);
        }
        this.page += 1;
        this._countRows();
        if (!more.querySelector("[data-has-more]")) {
          this.$refs.table.querySelector("[data-more]")?.remove();
        }
      } catch (e) {
        this._failed(seq);
      } finally {
        if (seq === this._seq) this.loading = false;
      }
    },

    _parse(html) {
      const holder = document.createElement("template");
      holder.innerHTML = html;
      return holder.content;
    },

    /* Rows the server redrew (customers/_trips_more.html): each takes the place of the row
       or stacked item on the page for the same trip. */
    _swapRows(html) {
      this._parse(html).querySelectorAll("[data-trip]").forEach((fresh) => {
        const tag = fresh.tagName.toLowerCase();
        const stale = this.$refs.table.querySelector(`${tag}[data-trip="${fresh.dataset.trip}"]`);
        if (stale) stale.replaceWith(fresh);
      });
    },

    setRange(start, end, { picked = false } = {}) {
      const form = this.$refs.form;
      form.elements.start.value = this.start = start;
      form.elements.end.value = this.end = end;
      if (this._fp && !picked) {
        if (start) this._fp.setDate([isoDay(start), isoDay(end || start)], false);
        else this._fp.clear(false);
      }
      this.refresh();
    },

    clearFilters() {
      const form = this.$refs.form;
      form.elements.q.value = "";
      const passenger = form.elements.passenger;
      if (passenger) {
        if (passenger.tomselect) passenger.tomselect.setValue("", true);
        passenger.value = "";
      }
      this.setRange("", "");
    },

    pick(box) {
      if (box.checked) this.picked[box.dataset.pick] = Math.round(parseFloat(box.dataset.amount) * 100);
      else delete this.picked[box.dataset.pick];
    },

    pickAll(checked) {
      this.$refs.table.querySelectorAll("input[data-pick]").forEach((box) => {
        box.checked = checked;
        this.pick(box);
      });
    },

    setReference() {
      const ids = Object.keys(this.picked);
      if (ids.length) this._editReference(ids, "", "Set reference");
    },

    editReference(id, current) {
      this._editReference([String(id)], current || "", "Your reference");
    },

    /* The one editor for a ticked set or a single row. The value is typed into a field
       the modal draws; the current one is set on it afterwards, never put in the HTML. */
    _editReference(ids, current, title) {
      const modal = Alpine.store("modal");
      const many = ids.length > 1;
      modal.show({
        title,
        message: many ? `For the ${ids.length} trips you ticked. Leave it blank to clear it.` : "",
        html:
          '<label for="trip-reference" class="block text-[12.5px] font-semibold text-ink">A client, cost centre or PO for your expenses</label>' +
          '<input id="trip-reference" type="text" maxlength="120" autocomplete="off" class="field mt-1.5">',
        variant: "gold",
        confirmText: "Save",
        onConfirm: async () => {
          const value = document.getElementById("trip-reference")?.value || "";
          let saved;
          try {
            saved = await saveCustomerReference(referenceUrl, ids, value, { rows: true });
          } catch (e) {
            if (e.message !== "signed out") {
              Alpine.store("toast").push({ type: "danger", title: "Your reference didn't save. Try again." });
            }
            throw e;
          }
          Alpine.store("toast").push({ type: "success", title: many ? `Reference set on ${ids.length} trips.` : "Reference saved." });
          /* Grouped by reference, or searching (a reference matches the search), the
             trips may belong somewhere else now: draw the list again. Otherwise the rows
             change where they stand, however many pages are loaded. */
          const form = this.$refs.form;
          if (form.elements.group.value === "reference" || form.elements.q.value.trim()) {
            this.refresh({ force: true });
          } else {
            this._swapRows(saved.rows || "");
          }
        },
      });
      Alpine.nextTick(() => {
        const box = document.getElementById("trip-reference");
        if (!box) return;
        box.value = current;
        box.focus();
        box.onkeydown = (e) => {
          if (e.key !== "Enter") return;
          e.preventDefault();
          if (!modal.busy) modal.accept();
        };
      });
    },
  };
}
window.customerTrips = customerTrips;

/* ------------------------------------------- customer portal: Trip detail (mockup 3)
 * "Your reference" edited in place, through the same endpoint the Trips page uses, with
 * the Trips editor's behaviour: a failed save keeps what was typed and trying again needs
 * no retyping. The field saves each time it is left (blur, or Enter) while its text differs
 * from the last saved value, so after a failure the next blur sends it again (`change`
 * would not: it only fires when the text differs from what it was at focus). */
function customerReference({ url, id }) {
  return {
    saving: false,
    failed: false,
    saved: "",

    init() {
      this.saved = this.$refs.input.value.trim();
    },

    async save() {
      const value = this.$refs.input.value.trim();
      if (this.saving) return;
      if (value === this.saved) {
        this.failed = false;
        return;
      }
      this.saving = true;
      try {
        await saveCustomerReference(url, [String(id)], value);
        this.saved = this.$refs.input.value = value;
        this.failed = false;
        Alpine.store("toast").push({ type: "success", title: value ? "Reference saved." : "Reference cleared." });
      } catch (e) {
        if (e.message !== "signed out") {
          this.failed = true;
          Alpine.store("toast").push({ type: "danger", title: "Your reference didn't save. Try again." });
        }
      } finally {
        this.saving = false;
      }
    },
  };
}
window.customerReference = customerReference;

/* ------------------------------------------- customer portal: change and cancel requests
 * (mockups 6 and 7). The form lives in a <template> on the trip page (#ask-change,
 * #ask-cancel) and opens in the shared modal; Send posts it with fetch. On `{ok: true}` the
 * page reloads to show the pending state and the toast the server queued. A refusal is
 * written inside the dialog, which stays open with what was typed; a lapsed session reloads
 * the page, as the reference save does. `?ask=change` (Home's "Request a change") opens the
 * change dialog on load. */
function customerAsk() {
  return {
    init() {
      const params = new URLSearchParams(window.location.search);
      const kind = params.get("ask");
      if (!kind) return;
      params.delete("ask");
      const query = params.toString();
      history.replaceState(null, "", window.location.pathname + (query ? `?${query}` : ""));
      this.open(kind);
    },

    open(kind) {
      const tpl = document.getElementById(`ask-${kind}`);
      if (!tpl) return;
      const modal = Alpine.store("modal");
      const { url, title, confirm, cancel, variant } = tpl.dataset;
      modal.show({
        title,
        // The comment makes each opening a new value, so the modal draws a fresh form
        // rather than keeping the last one's ticks, text and error.
        html: `${tpl.innerHTML}<!-- ${Date.now()} -->`,
        variant,
        confirmText: confirm,
        cancelText: cancel,
        onConfirm: () => this._send(url),
      });
      Alpine.nextTick(() => {
        const form = document.getElementById("ask-form");
        if (!form) return;
        initTomSelects(form);
        form.onsubmit = (e) => {
          e.preventDefault();
          if (!modal.busy) modal.accept();
        };
        (form.querySelector("input[type=checkbox]") || document.getElementById("ask-body"))?.focus();
      });
    },

    async _send(url) {
      const form = document.getElementById("ask-form");
      const error = document.getElementById("ask-error");
      if (error) error.textContent = "";
      const resp = await fetch(url, {
        method: "POST",
        headers: { ...CUSTOMER_AJAX, Accept: "application/json", "X-CSRFToken": getCookie("csrftoken") },
        body: new FormData(form),
      }).catch(() => null);
      const json = resp && !customerSignedOut(resp) ? await resp.json().catch(() => null) : null;
      if (resp && (customerSignedOut(resp) || (resp.ok && json === null))) {
        window.location.reload();
        throw new Error("signed out");
      }
      if (json && json.ok) {
        window.location.reload();
        // Keep the spinner until the page has gone.
        return new Promise(() => {});
      }
      if (error) error.textContent = (json && json.error) || "Your request didn't send. Try again.";
      throw new Error("not sent");
    },
  };
}
window.customerAsk = customerAsk;

/* ------------------------------------------------------------ reports (spec 2026-12-02 §7)
 * rangePicker: the pickup-date control on a report page and on a dashboard card
 * (templates/reports/_range_picker.html). Its config is a json_script (ranges.picker_config):
 * the current range, each preset's dates today, and how Apply acts. A preset or two days
 * picked on the inline flatpickr calendar make a draft; nothing changes until Apply.
 *   mode "navigate": reopen this page with the new dates, keeping Show and sort, page 1.
 *   mode "post": send `preset` or `start` + `end` to `url`, then reload. */
function rangePicker(configId) {
  const config = JSON.parse(document.getElementById(configId).textContent);
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const thisYear = Number(config.today.slice(0, 4));
  const fresh = () => ({ preset: config.preset === "custom" ? "" : config.preset, start: config.start, end: config.end });
  return {
    open: false,
    busy: false,
    presets: config.presets,
    draft: fresh(),
    _fp: null,

    toggle() {
      if (this.open) return this.close(true);
      this.draft = fresh();
      this.open = true;
      this.$nextTick(() => {
        this._calendar();
        this._place();
      });
    },
    /* Keep the popover inside the window: a card's date button can sit at either edge of
       the grid, so shift the popover left or right by however much it would overflow. */
    _place() {
      const pop = this.$refs.pop;
      if (!pop) return;
      pop.style.left = "";
      const left = pop.offsetParent ? pop.offsetParent.getBoundingClientRect().left : 0;
      const edge = 16;
      const right = left + pop.offsetWidth;
      let shift = 0;
      if (right > window.innerWidth - edge) shift = window.innerWidth - edge - right;
      if (left + shift < edge) shift = edge - left;
      if (shift) pop.style.left = `${shift}px`;
    },
    close(refocus = false) {
      if (!this.open) return;
      this.open = false;
      if (refocus) this.$refs.button.focus();
    },
    _calendar() {
      const dates = [this.draft.start, this.draft.end];
      if (this._fp) {
        this._fp.setDate(dates, false);
        this._fp.jumpToDate(this.draft.start);
        return;
      }
      if (typeof window.flatpickr === "undefined") return;
      this._fp = window.flatpickr(this.$refs.cal, {
        ...FP_BASE,
        inline: true,
        mode: "range",
        dateFormat: "Y-m-d",
        defaultDate: dates,
        onChange: (picked, str, fp) => {
          const iso = (d) => fp.formatDate(d, "Y-m-d");
          this.draft = {
            preset: "",
            start: picked[0] ? iso(picked[0]) : "",
            end: picked[1] ? iso(picked[1]) : "",
          };
        },
      });
    },
    pickPreset(p) {
      this.draft = { preset: p.id, start: p.start, end: p.end };
      if (this._fp) {
        this._fp.setDate([p.start, p.end], false);
        this._fp.jumpToDate(p.start);
      }
    },
    /* "Dec 2", with the year only when it isn't this year. */
    shortDate(iso) {
      if (!iso) return "";
      const [y, m, d] = iso.split("-").map(Number);
      return `${MONTHS[m - 1]} ${d}` + (y === thisYear ? "" : `, ${y}`);
    },
    _fields() {
      return this.draft.preset ? { preset: this.draft.preset } : { start: this.draft.start, end: this.draft.end };
    },
    async apply() {
      if (!this.draft.end) return;
      if (config.mode === "post") return this._post();
      const params = new URLSearchParams(window.location.search);
      ["preset", "start", "end", "page"].forEach((k) => params.delete(k));
      Object.entries(this._fields()).forEach(([k, v]) => params.set(k, v));
      window.location.href = `${window.location.pathname}?${params}`;
    },
    async _post() {
      this.busy = true;
      try {
        const resp = await fetch(config.url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body: new URLSearchParams(this._fields()),
        });
        if (!resp.ok) throw new Error(resp.statusText);
        window.location.reload();
      } catch (e) {
        this.busy = false;
        Alpine.store("toast").push({ type: "danger", title: "Could not change the dates" });
      }
    },
  };
}
window.rangePicker = rangePicker;

/* reportDetail: the report page (templates/reports/report.html). A row on the table opens a
 * side panel with every column of that row, read from the page's json_script ("report-rows",
 * one entry per row on this page, in table order). Esc and the backdrop close it, and focus
 * goes back to the row. Also holds "Copy link", which copies the page's URL state, and
 * Export, which fetches the file so the button can show it working and a failure toasts
 * (the links keep their hrefs, so without JS they still download). */
function reportDetail() {
  return {
    rows: [],
    current: null,
    _opener: null,
    exporting: false,

    init() {
      const el = document.getElementById("report-rows");
      this.rows = el ? JSON.parse(el.textContent) : [];
    },
    openRow(i) {
      this.current = this.rows[i] || null;
      this._opener = document.activeElement;
      this.$nextTick(() => this.$refs.close && this.$refs.close.focus());
    },
    close() {
      if (!this.current) return;
      this.current = null;
      if (this._opener && this._opener.focus) this._opener.focus();
    },
    _first() {
      const cell = this.current && this.current.cells[0];
      return (cell ? cell.value : "").split(" · ");
    },
    get title() {
      return this._first()[0];
    },
    get subtitle() {
      return this._first().slice(1).join(" · ");
    },
    /* Every column, empty ones included (the panel shows those as "None"). */
    get cells() {
      return this.current ? this.current.cells : [];
    },
    get toneClass() {
      const tone = this.current && this.current.tone;
      if (tone === "danger") return "chip-danger";
      if (tone === "warn") return "chip-warn";
      return "bg-surface2 text-muted";
    },
    async copyLink(link) {
      const absolute = new URL(link, window.location.origin).href;
      try {
        await navigator.clipboard.writeText(absolute);
        Alpine.store("toast").push({
          type: "success",
          title: "Link copied",
          message: "It opens this report with the same dates, filters and sort.",
        });
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: "Could not copy the link" });
      }
    },
    async exportFile(url) {
      if (this.exporting) return;
      this.exporting = true;
      try {
        const resp = await fetch(url, { credentials: "same-origin" });
        if (!resp.ok) throw new Error(`The server answered ${resp.status}`);
        const blob = await resp.blob();
        const href = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = href;
        a.download = exportFilename(resp.headers.get("Content-Disposition")) || "report";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(href), 0);
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: "Could not export the report", message: "Try again in a moment." });
      } finally {
        this.exporting = false;
      }
    },
  };
}
window.reportDetail = reportDetail;

/* The file name from a Content-Disposition header: the RFC 5987 `filename*` when present
 * (Django sends it for non-ASCII names), else the quoted or bare `filename`. */
function exportFilename(header) {
  if (!header) return "";
  const star = /filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/.exec(header);
  if (star) {
    try { return decodeURIComponent(star[1].trim()); } catch (e) { /* fall through */ }
  }
  const plain = /filename\s*=\s*"([^"]*)"|filename\s*=\s*([^;]+)/.exec(header);
  return plain ? (plain[1] || plain[2] || "").trim() : "";
}

/* reportsDashboard: the Reports home (templates/reports/dashboard.html). Cards render on the
 * server; this holds edit mode over the layout from the page's json_script
 * (dashboard_config: layout [{key, size}] in order, the "Add a card" catalog, the save URL).
 * Move, resize and remove change a draft; a card's place and width are CSS order and --span,
 * so the server markup stays put. Done saves the whole layout and reloads; Cancel drops it.
 * A card added from the picker shows a placeholder until Done. */
function reportsDashboard(configId) {
  const config = JSON.parse(document.getElementById(configId).textContent);
  const SPANS = { S: 3, M: 4, L: 6, XL: 12 };
  const reports = {};
  config.catalog.forEach((g) => g.reports.forEach((r) => { reports[r.key] = r; }));
  const rendered = new Set(config.layout.map((c) => c.key));
  const saved = () => config.layout.map((c) => ({ ...c }));
  return {
    editing: false,
    busy: false,
    layout: saved(),
    sizes: [
      { code: "S", name: "small" },
      { code: "M", name: "medium" },
      { code: "L", name: "large" },
      { code: "XL", name: "full width" },
    ],

    init() {
      this._onAdd = (e) => this.add(e.detail);
      window.addEventListener("reports-add-card", this._onAdd);
    },
    destroy() {
      window.removeEventListener("reports-add-card", this._onAdd);
    },
    index(key) {
      return this.layout.findIndex((c) => c.key === key);
    },
    has(key) {
      return this.index(key) >= 0;
    },
    sizeOf(key) {
      const card = this.layout.find((c) => c.key === key);
      return card ? card.size : "L";
    },
    largeOf(key) {
      return ["L", "XL"].includes(this.sizeOf(key));
    },
    place(key) {
      return { "--span": SPANS[this.sizeOf(key)], order: this.index(key) };
    },
    titleOf(key) {
      return (reports[key] || {}).title || key;
    },
    questionOf(key) {
      return (reports[key] || {}).question || "";
    },
    /* Cards added in this edit that the server hasn't drawn yet. */
    pending() {
      return this.layout.filter((c) => !rendered.has(c.key));
    },
    startEdit() {
      this.editing = true;
    },
    cancel() {
      this.layout = saved();
      this.editing = false;
    },
    move(key, step) {
      const i = this.index(key);
      const j = i + step;
      if (i < 0 || j < 0 || j >= this.layout.length) return;
      const next = this.layout.slice();
      [next[i], next[j]] = [next[j], next[i]];
      this.layout = next;
    },
    resize(key, size) {
      this.layout = this.layout.map((c) => (c.key === key ? { ...c, size } : c));
    },
    remove(key) {
      this.layout = this.layout.filter((c) => c.key !== key);
    },
    add(key) {
      if (!reports[key]) return;
      if (!this.has(key)) this.layout = [...this.layout, { key, size: "L" }];
      this.editing = true;
      Alpine.store("modal").close();
    },
    /* The picker: every report this admin may see, grouped; its Add buttons fire
       "reports-add-card" because the modal's html sits outside this component. */
    openCatalog() {
      const item = (r) => {
        const action = this.has(r.key)
          ? '<button type="button" disabled class="shrink-0 min-h-9 px-3 rounded-lg text-[12.5px] font-medium text-muted">On dashboard</button>'
          : `<button type="button" data-add-card="${escapeHtml(r.key)}" onclick="window.dispatchEvent(new CustomEvent('reports-add-card', { detail: this.dataset.addCard }))" class="shrink-0 min-h-9 px-3.5 rounded-lg ring-1 ring-line bg-surface text-[13px] font-medium text-ink hover:bg-surface2 focus-gold">Add</button>`;
        return `<div class="flex items-center gap-3 py-2.5 border-t border-line">
            <div class="flex-1 min-w-0"><div class="text-[13.5px] font-semibold text-ink">${escapeHtml(r.title)}</div>
            <div class="text-[12.5px] text-muted">${escapeHtml(r.question)}</div></div>${action}</div>`;
      };
      const html = config.catalog
        .map((g) => `<div class="mt-3 text-left"><div class="pb-1.5 text-[11px] font-semibold uppercase tracking-wide text-muted">${escapeHtml(g.group)}</div>${g.reports.map(item).join("")}</div>`)
        .join("");
      Alpine.store("modal").show({
        title: "Add a card",
        message: "Every report has a card. New reports show up here when they're added.",
        html,
        variant: "gold",
        confirmText: "Close",
        showCancel: false,
      });
    },
    async save() {
      this.busy = true;
      try {
        const resp = await fetch(config.layout_url, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
          body: JSON.stringify(this.layout),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) throw new Error(data.error || "");
        window.location.reload();
      } catch (e) {
        this.busy = false;
        Alpine.store("toast").push({ type: "danger", title: "Could not save the dashboard", message: e.message });
      }
    },
  };
}
window.reportsDashboard = reportsDashboard;

/* reportDashboardToggle: "Add to dashboard" / "On the dashboard" on a report page. Reads its
 * URL and state from data-url and data-on; the label changes in place, no reload. */
function reportDashboardToggle() {
  return {
    on: false,
    busy: false,
    url: "",
    init() {
      this.on = this.$el.dataset.on === "true";
      this.url = this.$el.dataset.url;
    },
    /* Adding is instant; removing takes the card off every admin's dashboard, so ask. */
    toggle() {
      if (!this.on) return this.send();
      Alpine.store("modal").confirm({
        title: "Remove from the dashboard?",
        message: "Remove this card from the dashboard for every admin?",
        variant: "danger",
        confirmText: "Remove",
        onConfirm: () => this.send(),
      });
    },
    async send() {
      this.busy = true;
      try {
        const resp = await fetch(this.url, {
          method: "POST",
          headers: { "X-CSRFToken": getCookie("csrftoken"), Accept: "application/json" },
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) throw new Error(data.error || "");
        this.on = data.on_dashboard;
      } catch (e) {
        Alpine.store("toast").push({ type: "danger", title: "Could not change the dashboard", message: e.message });
      } finally {
        this.busy = false;
      }
    },
  };
}
window.reportDashboardToggle = reportDashboardToggle;
