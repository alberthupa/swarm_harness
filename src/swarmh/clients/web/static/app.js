// Swarm Harness web cockpit (M11-T2, arch §14 / §18.4, ADR 0021).
//
// A sibling of the cockpit TUI over the same API: it sends the same JSON-RPC messages to the
// same gateway, over a loopback WebSocket instead of the Unix socket. It holds no authority:
// the panels are swarmhd's projections as of the last snapshot, the event log is the event
// stream, and every action is an envelope submitted through `command.submit` (the command bus
// decides). The primitive list comes from `registry.describe`; nothing here hard-codes a
// command list.
//
// Layout: every opened run is a tab; inside a run the projections are split into views
// (overview, results, control plane, blackboard, events, agents, commands). All views read the
// same snapshot, so the replay scrubber moves every one of them to the same point of the log.
//
// Data from swarmhd is only ever inserted as text nodes, never as markup.
"use strict";

(() => {
  const EVENT_LIMIT = 5000; // events kept in the tab (the newest ones)
  const EVENT_PAGE = 1000; // the gateway's read page
  const EVENT_RENDER = 300; // rows drawn at once in the events view
  const SNAPSHOT_MIN_MS = 250; // coalesce: at most one snapshot per frame window
  const RUNS_POLL_MS = 10000;
  const RPC_TIMEOUT_MS = 30000;
  const TOAST_MS = 7000;
  const TOKEN_KEY = "swarm.token";
  const OPEN_KEY = "swarm.openRuns";
  const FEED_ONLY = new Set(["agent.heartbeat", "internal.signal.recorded"]);
  const TABS = ["overview", "results", "control", "blackboard", "events", "agents", "commands"];
  // The primitives behind the page's own buttons, passed on as data exactly like the CLI's and
  // the TUI's shortcuts: approve / deny, the `swarmh new` + `swarmh start` sequence, and the
  // run's lifecycle. Everything else goes through the registry-driven palette.
  const GRANT = "approval.grant";
  const DENY = "approval.deny";
  const CREATE = "run.create";
  const OBJECTIVE_PROPOSE = "objective.propose";
  const OBJECTIVE_APPROVE = "objective.approve";
  const CONFIG_PROPOSE = "config.propose";
  const CONFIG_APPROVE = "config.approve";
  const TERMINATE = "run.terminate";
  const PAUSE = "run.pause";
  const RESUME = "run.resume";
  const CHECKPOINT = "evaluation.checkpoint";
  const PLAN_DEBOUNCE_MS = 350;

  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  };

  // -- JSON-RPC over WebSocket -------------------------------------------------------------

  class Rpc {
    constructor(onEvent, onState) {
      this.onEvent = onEvent;
      this.onState = onState;
      this.ws = null;
      this.nextId = 1;
      this.pending = new Map();
    }

    open() {
      return new Promise((resolve, reject) => {
        const ws = new WebSocket(`ws://${location.host}/rpc`);
        this.ws = ws;
        ws.onopen = () => { this.onState("open"); resolve(); };
        ws.onerror = () => reject(new Error("WebSocket error"));
        ws.onclose = () => {
          for (const { reject: fail, timer } of this.pending.values()) {
            clearTimeout(timer);
            fail(new Error("connection closed"));
          }
          this.pending.clear();
          this.onState("closed");
        };
        ws.onmessage = (msg) => this.route(JSON.parse(msg.data));
      });
    }

    get ready() {
      return Boolean(this.ws) && this.ws.readyState === WebSocket.OPEN;
    }

    route(message) {
      if (message.id !== undefined && message.id !== null && message.method === undefined) {
        const waiter = this.pending.get(message.id);
        if (!waiter) return;
        this.pending.delete(message.id);
        clearTimeout(waiter.timer);
        if (message.error) waiter.reject(Object.assign(new Error(message.error.message), message.error));
        else waiter.resolve(message.result);
        return;
      }
      if (message.method === "events.event") this.onEvent(message.params);
    }

    call(method, params = {}, timeoutMs = RPC_TIMEOUT_MS) {
      return new Promise((resolve, reject) => {
        if (!this.ready) {
          reject(new Error("not connected"));
          return;
        }
        const id = this.nextId++;
        const timer = setTimeout(() => {
          if (!this.pending.delete(id)) return;
          reject(new Error(`timeout waiting for '${method}'`));
        }, timeoutMs);
        this.pending.set(id, { resolve, reject, timer });
        this.ws.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
      });
    }
  }

  // -- state (a disposable local view, never an authority) ----------------------------------

  const view = {
    token: null,
    registry: new Map(), // primitive name -> spec (public only)
    runs: [], // the last `runs.list`
    openRuns: [], // run ids shown as tabs
    runId: null,
    screen: "launch", // "launch" (define a run) or "run" (the attached run)
    launchFor: null, // an existing draft run the launch form will start, or null for a new run
    choices: null, // what this swarmhd can launch (plugins, harnesses), from `run.plan`
    tab: "overview",
    subId: null,
    attachGen: 0,
    projections: {},
    snapshotSeq: 0,
    lastSeq: 0,
    stale: false,
    scrubSeq: null,
    timeline: [], // one marker per event: {seq, type, ...}
    events: [], // ascending by seq
    eventRows: new Map(), // seq -> row node (kept so an opened row stays open)
    eventShown: EVENT_RENDER,
    folds: new Map(), // fold key -> open? (what the user toggled)
    sigs: new Map(), // panel id -> signature of what it last drew
    backoff: 500,
  };

  const rpc = new Rpc(onEvent, onConnState);

  function setConn(text, kind) {
    const pill = $("conn");
    pill.textContent = text;
    pill.className = `pill pill-${kind}`;
  }

  let reconnectTimer = null;
  function scheduleReconnect() {
    if (!view.token || reconnectTimer !== null) return;
    setConn("reconnecting…", "wait");
    const delay = view.backoff;
    view.backoff = Math.min(view.backoff * 2, 8000);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delay);
  }

  function showConnecting(title, detail) {
    if (!$("app").hidden) return;
    $("login").hidden = true;
    $("connecting-title").textContent = title;
    $("connecting-detail").textContent = detail;
    $("connecting").hidden = false;
  }

  function onConnState(state) {
    if (state === "open") {
      setConn("connected", "on");
      view.backoff = 500;
      return;
    }
    view.subId = null;
    if (!view.token) {
      setConn("disconnected", "off");
      return;
    }
    showConnecting("Reconnecting to swarmhd…", "Waiting for the local daemon to come back online.");
    scheduleReconnect();
  }

  let toastTimer = null;
  function toast(text, kind = "info") {
    const box = $("toast");
    box.textContent = text;
    box.className = `toast toast-${kind}`;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, TOAST_MS);
  }

  function showError(err) {
    const text = `error: ${err.message || err}${err.data ? `\n${JSON.stringify(err.data)}` : ""}`;
    $("reply").textContent = text;
    toast(text, "bad");
  }

  // -- connect / authenticate ----------------------------------------------------------------

  function fromFragment() {
    const params = new URLSearchParams(location.hash.replace(/^#/, ""));
    return { token: params.get("token"), run: params.get("run"), tab: params.get("tab") };
  }

  // The address bar names the run and the view (so a reload or a shared link lands on the same
  // place) and never the token: the secret stays in this tab's session storage only.
  function syncLocation() {
    const params = new URLSearchParams();
    const onRun = view.runId && view.screen === "run";
    if (onRun) params.set("run", view.runId);
    if (onRun && view.tab !== "overview") params.set("tab", view.tab);
    const hash = params.toString();
    history.replaceState(null, "", location.pathname + location.search + (hash ? `#${hash}` : ""));
  }

  async function connect() {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    showConnecting("Connecting to swarmhd…", "Opening WebSocket connection…");
    try {
      await rpc.open();
      showConnecting("Connecting to swarmhd…", "Authenticating and loading run state…");
      const hello = await rpc.call("session.hello", { token: view.token });
      $("actor").textContent = `${hello.actor.kind}:${hello.actor.id} · protocol v${hello.protocol_version}`;
      sessionStorage.setItem(TOKEN_KEY, view.token);
      $("login").hidden = true;
      $("connecting").hidden = true;
      $("app").hidden = false;
      $("rsi-toggle").hidden = false;
      $("front-toggle").hidden = false;
      await loadRegistry();
      await refreshRuns();
      loadChoices().catch(() => {});
      if (view.runId) await attach(view.runId, { resume: view.lastSeq > 0 });
      else openLaunch();
    } catch (err) {
      if (err && err.code === -32001) {
        view.token = null;
        sessionStorage.removeItem(TOKEN_KEY);
        showLogin(err.message);
        if (rpc.ws) rpc.ws.close();
        return;
      }
      const msg = (err && err.message) || String(err || "connection failed");
      showConnecting("Reconnecting to swarmhd…", `${msg}. Retrying automatically…`);
      if (rpc.ws && (rpc.ws.readyState === WebSocket.OPEN || rpc.ws.readyState === WebSocket.CONNECTING)) {
        rpc.ws.close();
      } else {
        scheduleReconnect();
      }
    }
  }

  function showLogin(error = "") {
    $("app").hidden = true;
    $("connecting").hidden = true;
    $("login").hidden = false;
    $("login-error").textContent = error;
  }

  // -- small rendering helpers ----------------------------------------------------------------

  const proj = (name) => {
    const v = view.projections ? view.projections[name] : null;
    return v && typeof v === "object" ? v : {};
  };
  const list = (v) => (Array.isArray(v) ? v : v && typeof v === "object" ? Object.values(v) : []);
  const dict = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : {});
  const has = (v) => v !== null && v !== undefined && v !== "";
  // "kind:id", without repeating a kind the id already starts with (policy ids do).
  const who = (a) => {
    if (!a || typeof a !== "object") return "";
    return String(a.id).startsWith(`${a.kind}:`) ? String(a.id) : `${a.kind}:${a.id}`;
  };
  const compact = (v) => (typeof v === "string" ? v : JSON.stringify(v));
  const isLive = () => view.scrubSeq === null;

  function clock(ts) {
    if (!ts) return "";
    const d = new Date(ts);
    return Number.isNaN(d.getTime()) ? String(ts) : d.toLocaleTimeString([], { hour12: false });
  }

  const TONES = {
    running: "on", active: "on", working: "on", busy: "on", healthy: "on", accepted: "on",
    selected: "on", approved: "on", pass: "on", complete: "on", completed: "on",
    open: "info", published: "info", idle: "info", info: "info",
    paused: "wait", awaiting_approval: "wait", starting: "wait", finalizing: "wait",
    warning: "wait", degraded: "wait", stalled: "wait", pending: "wait", budget_exhausted: "wait",
    waiting: "wait", incomplete: "wait", partial: "wait",
    aborted: "off", rejected: "off", failed: "off", fail: "off", dead: "off", unhealthy: "off",
    error: "off", critical: "off", withdrawn: "off", refuted: "off",
    terminated: "dim", exited: "dim", draft: "dim", created: "dim", superseded: "dim",
    unchecked: "dim", cancelled: "dim",
  };
  const pill = (text, tone) =>
    el("span", { class: `pill pill-${tone || TONES[String(text)] || "dim"}` }, String(text));
  const chip = (label, value) =>
    el("span", { class: "chip" }, el("span", { class: "chip-k" }, label), String(value ?? "—"));
  const empty = (text) => el("p", { class: "muted empty" }, text);

  // A stable colour class per author, so one agent reads the same everywhere.
  function authorTag(id, kind) {
    const name = String(id ?? "?");
    let h = 0;
    for (const ch of name) h = (h * 31 + ch.codePointAt(0)) % 9973;
    return el("span", { class: `author au-${h % 8}`, title: kind ? `${kind}:${name}` : name }, name);
  }

  function table(columns, rows, cls = "") {
    const t = el("table", { class: `tbl ${cls}` }, el("tr", {}, columns.map((c) => el("th", {}, c))));
    for (const row of rows) t.append(el("tr", {}, row.map((c) => el("td", {}, c))));
    return t;
  }

  function kv(pairs) {
    const dl = el("dl", { class: "kv" });
    for (const [k, v] of pairs) if (has(v)) dl.append(el("dt", {}, k), el("dd", {}, v));
    return dl;
  }

  // A sequence number that jumps the replay scrubber to that point of the log.
  function seqLink(seq, label) {
    if (!has(seq)) return "—";
    return el("button", {
      type: "button", class: "seq-link", title: `show the run as of seq ${seq}`,
      onclick: (e) => { e.preventDefault(); e.stopPropagation(); scrubToSeq(Number(seq)).catch(showError); },
    }, label ?? `#${seq}`);
  }

  function copyButton(getText, label = "copy") {
    const b = el("button", { type: "button", class: "mini" }, label);
    b.addEventListener("click", async (e) => {
      e.preventDefault();
      try {
        await navigator.clipboard.writeText(getText());
        b.textContent = "copied";
      } catch {
        b.textContent = "copy failed";
      }
      setTimeout(() => { b.textContent = label; }, 1200);
    });
    return b;
  }

  const cli = (command) => el("div", { class: "cli" }, el("code", {}, command), copyButton(() => command));

  // A foldable block. The body is built on first open; what the user opened or closed is kept
  // per run, so a live refresh never folds a block back under the reader.
  function fold(key, summary, build, open = false) {
    const d = el("details", { class: "fold" }, el("summary", {}, summary));
    let built = false;
    const fill = () => {
      if (built) return;
      built = true;
      d.append(el("div", { class: "fold-body" }, build()));
    };
    if (view.folds.has(key) ? view.folds.get(key) : open) {
      d.open = true;
      fill();
    }
    d.addEventListener("toggle", () => {
      if (d.open) fill();
      view.folds.set(key, d.open);
    });
    return d;
  }

  // Any JSON value as a foldable tree (objects and arrays fold; strings keep their newlines).
  function jsonTree(value, key = null, openDepth = 1) {
    const label = key === null ? [] : [el("span", { class: "jk" }, key), ": "];
    if (value === null || typeof value !== "object") {
      const kind = value === null ? "null" : typeof value;
      return el("div", { class: "jrow" }, label, el("span", { class: `jv jv-${kind}` }, String(value)));
    }
    const isArr = Array.isArray(value);
    const entries = isArr ? value.map((v, i) => [String(i), v]) : Object.entries(value);
    if (!entries.length) return el("div", { class: "jrow" }, label, el("span", { class: "muted" }, isArr ? "[]" : "{}"));
    const d = el("details", { class: "jnode" },
      el("summary", {}, label, el("span", { class: "muted" }, isArr ? `[${entries.length}]` : `{${entries.length}}`)));
    let built = false;
    const fill = () => {
      if (built) return;
      built = true;
      d.append(el("div", { class: "jkids" }, entries.map(([k, v]) => jsonTree(v, k, openDepth - 1))));
    };
    if (openDepth > 0) {
      d.open = true;
      fill();
    }
    d.addEventListener("toggle", () => { if (d.open) fill(); });
    return d;
  }

  const jsonBlock = (value, openDepth = 1) =>
    el("div", { class: "json" }, jsonTree(value, null, openDepth),
      copyButton(() => JSON.stringify(value, null, 2), "copy JSON"));

  // Draw a panel only when what it shows has changed: a live refresh then leaves untouched
  // panels (their scroll position, selection and open folds) alone.
  function paint(id, deps, build) {
    const sig = JSON.stringify(deps);
    if (view.sigs.get(id) === sig) return;
    view.sigs.set(id, sig);
    $(id).replaceChildren(...[build()].flat(Infinity).filter((n) => n !== null && n !== undefined && n !== false));
  }

  const sansSeq = (projection) => {
    const { at_seq: _seq, ...rest } = dict(projection);
    return rest;
  };

  // -- registry-driven palette ----------------------------------------------------------------

  async function loadRegistry() {
    const schema = await rpc.call("registry.describe");
    view.registry.clear();
    const options = $("prims");
    options.replaceChildren();
    for (const spec of schema.primitives) {
      if (spec.internal_only) continue;
      view.registry.set(spec.name, spec);
      options.append(el("option", { value: spec.name }, spec.description || ""));
    }
    renderRegistry();
  }

  // The registry as a browsable list, grouped by namespace; picking one fills the palette.
  function renderRegistry() {
    const groups = new Map();
    for (const spec of view.registry.values()) {
      const ns = spec.name.split(".")[0];
      if (!groups.has(ns)) groups.set(ns, []);
      groups.get(ns).push(spec);
    }
    $("registry").replaceChildren(...[...groups.keys()].sort().map((ns) =>
      el("div", { class: "reg-group" }, el("span", { class: "reg-ns" }, ns),
        groups.get(ns).map((spec) => el("button", {
          type: "button", class: "mini", title: spec.description || "",
          onclick: () => loadIntoPalette(spec.name, {}),
        }, spec.name)))));
  }

  function renderParamForm() {
    const spec = view.registry.get($("prim").value.trim());
    const box = $("params");
    box.replaceChildren();
    $("prim-desc").textContent = spec ? spec.description : "";
    if (!spec) return;
    for (const p of spec.params) {
      const id = `p_${p.name}`;
      let input;
      if (p.enum) {
        input = el("select", { id }, el("option", { value: "" }, "—"));
        for (const v of p.enum) input.append(el("option", { value: v }, v));
      } else if (p.type === "boolean") {
        input = el("select", { id }, el("option", { value: "" }, "—"),
          el("option", { value: "true" }, "true"), el("option", { value: "false" }, "false"));
      } else if (p.type === "object" || p.type === "array") {
        input = el("textarea", { id, rows: "2", placeholder: `${p.type} (JSON)` });
      } else {
        input = el("input", { id, placeholder: p.type });
      }
      if (p.description) input.title = p.description;
      box.append(el("div", { class: "param" },
        el("label", { for: id, class: p.required ? "req" : "" }, p.name), input));
    }
  }

  // Put a primitive and its parameters (as the run suggested them: a diagnostic's hint, a
  // policy action) into the palette for the human to review and submit.
  function loadIntoPalette(name, params) {
    setTab("commands");
    $("prim").value = name;
    renderParamForm();
    for (const [k, v] of Object.entries(dict(params))) {
      const input = $(`p_${k}`);
      if (input) input.value = typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
    }
    $("prim").scrollIntoView({ block: "center" });
  }

  function paletteEnvelope() {
    const name = $("prim").value.trim();
    const spec = view.registry.get(name);
    if (!spec) throw new Error(`unknown primitive '${name}'`);
    const params = {};
    for (const p of spec.params) {
      const raw = $(`p_${p.name}`).value.trim();
      if (raw === "") continue;
      if (p.type === "integer" || p.type === "number") params[p.name] = Number(raw);
      else if (p.type === "boolean") params[p.name] = raw === "true";
      else if (p.type === "object" || p.type === "array") params[p.name] = JSON.parse(raw);
      else params[p.name] = raw;
    }
    const env = envelope(name, params, $("mode").value);
    const just = $("justification").value.trim();
    if (just) env.justification = just;
    return env;
  }

  function envelope(primitive, params, mode = "command", runId = view.runId) {
    const token = crypto.getRandomValues(new Uint32Array(3)).join("").slice(0, 20);
    // The actor is never sent: swarmhd binds it from the authenticated session (arch §8.1).
    return { envelope_id: `env_${token}`, command_id: `cmd_${token}`, run_id: runId, mode, primitive, params };
  }

  async function submit(env) {
    const reply = await rpc.call("command.submit", { envelope: env });
    const head = `${env.primitive}: ${reply.status}${reply.reason ? ` — ${reply.reason}` : ""}`;
    $("reply").textContent = `${head}\n${JSON.stringify(reply.result ?? {}, null, 2)}`;
    toast(head, reply.status === "rejected" ? "bad" : "ok");
    return reply;
  }

  // -- runs: the list, and one tab per opened run ---------------------------------------------

  async function refreshRuns() {
    const { runs } = await rpc.call("runs.list");
    view.runs = runs;
    renderRuns();
  }

  function renderRuns() {
    const needle = $("run-filter").value.trim().toLowerCase();
    const shown = view.runs.filter((r) =>
      !needle || `${r.run_id} ${r.aim || ""} ${r.status}`.toLowerCase().includes(needle));
    $("runs").replaceChildren(...shown.map((run) => {
      const li = el("li", { class: run.run_id === view.runId && view.screen === "run" ? "sel" : "", title: run.aim || "" },
        el("div", { class: "run-row" },
          el("span", { class: "rid" }, run.run_id), pill(run.status),
          run.pending_approvals && run.status !== "terminated" ? pill(`${run.pending_approvals} pending`, "wait") : null),
        el("div", { class: "run-aim-short" }, run.aim || "(no aim)"),
        el("div", { class: "muted small" }, `${run.approval_mode} · seq ${run.last_seq}`));
      li.addEventListener("click", () => openRun(run.run_id));
      return li;
    }));
    if (!shown.length) $("runs").append(el("li", { class: "muted none" }, view.runs.length ? "no match" : "no runs yet"));
    renderRunTabs();
  }

  function renderRunTabs() {
    const byId = new Map(view.runs.map((r) => [r.run_id, r]));
    $("run-tabs").replaceChildren(...view.openRuns.map((runId) => {
      const run = byId.get(runId);
      const tab = el("div", { class: `run-tab${runId === view.runId && view.screen === "run" ? " sel" : ""}`, title: run ? run.aim || "" : "" },
        el("span", { class: `dot dot-${TONES[run ? run.status : ""] || "dim"}` }),
        el("span", { class: "mono" }, runId),
        run && run.pending_approvals && run.status !== "terminated" ? el("span", { class: "badge" }, run.pending_approvals) : null,
        el("button", {
          type: "button", class: "close", title: "close this tab",
          onclick: (e) => { e.stopPropagation(); closeRun(runId).catch(showError); },
        }, "×"));
      tab.addEventListener("click", () => openRun(runId));
      return tab;
    }), el("button", {
      type: "button", class: `run-tab run-tab-new${view.screen === "launch" ? " sel" : ""}`,
      onclick: () => openLaunch(),
    }, "+ New run"));
  }

  function showScreen(screen) {
    view.screen = screen;
    $("launch").hidden = screen !== "launch";
    $("run").hidden = screen !== "run";
    $("rsi-view").hidden = screen !== "rsi";
    syncLocation();
    renderRuns();
  }

  // Show a run: attach to it, or just come back to it when it is the attached one.
  function openRun(runId) {
    if (runId === view.runId && view.subId) {
      showScreen("run");
      render();
      return;
    }
    attach(runId).catch(showError);
  }

  function rememberOpenRuns() {
    sessionStorage.setItem(OPEN_KEY, JSON.stringify(view.openRuns));
  }

  async function unsubscribe() {
    const subId = view.subId;
    view.subId = null;
    if (subId && rpc.ready) await rpc.call("events.unsubscribe", { subscription_id: subId }).catch(() => {});
  }

  async function closeRun(runId) {
    const at = view.openRuns.indexOf(runId);
    if (at < 0) return;
    view.openRuns.splice(at, 1);
    rememberOpenRuns();
    if (runId !== view.runId) {
      renderRunTabs();
      return;
    }
    const next = view.openRuns[Math.min(at, view.openRuns.length - 1)];
    if (next) {
      await attach(next);
      return;
    }
    view.attachGen += 1;
    await unsubscribe();
    resetRunView();
    view.runId = null;
    openLaunch();
  }

  function resetRunView() {
    view.events = [];
    view.eventRows.clear();
    view.eventShown = EVENT_RENDER;
    view.folds.clear();
    view.sigs.clear();
    view.projections = {};
    view.timeline = [];
    view.lastSeq = 0;
    view.snapshotSeq = 0;
    view.scrubSeq = null;
    view.stale = false;
  }

  async function readEvents(runId, upTo) {
    const out = [];
    let after = Math.max(0, upTo - EVENT_LIMIT);
    while (after < upTo) {
      const page = await rpc.call("events.read", { run_id: runId, after_seq: after, limit: EVENT_PAGE });
      if (!page.events.length) break;
      for (const ev of page.events) if (ev.seq <= upTo) out.push(ev);
      after = page.events[page.events.length - 1].seq;
    }
    return out;
  }

  async function attach(runId, { resume = false } = {}) {
    const gen = ++view.attachGen;
    const current = () => gen === view.attachGen;
    await unsubscribe();
    if (!current()) return;
    const switching = runId !== view.runId;
    view.runId = runId;
    if (!view.openRuns.includes(runId)) {
      view.openRuns.push(runId);
      rememberOpenRuns();
    }
    if (switching) resetRunView();
    // A silent reconnect must not pull the reader away from the launch form.
    if (switching || !resume) showScreen("run");
    if (resume && !switching && view.lastSeq > 0) {
      // Reconnect (arch §14): exact missed events after our cursor, then live push.
      const result = await rpc.call("events.subscribe", { run_id: runId, after_seq: view.lastSeq });
      if (!current()) return;
      view.subId = result.subscription_id;
      await refreshSnapshot();
    } else {
      const result = await rpc.call("events.subscribe", { run_id: runId });
      if (!current()) return;
      view.subId = result.subscription_id;
      view.projections = result.snapshot;
      view.snapshotSeq = result.snapshot_seq;
      view.lastSeq = Math.max(view.lastSeq, result.snapshot_seq);
      render();
      const history = await readEvents(runId, result.snapshot_seq);
      if (!current()) return;
      // Events pushed while the history loaded are already in the list: keep them after it.
      view.events = history.concat(view.events.filter((ev) => ev.seq > result.snapshot_seq));
      await refreshTimeline();
    }
    if (!current()) return;
    render();
    refreshRuns().catch(() => {});
  }

  const isWatchdogTick = (ev) => Boolean(ev && ev.payload && ev.payload.kind === "health_watch");
  const isNoise = (ev) => isWatchdogTick(ev) || FEED_ONLY.has(ev.type);

  function pushEvent(ev) {
    const last = view.events[view.events.length - 1];
    if (last && ev.seq <= last.seq) return;
    view.events.push(ev);
    if (view.events.length > EVENT_LIMIT) {
      for (const old of view.events.splice(0, view.events.length - EVENT_LIMIT)) view.eventRows.delete(old.seq);
    }
  }

  function onEvent({ subscription_id: subId, event }) {
    if (subId !== view.subId || event.seq <= view.lastSeq) return;
    view.lastSeq = event.seq;
    pushEvent(event);
    if (!isNoise(event)) scheduleSnapshot();
    if (view.tab === "events") scheduleEvents();
    renderSeq();
  }

  let snapshotTimer = null;
  function scheduleSnapshot() {
    view.stale = true;
    if (snapshotTimer) return;
    snapshotTimer = setTimeout(async () => {
      snapshotTimer = null;
      if (view.stale) await refreshSnapshot().catch(() => {});
    }, SNAPSHOT_MIN_MS);
  }

  let eventsFrame = null;
  function scheduleEvents() {
    if (eventsFrame) return;
    eventsFrame = requestAnimationFrame(() => {
      eventsFrame = null;
      renderEvents();
    });
  }

  async function refreshSnapshot() {
    if (!view.runId) return;
    view.stale = false;
    const snap = await rpc.call("run.snapshot", { run_id: view.runId });
    if (snap.run_id !== view.runId) return;
    view.snapshotSeq = snap.snapshot_seq;
    if (isLive()) view.projections = snap.projections;
    await refreshTimeline();
    render();
  }

  async function refreshTimeline() {
    const runId = view.runId;
    let markers = [];
    try {
      markers = (await rpc.call("run.timeline", { run_id: runId, landmarks_only: false })).markers;
    } catch {
      markers = [];
    }
    if (runId !== view.runId) return;
    view.timeline = markers;
    const scrub = $("scrub");
    scrub.max = String(Math.max(0, markers.length - 1));
    if (isLive()) scrub.value = scrub.max;
  }

  // -- replay scrubber ---------------------------------------------------------------------------

  async function scrubTo(index) {
    const marker = view.timeline[index];
    if (!marker) return;
    if (index === view.timeline.length - 1) {
      await goLive();
      return;
    }
    const frame = await rpc.call("run.replay", { run_id: view.runId, at_seq: marker.seq });
    view.scrubSeq = frame.at_seq;
    view.projections = frame.projections;
    render();
  }

  async function scrubToSeq(seq) {
    let index = view.timeline.findIndex((m) => m.seq >= seq);
    if (index < 0) index = view.timeline.length - 1;
    $("scrub").value = String(index);
    await scrubTo(index);
  }

  async function goLive() {
    view.scrubSeq = null;
    $("scrub").value = $("scrub").max;
    await refreshSnapshot();
  }

  // -- rendering: frame ---------------------------------------------------------------------------

  function setTab(tab) {
    view.tab = TABS.includes(tab) ? tab : "overview";
    syncLocation();
    render();
  }

  // Open a view and bring one of its panels into sight, so the jump shows even from that view.
  function showPanel(tab, panelId) {
    setTab(tab);
    const card = $(panelId)?.closest(".card") ?? $(panelId);
    if (!card) return;
    card.scrollIntoView({ block: "center", behavior: "smooth" });
    card.classList.remove("flash");
    void card.offsetWidth; // restart the highlight when it is already running
    card.classList.add("flash");
  }

  // The panel each attention-banner button leads to.
  const PANEL_OF = {
    "Review": "ov-approvals", "See results": "rs-verdict", "See decisions": "rs-decisions",
    "Show escalation": "cp-escalations", "Commands": "prim",
  };

  function render() {
    if (!view.runId) return;
    for (const tab of TABS) $(`tab-${tab}`).hidden = tab !== view.tab;
    for (const button of $("tabs").querySelectorAll("button[data-tab]")) {
      const on = button.dataset.tab === view.tab;
      button.classList.toggle("sel", on);
      button.setAttribute("aria-selected", String(on));
    }
    renderHead();
    renderAttention();
    renderSeq();
    ({
      overview: renderOverview, results: renderResults, control: renderControl,
      blackboard: renderBlackboard, events: renderEvents, agents: renderAgents, commands: () => {},
    })[view.tab]();
  }

  function counts() {
    const shared = proj("shared_state");
    const ctrl = proj("control");
    return {
      posts: list(shared.posts).length,
      hypotheses: list(shared.hypotheses).length,
      candidates: Object.keys(dict(proj("candidates").candidates)).length,
      decisions: list(ctrl.decisions).length,
      phases: list(ctrl.phases).length,
      evaluations: Object.keys(dict(proj("evaluation").results)).length,
      checkpoints: Object.keys(dict(proj("evaluation").checkpoints)).length,
      diagnostics: list(proj("evaluation").diagnostics).length,
      agents: Object.keys(dict(proj("roster").agents)).length,
      // Proposals nobody decided before the run ended no longer wait for anyone.
      pending: proj("run_state").status === "terminated" ? 0 : Object.keys(dict(proj("run_state").pending_approvals)).length,
    };
  }

  function renderHead() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const n = counts();
    $("run-aim").textContent = rs.aim || view.runId;
    paint("run-chips", [view.runId, rs.status, rs.outcome, rs.approval_mode, ctrl.control_policy,
      rs.current_phase_id, proj("topology").graph, rs.interaction_protocol, rs.decision_protocol], () => [
      el("span", { class: "mono" }, view.runId),
      pill(rs.status ?? "?"),
      has(rs.outcome) ? pill(`outcome: ${rs.outcome}`, TONES[rs.outcome]) : null,
      chip("approval", rs.approval_mode ?? "?"),
      chip("policy", ctrl.control_policy ?? "manual"),
      chip("phase", rs.current_phase_id ?? "—"),
      chip("topology", proj("topology").graph ?? "—"),
      chip("interaction", rs.interaction_protocol ?? "—"),
      chip("decision", rs.decision_protocol ?? "—"),
    ]);
    renderRunActions(rs);
    $("count-overview").textContent = n.pending ? `${n.pending} pending` : "";
    $("count-overview").classList.toggle("hot", n.pending > 0);
    $("count-results").textContent = n.candidates || "";
    $("count-control").textContent = n.phases ? `phase ${n.phases}` : "";
    $("count-blackboard").textContent = n.posts || "";
    $("count-agents").textContent = n.agents || "";
    $("count-events").textContent = view.lastSeq || "";
  }

  function hasCheckpointEvaluator(evaluation) {
    return list(evaluation.evaluators).some((e) => {
      if (!e || typeof e !== "object") return false;
      const usage = String(e.usage || "").trim();
      return usage === "checkpoints_only" || usage === "both";
    });
  }

  // Pause / resume / stop / run check, for a run that is still going (and only while looking at "now").
  function renderRunActions(rs) {
    const evaluation = proj("evaluation");
    const canCheck = hasCheckpointEvaluator(evaluation);
    const pendingCps = Object.keys(dict(evaluation.pending_checkpoints)).length;
    paint("run-actions", [rs.status, isLive(), view.runId, canCheck, pendingCps], () => {
      if (!isLive() || !has(rs.status) || rs.status === "terminated") return [];
      const act = (label, primitive, cls) => el("button", {
        type: "button", class: `mini ${cls || ""}`,
        onclick: () => submit(envelope(primitive, {})).catch(showError),
      }, label);
      const pausable = new Set(["running", "evaluating", "deciding", "intake", "awaiting_approval"]);
      return [
        canCheck && rs.status !== "draft" && rs.status !== "paused" ? el("button", {
          type: "button", class: "mini ok", disabled: pendingCps > 0,
          title: "Run a non-authoritative mid-run verification checkpoint",
          onclick: () => submit(envelope(CHECKPOINT, {})).catch(showError),
        }, pendingCps > 0 ? "Check running…" : "Run Check") : null,
        rs.status === "paused"
          ? act("Resume", RESUME, "ok")
          : pausable.has(rs.status)
            ? act("Pause", PAUSE)
            : null,
        el("button", { type: "button", class: "mini bad", onclick: () => openStop() }, "Stop run…"),
      ];
    });
  }

  function renderSeq() {
    $("run-seq").textContent = `seq ${view.lastSeq}${view.stale ? " (refreshing)" : ""}`;
    if (isLive()) {
      $("scrub-label").textContent = "live";
    } else {
      const marker = view.timeline.find((m) => m.seq === view.scrubSeq);
      $("scrub-label").textContent = `@ seq ${view.scrubSeq}${marker ? ` · ${marker.type}` : ""}`;
    }
    $("scrub-live").disabled = isLive();
    $("count-events").textContent = view.lastSeq || "";
  }

  // The few lines that answer "what is the state of this run and what does it need from me".
  function renderAttention() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const pending = dict(rs.pending_approvals);
    const decisions = list(ctrl.decisions);
    const latest = decisions[decisions.length - 1];
    const escalations = list(ctrl.escalations);
    const agents = Object.keys(dict(proj("roster").agents)).length;
    paint("attention", [view.scrubSeq, rs.status, rs.outcome, rs.selected_candidate_id, rs.termination_reason,
      pending, latest, escalations, ctrl.control_policy, agents, view.runId], () => {
      const notes = [];
      const note = (tone, text, tab, action) => notes.push(el("div", { class: `note note-${tone}` },
        el("span", { class: "grow" }, text),
        typeof tab === "function" ? el("button", { type: "button", class: "mini", onclick: tab }, action)
          : tab ? el("button", { type: "button", class: "mini", onclick: () => showPanel(tab, PANEL_OF[action] ?? `tab-${tab}`) }, action) : null));
      const terminated = rs.status === "terminated";
      if (!isLive()) note("info", `Viewing the run as of seq ${view.scrubSeq}. Actions are disabled until you go back to live.`);
      const ids = Object.keys(pending);
      if (ids.length && !terminated) {
        note("wait", `${ids.length} proposal${ids.length > 1 ? "s" : ""} await your approval: ` +
          ids.map((id) => pending[id].primitive ?? "?").join(", "), "overview", "Review");
      }
      if (rs.status === "paused") {
        note(
          "wait",
          "Run is paused — active agent sessions are stopped, git worktrees and history are preserved, and timers are held.",
          isLive() ? () => submit(envelope(RESUME, {})).catch(showError) : null,
          "Resume",
        );
      }
      if (terminated) {
        const selected = rs.selected_candidate_id;
        note(rs.outcome === "accepted" ? "ok" : "off",
          `Run terminated · outcome ${rs.outcome ?? "?"}` +
          (selected ? ` · selected candidate ${selected}` : " · no candidate recorded as selected") +
          (rs.termination_reason ? ` · ${rs.termination_reason}` : ""), "results", "See results");
      } else if (latest) {
        note(latest.accepted ? "ok" : "info",
          latest.accepted
            ? `Decision (${latest.protocol}) accepted ${latest.selected_candidate_id}; the run is not terminated yet.`
            : `Latest decision (${latest.protocol}) accepted nothing: ${latest.rationale ?? ""}`,
          "results", "See decisions");
      }
      if (escalations.length && !terminated) {
        const last = escalations[escalations.length - 1];
        note("off", `Escalated to a human (${last.severity ?? "warning"}): ${last.reason ?? ""} ` +
          "Nothing more is proposed automatically: accept a candidate in Results, or stop the run.",
          "control", "Show escalation");
      }
      if (!terminated && agents === 0) {
        note("info", `This run is a draft with no agents yet. Configure and start it here, or run: swarm start ${view.runId}`,
          isLive() ? () => openLaunch(view.runId) : null, "Configure & start");
      } else if (!terminated && !ctrl.control_policy) {
        note("info", "Manual control: no control policy is active, so nothing proposes phase changes, " +
          "decisions or termination. You finish the run from the command palette.", "commands", "Commands");
      }
      return notes;
    });
  }

  // -- rendering: overview -------------------------------------------------------------------------

  function latestObjective(rs, ctrl) {
    const all = list(ctrl.objectives);
    if (!all.length) return { statement: rs.aim || "", revision: 0 };
    return all.reduce((a, b) => ((a.revision || 0) >= (b.revision || 0) ? a : b));
  }

  function bulletList(items) {
    return el("ul", { class: "bullets" }, list(items).map((item) => el("li", {}, compact(item))));
  }

  function renderOverview() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const live = isLive();

    paint("ov-approvals", [rs.pending_approvals, live, ctrl.control_policy, rs.approval_mode, rs.status], () => {
      const pending = dict(rs.pending_approvals);
      const ids = Object.keys(pending).sort((a, b) => (pending[a].pending_seq || 0) - (pending[b].pending_seq || 0));
      if (!ids.length) {
        return empty(ctrl.control_policy
          ? `Nothing waits for approval (approval mode: ${rs.approval_mode ?? "?"}).`
          : "Nothing waits for approval. Manual control — no control policy is active.");
      }
      return [rs.status === "terminated"
        ? el("p", { class: "muted" }, "The run ended before these proposals were decided.") : null, ids.map((cmdId) => {
        const item = pending[cmdId];
        const grant = el("button", { type: "button", class: "ok" }, "Approve");
        const deny = el("button", { type: "button", class: "bad" }, "Deny");
        grant.disabled = deny.disabled = !live || rs.status === "terminated";
        grant.addEventListener("click", () => submit(envelope(GRANT, { command_id: cmdId })).catch(showError));
        deny.addEventListener("click", () => {
          const reason = prompt("Reason for denying?");
          if (reason) submit(envelope(DENY, { command_id: cmdId, reason })).catch(showError);
        });
        return el("div", { class: "approval" },
          el("div", { class: "grow" },
            el("div", {}, el("span", { class: "prim" }, item.primitive ?? "?"), " ",
              el("code", {}, JSON.stringify(item.params ?? {}))),
            el("div", { class: "muted small" },
              item.reason ?? "", " · proposed by ", who(item.actor) || "?", " · ",
              seqLink(item.pending_seq), " ", clock(item.pending_at), " · ", el("span", { class: "mono" }, cmdId))),
          grant, deny);
      })];
    });

    paint("ov-objective", [ctrl.objectives, rs.aim, rs.working_dir], () => {
      const obj = latestObjective(rs, ctrl);
      const part = (title, items) => (list(items).length ? [el("h4", {}, title), bulletList(items)] : null);
      return [
        el("p", { class: "statement" }, obj.statement || ""),
        part("Constraints", obj.constraints),
        part("Success criteria", obj.success_criteria),
        part("Termination conditions", obj.termination_conditions),
        el("p", { class: "muted small" }, `revision ${obj.revision ?? 0}`,
          obj.approved ? ` · approved by ${obj.approved_by ?? "?"}` : obj.revision ? " · not approved yet" : "",
          rs.working_dir ? ` · ${rs.working_dir}` : ""),
        el("p", {}, el("button", {
          type: "button", class: "mini", onclick: cloneRun,
          title: "Open the New run form filled in with this run's aim and configuration",
        }, "Clone run…")),
      ];
    });

    const n = counts();
    paint("ov-progress", [n, rs.applied_count, rs.rejected_count, rs.recoveries], () => {
      const tile = (value, label, tab) => el("button", { type: "button", class: "tile", onclick: () => setTab(tab) },
        el("span", { class: "tile-v" }, value ?? 0), el("span", { class: "tile-k" }, label));
      return el("div", { class: "tiles" },
        tile(n.posts, "blackboard posts", "blackboard"),
        tile(n.hypotheses, "hypotheses", "results"),
        tile(n.candidates, "candidates", "results"),
        tile(n.decisions, "decisions", "results"),
        tile(n.evaluations, "evaluations", "results"),
        n.checkpoints ? tile(n.checkpoints, "checkpoints", "results") : null,
        tile(n.diagnostics, "diagnostics", "results"),
        tile(n.phases, "phases", "control"),
        tile(rs.applied_count, "events applied", "events"),
        tile(rs.rejected_count, "rejected", "events"));
    });

    paint("ov-agents", [proj("roster").agents], () => {
      const agents = dict(proj("roster").agents);
      const ids = Object.keys(agents).sort();
      if (!ids.length) return empty("No agents spawned.");
      return table(["agent", "harness · model", "status", "health"], ids.map((id) => {
        const a = agents[id];
        return [authorTag(id, "swarm_agent"),
          el("span", { class: "wrap" }, el("span", { class: "muted" }, `${a.harness ?? "?"} · `), a.model ?? ""),
          pill(a.status ?? "?"), has(a.health) ? pill(a.health) : ""];
      }));
    });

    paint("ov-budget", [sansSeq(proj("budget"))], () => {
      const b = proj("budget");
      const row = (label, used, max) => el("div", { class: "budget-row" },
        el("span", { class: "budget-k" }, label),
        el("span", { class: "mono" }, `${used ?? 0} / ${has(max) ? max : "∞"}`),
        has(max) && Number(max) > 0 ? el("progress", { max: String(max), value: String(Math.min(used ?? 0, max)) }) : null);
      const byAgent = dict(b.by_agent);
      return [
        row("tokens", b.used_total_tokens, b.max_tokens),
        row("cost (USD)", b.used_cost_usd, b.max_cost_usd),
        row("turns", b.used_turns, b.max_turns),
        row("wall seconds", "—", b.max_wall_seconds),
        el("p", { class: "muted small" },
          `input ${b.used_input_tokens ?? 0} · output ${b.used_output_tokens ?? 0} · health probes ${b.health_probes ?? 0}`),
        Object.keys(byAgent).length ? fold("budget:agents", "per agent", () => jsonBlock(byAgent, 2)) : null,
      ];
    });

    const recent = visibleEvents().filter((ev) => !isNoise(ev)).slice(-8).reverse();
    paint("ov-activity", [recent.map((ev) => ev.seq)], () => {
      if (!recent.length) return empty("No events yet.");
      return [
        recent.map((ev) => el("div", { class: "act" },
          seqLink(ev.seq), el("span", { class: "muted" }, clock(ev.timestamp)),
          el("span", { class: `ev-type fam-${family(ev)}` }, ev.type),
          el("span", { class: "muted" }, who(ev.actor)),
          el("span", { class: "act-text" }, summarize(ev)))),
        el("button", { type: "button", class: "mini", onclick: () => setTab("events") }, "Open the event log"),
      ];
    });
  }

  // -- rendering: results --------------------------------------------------------------------------

  function candidateCard(c, selectedId) {
    const approvals = dict(c.approvals);
    const objections = list(c.objections);
    const revisions = list(c.revisions);
    const current = revisions.find((r) => r.revision === c.current_revision) || revisions[revisions.length - 1] || {};
    const parents = list(current.parent_candidate_ids);
    const isSelected = c.candidate_id === selectedId;
    return el("article", { class: `cand${isSelected ? " cand-selected" : ""}` },
      el("header", {},
        el("span", { class: "cand-id" }, c.candidate_id),
        isSelected ? pill("selected", "on") : pill(c.status ?? "?"),
        authorTag(c.author_id, c.author_kind),
        el("span", { class: "muted small" }, `rev ${c.current_revision ?? "?"}`),
        seqLink(current.at_seq),
        el("span", { class: "grow" }),
        el("span", { class: "vote vote-yes", title: "approvals" }, `✓ ${Object.keys(approvals).length}`),
        el("span", { class: `vote ${objections.length ? "vote-no" : "muted"}`, title: "objections" }, `✗ ${objections.length}`),
        isLive() && proj("run_state").status !== "terminated" ? el("button", {
          type: "button", class: "mini ok", title: "end the run with this candidate as the accepted result",
          onclick: () => openStop("accepted", c.candidate_id),
        }, "Accept & finish…") : null),
      el("p", { class: "body" }, c.summary ?? ""),
      kv([
        ["artifact", c.artifact_ref && el("code", {}, compact(c.artifact_ref))],
        ["tree commit", c.tree_commit && el("code", {}, c.tree_commit)],
        ["built from", parents.length ? parents.join(", ") : null],
      ]),
      Object.keys(approvals).length ? el("div", { class: "reviews" }, Object.keys(approvals).sort().map((id) => {
        const a = approvals[id];
        return el("div", { class: "review review-yes" },
          el("span", { class: "vote vote-yes" }, "✓"), authorTag(id, a.actor_kind),
          el("span", { class: "muted small" }, `rev ${a.revision}`), seqLink(a.at_seq),
          has(a.note) ? el("span", { class: "review-note" }, a.note) : null);
      })) : null,
      objections.length ? el("div", { class: "reviews" }, objections.map((o) =>
        el("div", { class: "review review-no" },
          el("span", { class: "vote vote-no" }, "✗"), authorTag(o.actor_id, o.actor_kind),
          el("span", { class: "muted small" }, `rev ${o.revision}`), seqLink(o.at_seq),
          el("span", { class: "review-note" }, o.reason ?? "")))) : null,
      revisions.length > 1 ? fold(`cand:${c.candidate_id}:revs`, `${revisions.length} revisions`, () =>
        revisions.map((r) => el("div", { class: "rev" },
          el("div", { class: "muted small" }, `rev ${r.revision} · ${who(r.actor)} · `, seqLink(r.at_seq)),
          el("p", { class: "body" }, r.summary ?? "")))) : null);
  }

  function decisionRows(decisions) {
    return decisions.map((d) => el("div", { class: "decision" },
      el("div", { class: "decision-head" },
        d.accepted ? pill("accepted", "on") : pill("not accepted", "wait"),
        chip("protocol", d.protocol ?? "?"), chip("phase", d.phase_id ?? "—"), seqLink(d.at_seq),
        has(d.selected_candidate_id) ? el("span", {}, "selected ", el("span", { class: "cand-id" }, d.selected_candidate_id)) : null,
        has(d.verified_by_eval_id) ? chip("verified by", d.verified_by_eval_id) : null),
      el("p", { class: "body" }, d.rationale ?? ""),
      list(d.preserved_candidate_ids).length
        ? el("p", { class: "muted small" }, `preserved: ${list(d.preserved_candidate_ids).join(", ")}`) : null));
  }

  function formatPct(bps) {
    if (!has(bps)) return "—";
    return `${(Number(bps) / 100).toFixed(1)}%`;
  }

  function computeLocalDelta(cp, checkpoints) {
    const body = dict(cp.checkpoint);
    const prog = dict(body.progress);
    const curRows = list(prog.candidates);
    if (!curRows.length) return null;
    const curSeq = Number(cp.requested_at_seq || 0);
    const curId = String(cp.eval_id || "");
    const prev = checkpoints.find((other) => {
      if (!other || String(other.eval_id || "") === curId || other.status === "cancelled") return false;
      const oSeq = Number(other.requested_at_seq || 0);
      if (oSeq > curSeq || (oSeq === curSeq && String(other.eval_id || "") >= curId)) return false;
      return other.criteria_revision === cp.criteria_revision && other.spec_digest === cp.spec_digest;
    });
    if (!prev) return null;
    const prevMap = new Map(list(dict(dict(prev.checkpoint).progress).candidates).map((r) => [String(r.subject_id), r]));
    const lines = [];
    for (const row of curRows) {
      const sid = String(row.subject_id ?? "");
      const prevRow = prevMap.get(sid);
      const currPassed = Number(row.required_passed ?? 0);
      const total = Number(row.required_total ?? 0);
      const currBps = Number(row.score_bps ?? 0);
      if (!prevRow || prevRow.verdict === "unchecked") {
        lines.push(`${sid}: new (${currPassed}/${total})`);
        continue;
      }
      const prevPassed = Number(prevRow.required_passed ?? 0);
      const prevBps = Number(prevRow.score_bps ?? 0);
      if (currBps > prevBps) lines.push(`${sid}: improved (${prevPassed}/${total} -> ${currPassed}/${total})`);
      else if (currBps < prevBps) lines.push(`${sid}: regressed (${prevPassed}/${total} -> ${currPassed}/${total})`);
      else lines.push(`${sid}: unchanged (${currPassed}/${total})`);
    }
    return { comparedTo: prev.eval_id, lines };
  }

  function renderCheckpointBoard(cp, cands, checkpoints) {
    const body = dict(cp.checkpoint);
    const prog = dict(body.progress);
    const runReport = dict(body.run_report);
    const runFindings = list(runReport.findings);
    const rows = list(prog.candidates);
    const board = [
      el("div", { class: "decision-head cp-head" },
        el("span", { class: "cand-id" }, cp.eval_id ?? "?"),
        pill(prog.status ?? cp.status ?? "complete"),
        chip("through seq", cp.through_seq ?? "—"),
        chip("criteria", `v${cp.criteria_revision ?? 1}`),
        has(prog.checked_candidates)
          ? chip("passing", `${prog.passing_candidates ?? 0}/${prog.checked_candidates ?? 0}`) : null,
        has(prog.best_score_bps) ? chip("best score", formatPct(prog.best_score_bps)) : null,
        has(prog.best_metric_value)
          ? chip(prog.primary_metric_key ?? "metric", String(prog.best_metric_value)) : null,
        chip("by", cp.evaluator_id ?? "?")),
    ];

    if (cp.error) {
      board.push(el("p", { class: "error small" }, `Checkpoint error: ${compact(cp.error)}`));
    }

    if (runFindings.length) {
      board.push(el("div", { class: "cp-run-checks" },
        el("span", { class: "muted small" }, "Run checks: "),
        runFindings.map((f) => el("span", { class: "cp-check-item" },
          pill(`${f.check_id ?? "?"}: ${f.status ?? "?"}`, TONES[f.status] || "dim"),
          has(f.message) ? el("span", { class: "muted small" }, ` ${f.message}`) : null))));
    }

    if (rows.length) {
      const hasMetric = rows.some((r) => has(r.primary_metric));
      const cols = hasMetric
        ? ["candidate", "rev", "freshness", "verdict", "checks", "score", "metric", "key finding"]
        : ["candidate", "rev", "freshness", "verdict", "checks", "score", "key finding"];
      board.push(table(cols, rows.map((r) => {
        const sid = String(r.subject_id ?? "?");
        const live = cands[sid];
        const obsRev = r.observed_revision;
        let freshness = r.freshness ?? "current";
        if (live && r.verdict !== "unchecked" && has(obsRev) && Number(live.current_revision) > Number(obsRev)) {
          freshness = `superseded_by_r${live.current_revision}`;
        }
        const cells = [
          el("span", { class: "cand-id" }, sid),
          has(obsRev) ? `r${obsRev}` : "—",
          freshness === "current" ? pill("current", "on") : pill(freshness, freshness === "unchecked" ? "dim" : "wait"),
          pill(r.verdict ?? "unchecked"),
          r.required_total ? `${r.required_passed ?? 0}/${r.required_total}` : "—",
          r.verdict === "unchecked" ? "—" : formatPct(r.score_bps),
        ];
        if (hasMetric) cells.push(has(r.primary_metric) ? String(r.primary_metric) : "—");
        cells.push(el("span", { class: "small" }, r.key_finding ?? ""));
        return cells;
      })));
    } else if (prog.status === "waiting") {
      board.push(empty("Waiting for first checkable artifact (run checks above reflect current run facts)."));
    }

    const delta = computeLocalDelta(cp, checkpoints);
    if (delta && delta.lines.length) {
      board.push(el("div", { class: "cp-delta muted small" },
        el("strong", {}, `Delta vs ${delta.comparedTo}: `),
        delta.lines.join(" · ")));
    }

    return el("div", { class: "cp-board" }, board);
  }

  function renderResults() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const cands = dict(proj("candidates").candidates);
    const selectedId = proj("candidates").selected_candidate_id ?? rs.selected_candidate_id ?? null;
    const decisions = list(ctrl.decisions);
    const shared = proj("shared_state");
    const evaluation = proj("evaluation");

    paint("rs-verdict", [rs.status, rs.outcome, rs.termination_reason, selectedId, decisions, cands[selectedId], view.runId, isLive()], () => {
      const latest = decisions[decisions.length - 1];
      const lines = [];
      if (rs.status === "terminated") {
        lines.push(el("p", { class: "verdict" }, pill(`outcome: ${rs.outcome ?? "?"}`, TONES[rs.outcome]),
          " ", rs.termination_reason ?? ""));
      } else {
        lines.push(el("p", { class: "verdict" }, pill(rs.status ?? "?"), " The run has not terminated; results below are provisional."));
      }
      if (selectedId && cands[selectedId]) {
        lines.push(el("h4", {}, "Accepted result"), candidateCard(cands[selectedId], selectedId));
      } else if (selectedId) {
        lines.push(el("p", {}, `Selected candidate: ${selectedId}`));
      } else if (latest && !latest.accepted) {
        lines.push(el("p", { class: "muted" }, `No candidate is selected. Latest decision (${latest.protocol}): ${latest.rationale ?? ""}`));
      } else {
        lines.push(el("p", { class: "muted" },
          "No candidate is selected: no decision has accepted one, and none was named when terminating."));
      }
      return lines;
    });

    paint("rs-candidates", [cands, selectedId, isLive(), rs.status], () => {
      const all = Object.values(cands).sort((a, b) =>
        ((list(a.revisions)[0] || {}).at_seq || 0) - ((list(b.revisions)[0] || {}).at_seq || 0));
      if (!all.length) return empty("No candidate published yet. Agents publish one with candidate.publish.");
      // The accepted candidate is already shown in full under "Outcome".
      const others = all.filter((c) => c.candidate_id !== selectedId);
      return [
        others.length < all.length
          ? el("p", { class: "muted small" }, `${all.length} published; ${selectedId} is shown above as the accepted result.`) : null,
        others.map((c) => candidateCard(c, selectedId)),
      ];
    });

    paint("rs-decisions", [decisions], () =>
      (decisions.length ? decisionRows(decisions) : empty("The decision protocol has not run yet.")));

    paint("rs-hypotheses", [shared.hypotheses, shared.claims], () => {
      const hyps = list(shared.hypotheses).sort((a, b) => (a.created_at_seq || 0) - (b.created_at_seq || 0));
      const claims = dict(shared.claims);
      if (!hyps.length && !Object.keys(claims).length) return empty("No hypothesis recorded.");
      return [
        hyps.map((h) => el("article", { class: "hyp" },
          el("header", {},
            el("span", { class: "cand-id" }, h.hypothesis_id), pill(h.status ?? "?"),
            authorTag(h.author_id, h.author_kind), seqLink(h.created_at_seq)),
          el("p", { class: "body" }, h.statement ?? ""),
          list(h.evidence).length ? fold(`hyp:${h.hypothesis_id}:ev`, `${list(h.evidence).length} evidence`, () => jsonBlock(h.evidence, 2)) : null,
          list(h.history).length > 1 ? fold(`hyp:${h.hypothesis_id}:hist`, `history (${list(h.history).length})`, () =>
            table(["seq", "time", "action", "by"], list(h.history).map((x) =>
              [seqLink(x.at_seq), clock(x.timestamp), x.action ?? "", `${x.actor_kind ?? ""}:${x.actor_id ?? ""}`]))) : null)),
        Object.keys(claims).length ? fold("claims", `claims (${Object.keys(claims).length})`, () => jsonBlock(claims, 2)) : null,
      ];
    });

    paint("rs-evaluation", [sansSeq(evaluation), cands, isLive(), rs.status], () => {
      const results = Object.values(dict(evaluation.results))
        .sort((a, b) => (a.recorded_at_seq || 0) - (b.recorded_at_seq || 0));
      const checkpoints = Object.values(dict(evaluation.checkpoints))
        .sort((a, b) => (b.requested_at_seq || 0) - (a.requested_at_seq || 0) || String(b.eval_id || "").localeCompare(String(a.eval_id || "")));
      const pendingCps = Object.values(dict(evaluation.pending_checkpoints))
        .sort((a, b) => (a.requested_at_seq || 0) - (b.requested_at_seq || 0));
      const diagnostics = list(evaluation.diagnostics);
      const evaluators = list(evaluation.evaluators);
      const canCheck = hasCheckpointEvaluator(evaluation);
      const evalSummary = (e) => {
        if (typeof e === "string") return e;
        const id = e.evaluator_id ?? compact(e);
        return e.usage ? `${id} (${e.usage})` : id;
      };
      const out = [el("div", { class: "cp-toolbar" },
        el("span", { class: "muted small grow" }, evaluators.length
          ? `evaluators: ${evaluators.map(evalSummary).join(", ")}`
          : "No independent evaluator is configured for this run."),
        canCheck && isLive() && rs.status !== "terminated" && rs.status !== "draft" ? el("button", {
          type: "button", class: "mini ok", disabled: pendingCps.length > 0,
          title: "Run a non-authoritative mid-run verification checkpoint",
          onclick: () => submit(envelope(CHECKPOINT, {})).catch(showError),
        }, pendingCps.length > 0 ? "Check running…" : "Run Check") : null)];

      if (pendingCps.length) {
        out.push(el("div", { class: "cp-pending" }, pendingCps.map((p) =>
          el("div", { class: "decision-head" },
            pill("pending", "wait"),
            el("span", { class: "cand-id" }, p.eval_id ?? "?"),
            chip("through seq", p.through_seq ?? "—"),
            chip("by", p.evaluator_id ?? "?")))));
      }

      if (checkpoints.length) {
        const latestCp = (evaluation.latest_checkpoint_id && dict(evaluation.checkpoints)[evaluation.latest_checkpoint_id])
          || checkpoints[0];
        out.push(el("h4", {}, "Mid-run checkpoint scoreboard (non-authoritative)"),
          renderCheckpointBoard(latestCp, cands, checkpoints));
        out.push(fold("cp:history", `checkpoint history (${checkpoints.length})`, () =>
          checkpoints.map((cp) => fold(`cp:${cp.eval_id}`, [
            el("span", { class: "cand-id" }, cp.eval_id ?? "?"), " ",
            pill(cp.status ?? "complete"),
            chip("through seq", cp.through_seq ?? "—"),
            chip("criteria", `v${cp.criteria_revision ?? 1}`),
            chip("by", cp.evaluator_id ?? "?"),
          ], () => jsonBlock(cp, 2)))));
      } else if (canCheck) {
        out.push(el("h4", {}, "Mid-run checkpoint scoreboard (non-authoritative)"),
          empty("No checkpoint recorded yet. Click Run Check to evaluate current run health."));
      }

      out.push(el("h4", {}, "Decision evaluations"));
      if (results.length) {
        out.push(results.map((r) => fold(`eval:${r.eval_id}`, [
          el("span", { class: "cand-id" }, r.eval_id ?? "?"), " ",
          has(r.status) ? pill(r.status) : null,
          chip("category", r.category ?? "?"),
          r.constraints_satisfied === true ? pill("constraints satisfied", "on")
            : r.constraints_satisfied === false ? pill("constraints not satisfied", "off") : null,
          has(r.score) ? chip("score", r.score) : null, chip("by", r.evaluator_id ?? "?"),
        ], () => jsonBlock(r, 2))));
      } else {
        out.push(empty("No evaluation result."));
      }
      if (diagnostics.length) {
        out.push(el("h4", {}, "Process diagnostics"), diagnostics.map((d, i) => {
          const hint = d.suggested_primitive;
          return el("div", { class: "diag" },
            el("div", { class: "decision-head" },
              pill(d.severity ?? "info"), el("strong", {}, d.diagnostic ?? "?"),
              el("span", { class: "muted" }, d.kind ?? ""), el("span", { class: "mono small" }, d.subject ?? ""), seqLink(d.seq),
              hint && hint.primitive ? el("button", {
                type: "button", class: "mini", title: "review this suggestion in the command palette",
                onclick: () => loadIntoPalette(hint.primitive, hint.params),
              }, `suggests ${hint.primitive}`) : null),
            fold(`diag:${i}`, "evidence", () => jsonBlock(d.evidence ?? {}, 2)));
        }));
      }
      const requests = dict(evaluation.requests);
      if (Object.keys(requests).length) out.push(fold("eval:requests", `requests (${Object.keys(requests).length})`, () => jsonBlock(requests, 1)));
      return out;
    });

    paint("rs-report", [ctrl.final_report, view.runId], () => [
      ctrl.final_report
        ? fold("report", "final_report.json (run-level metadata; candidate bodies live above)", () => jsonBlock(ctrl.final_report, 1))
        : empty("Written when the run terminates."),
      fold("cli:results", "the same from the CLI", () => [
        cli(`swarmh replay ${view.runId} --projection candidates`),
        cli(`swarmh replay ${view.runId} --projection shared_state`),
        cli(`swarmh replay ${view.runId} --projection control`),
        cli(`swarmh run.status --run ${view.runId}`),
      ]),
    ]);
  }

  // -- rendering: control plane --------------------------------------------------------------------

  function actionText(action) {
    return `${action.primitive ?? "?"}(${Object.entries(dict(action.params)).map(([k, v]) => `${k}=${compact(v)}`).join(", ")})`;
  }

  function renderControl() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const topo = proj("topology");
    const evaluation = proj("evaluation");
    const decisions = list(ctrl.decisions);
    const latest = decisions[decisions.length - 1];

    paint("cp-dimensions", [rs.status, rs.outcome, rs.approval_mode, rs.current_phase_id, rs.interaction_protocol,
      rs.decision_protocol, rs.pending_approvals, rs.termination_reason, sansSeq(topo), ctrl.control_policy,
      evaluation.evaluators, evaluation.latest_eval_id, latest], () => {
      const dim = (title, value, ...sub) => el("div", { class: "dim" },
        el("div", { class: "dim-k" }, title), el("div", { class: "dim-v" }, value ?? "—"),
        sub.filter(has).map((s) => el("div", { class: "muted small" }, s)));
      const evaluators = list(evaluation.evaluators);
      const roles = dict(topo.roles);
      return el("div", { class: "dims" },
        dim("Topology", topo.graph, `revision ${topo.revision ?? 0}`,
          list(topo.edges).length ? `${list(topo.edges).length} edges` : null,
          Object.keys(roles).length ? `roles: ${Object.entries(roles).map(([k, v]) => `${k}=${compact(v)}`).join(", ")}` : null),
        dim("Interaction protocol", rs.interaction_protocol, `phase ${rs.current_phase_id ?? "—"}`),
        dim("Decision protocol", rs.decision_protocol,
          latest ? `latest: ${latest.accepted ? `accepted ${latest.selected_candidate_id}` : "nothing accepted"}` : "not run yet"),
        dim("Evaluation protocol",
          evaluators.length ? evaluators.map((e) => (typeof e === "string" ? e : e.evaluator_id ?? compact(e))).join(", ") : "none",
          evaluation.latest_eval_id ? `latest: ${evaluation.latest_eval_id}` : "no evaluation yet"),
        dim("Control policy", ctrl.control_policy ?? "manual",
          `approval mode: ${rs.approval_mode ?? "?"}`,
          `${Object.keys(dict(rs.pending_approvals)).length} pending approval(s)`),
        dim("Lifecycle", rs.status, has(rs.outcome) ? `outcome: ${rs.outcome}` : null, rs.termination_reason));
    });

    paint("cp-phases", [ctrl.phases, rs.current_phase_id, rs.status], () => {
      const phases = list(ctrl.phases);
      if (!phases.length) return empty("No phase has started.");
      const t = table(["#", "phase", "topology", "interaction", "decision", "started by", "exit reason", "seq"],
        phases.map((p) => [
          p.index ?? "", p.phase_id ?? "", p.topology ?? "", p.interaction ?? "", p.decision ?? "",
          p.trigger ?? "", p.exit_reason ?? (has(p.ended_at_seq) ? "" : "in progress"),
          el("span", {}, seqLink(p.started_at_seq), " → ", has(p.ended_at_seq) ? seqLink(p.ended_at_seq) : "…"),
        ]), "phases");
      phases.forEach((p, i) => {
        if (p.phase_id === rs.current_phase_id) t.rows[i + 1].classList.add("current");
      });
      return [t, el("p", { class: "muted small" },
        "One row per phase: the protocols it ran under, what started it and why it ended. Click a seq to replay that moment.")];
    });

    paint("cp-policy", [ctrl.control_policy, ctrl.control_policy_config, rs.approval_mode], () => {
      const config = dict(ctrl.control_policy_config);
      const rules = list(config.rules);
      const { rules: _rules, ...rest } = config;
      const out = [el("p", {}, chip("policy", ctrl.control_policy ?? "manual"), " ", chip("approval mode", rs.approval_mode ?? "?"))];
      if (!ctrl.control_policy) {
        out.push(empty("No control policy: nothing is proposed automatically. The human (or an operator) drives every transition."));
      }
      if (rules.length) {
        out.push(table(["rule", "on event", "when", "then", "once"], rules.map((r) => [
          el("span", { title: r.justification ?? "" }, el("strong", {}, r.name ?? "?"),
            has(r.justification) ? el("div", { class: "muted small" }, r.justification) : null),
          el("code", {}, r.event_type ?? ""),
          Object.entries(dict(r.when)).map(([k, v]) => el("div", { class: "mono small" }, `${k} = ${compact(v)}`)),
          list(r.actions).map((a) => el("div", { class: "mono small" }, actionText(a))),
          r.once ? "yes" : "no",
        ]), "rules"));
      }
      if (Object.keys(rest).length) out.push(fold("policy:config", rules.length ? "other policy settings" : "policy configuration", () => jsonBlock(rest, 3), !rules.length));
      return out;
    });

    paint("cp-approved", [rs.approved_approvals], () => {
      const approved = Object.entries(dict(rs.approved_approvals));
      if (!approved.length) return empty("No proposal has needed approval.");
      return approved.map(([cmdId, a]) => el("div", { class: "act" },
        seqLink(a.pending_seq), el("span", { class: "prim" }, a.primitive ?? "?"),
        el("code", {}, JSON.stringify(a.params ?? {})),
        el("span", { class: "muted small" }, `by ${who(a.actor)} → ${a.auto ? "auto-approved" : `approved by ${who(a.granted_by)}`}`),
        el("span", { class: "mono small muted" }, cmdId)));
    });

    paint("cp-escalations", [ctrl.escalations], () => {
      const all = list(ctrl.escalations);
      if (!all.length) return empty("None.");
      return all.map((e) => el("div", { class: "diag" },
        el("div", { class: "decision-head" }, pill(e.severity ?? "warning"), seqLink(e.at_seq), el("span", { class: "muted" }, who(e.actor))),
        el("p", { class: "body" }, e.reason ?? ""),
        list(e.options).length ? bulletList(e.options) : null));
    });

    paint("cp-topology", [topo.history, topo.edges, topo.spec], () => {
      const history = list(topo.history);
      const edges = list(topo.edges);
      return [
        history.length
          ? table(["seq", "graph", "by"], history.map((h) => [seqLink(h.at_seq), h.graph ?? "", who(h.actor)]))
          : empty("No reconfiguration."),
        edges.length ? fold("topo:edges", `edges (${edges.length})`, () =>
          el("div", { class: "mono small" }, edges.map((e) => el("div", {}, list(e).join(" → "))))) : null,
        Object.keys(dict(topo.spec)).length ? fold("topo:spec", "spec", () => jsonBlock(topo.spec, 2)) : null,
      ];
    });

    paint("cp-state", [rs.revisions, rs.locks, rs.applied_count, rs.rejected_count, rs.recoveries, rs.lineage,
      rs.permission_overrides, rs.operator_denied_primitives, rs.auto_approve_after_seconds, ctrl.rsi_advice], () => [
      kv([
        ["events applied", String(rs.applied_count ?? 0)],
        ["primitives rejected", String(rs.rejected_count ?? 0)],
        ["recoveries", String(rs.recoveries ?? 0)],
        ["auto-approve after", has(rs.auto_approve_after_seconds) ? `${rs.auto_approve_after_seconds}s` : null],
        ["locks", list(rs.locks).length ? list(rs.locks).map(compact).join(", ") : "none"],
        ["denied to operator", list(rs.operator_denied_primitives).join(", ")],
        ["revisions", Object.entries(dict(rs.revisions)).map(([k, v]) => `${k} ${v}`).join(" · ")],
      ]),
      Object.keys(dict(rs.permission_overrides)).length ? fold("state:perm", "permission overrides", () => jsonBlock(rs.permission_overrides, 2)) : null,
      Object.keys(dict(rs.lineage)).length ? fold("state:lineage", "lineage (fork)", () => jsonBlock(rs.lineage, 2)) : null,
      ctrl.rsi_advice ? fold("state:rsi", "advice from earlier runs", () => jsonBlock(ctrl.rsi_advice, 2)) : null,
    ]);

    paint("cp-revisions", [ctrl.objectives, ctrl.configs], () => {
      const objectives = list(ctrl.objectives);
      const configs = list(ctrl.configs);
      if (!objectives.length && !configs.length) return empty("Nothing proposed yet.");
      const head = (kind, r) => [
        `${kind} revision ${r.revision ?? "?"} `, r.approved ? pill("approved", "on") : pill("proposed", "wait"),
        el("span", { class: "muted small" }, ` by ${r.author_kind ?? ""}:${r.author_id ?? ""}`),
      ];
      return [
        objectives.map((o) => fold(`obj:${o.revision}`, head("objective", o), () => jsonBlock(o, 2))),
        configs.map((c) => fold(`cfg:${c.revision}`, [head("config", c), " ",
          chip("topology", c.topology ?? "—"), chip("interaction", c.interaction ?? "—"),
          chip("decision", c.decision ?? "—"), chip("policy", c.control_policy ?? "manual")], () => jsonBlock(c, 1))),
      ];
    });
  }

  // -- rendering: blackboard -----------------------------------------------------------------------

  function fillSelect(id, values, allLabel) {
    const select = $(id);
    const keep = select.value;
    const sig = values.join("\u0000");
    if (select.dataset.sig === sig) return;
    select.dataset.sig = sig;
    select.replaceChildren(el("option", { value: "" }, allLabel), ...values.map((v) => el("option", { value: v }, v)));
    select.value = values.includes(keep) ? keep : "";
  }

  // The events up to the scrubber's position (all of them when live).
  function visibleEvents() {
    return isLive() ? view.events : view.events.filter((ev) => ev.seq <= view.scrubSeq);
  }

  function renderBlackboard() {
    const posts = list(proj("shared_state").posts).map((p) => ({
      key: `post:${p.post_id}`, seq: p.at_seq, time: p.timestamp, author: p.author_id, kind: p.author_kind,
      topic: p.topic ?? "", phase: p.phase_id, body: p.body ?? "", tags: list(p.tags), direct: null,
    }));
    const withDirect = $("bb-direct").checked;
    const direct = !withDirect ? [] : visibleEvents().filter((ev) => ev.type === "message.sent").map((ev) => ({
      key: `msg:${ev.seq}`, seq: ev.seq, time: ev.timestamp, author: ev.payload.from_id, kind: ev.payload.from_kind,
      topic: "", phase: ev.phase_id, body: ev.payload.body ?? "", tags: [],
      direct: list(ev.payload.recipients).length ? list(ev.payload.recipients).join(", ") : compact(ev.payload.to ?? "?"),
    }));
    const all = posts.concat(direct).sort((a, b) => (a.seq || 0) - (b.seq || 0));
    fillSelect("bb-topic", [...new Set(posts.map((p) => p.topic).filter(Boolean))].sort(), "all topics");
    fillSelect("bb-author", [...new Set(all.map((p) => String(p.author)))].sort(), "all authors");
    const needle = $("bb-search").value.trim().toLowerCase();
    const topic = $("bb-topic").value;
    const author = $("bb-author").value;
    const newest = $("bb-newest").checked;
    let shown = all.filter((p) =>
      (!topic || p.topic === topic) && (!author || String(p.author) === author) &&
      (!needle || `${p.body} ${p.topic} ${p.author}`.toLowerCase().includes(needle)));
    if (newest) shown = shown.slice().reverse();

    paint("bb-posts", [shown, all.length], () => {
      if (!all.length) return empty("The blackboard is empty. Agents write here with blackboard.post.");
      if (!shown.length) return empty("No message matches the filter.");
      return shown.map((p) => el("article", { class: `post${p.direct ? " post-direct" : ""}` },
        el("header", {},
          authorTag(p.author, p.kind),
          p.direct ? el("span", { class: "muted small" }, `direct → ${p.direct}`) : null,
          p.topic ? el("span", { class: "topic" }, p.topic) : null,
          p.tags.map((t) => el("span", { class: "topic" }, `#${compact(t)}`)),
          el("span", { class: "grow" }),
          has(p.phase) ? el("span", { class: "muted small" }, p.phase) : null,
          el("span", { class: "muted small", title: p.time ?? "" }, clock(p.time)),
          seqLink(p.seq)),
        el("p", { class: "body" }, p.body)));
    });
  }

  // -- rendering: events ---------------------------------------------------------------------------

  const family = (ev) => String(ev.type).split(".")[0];
  const SUBJECT_KEYS = ["primitive", "agent_id", "candidate_id", "hypothesis_id", "topic", "protocol", "graph",
    "state", "outcome", "accepted", "selected_candidate_id", "error_code", "code", "kind", "to"];
  const TEXT_KEYS = ["reason", "rationale", "body", "text", "summary", "statement", "note"];

  // One line per event, from whichever well-known payload fields it carries.
  function summarize(ev) {
    const p = dict(ev.payload);
    const bits = SUBJECT_KEYS.filter((k) => has(p[k])).map((k) => `${k}=${compact(p[k])}`);
    const textKey = TEXT_KEYS.find((k) => typeof p[k] === "string" && p[k]);
    if (textKey) bits.push(p[textKey].replace(/\s+/g, " "));
    if (!bits.length) bits.push(JSON.stringify(p));
    const line = bits.join("  ");
    return line.length <= 400 ? line : `${line.slice(0, 397)}…`;
  }

  function eventRow(ev) {
    const cached = view.eventRows.get(ev.seq);
    if (cached) return cached;
    const bad = ev.type === "primitive.rejected" || ev.type === "message.denied";
    const row = el("details", { class: `ev${bad ? " ev-bad" : ""}${isNoise(ev) ? " ev-noise" : ""}` },
      el("summary", {},
        el("span", { class: "ev-seq" }, ev.seq),
        el("span", { class: "ev-time", title: ev.timestamp ?? "" }, clock(ev.timestamp)),
        el("span", { class: `ev-type fam-${family(ev)}` }, ev.type),
        el("span", { class: "ev-who" }, who(ev.actor)),
        el("span", { class: "ev-text" }, summarize(ev))));
    let built = false;
    row.addEventListener("toggle", () => {
      if (!row.open || built) return;
      built = true;
      const p = dict(ev.payload);
      row.append(el("div", { class: "ev-body" },
        kv([
          ["event", el("span", { class: "mono" }, ev.event_id ?? "")],
          ["time", ev.timestamp],
          ["by", who(ev.actor)],
          ["phase", ev.phase_id],
          ["caused by", ev.cause && el("span", { class: "mono" }, ev.cause)],
        ]),
        TEXT_KEYS.filter((k) => typeof p[k] === "string" && p[k].length > 80)
          .map((k) => [el("h4", {}, k), el("p", { class: "body" }, p[k])]),
        el("h4", {}, "payload"),
        el("div", { class: "json" }, jsonTree(p, null, 2)),
        el("div", { class: "row" },
          el("button", { type: "button", class: "mini", onclick: () => scrubToSeq(ev.seq).catch(showError) }, "show the run as of this event"),
          copyButton(() => JSON.stringify(ev, null, 2), "copy event JSON"))));
    });
    view.eventRows.set(ev.seq, row);
    return row;
  }

  function matchingEvents() {
    const needle = $("ev-search").value.trim().toLowerCase();
    const group = $("ev-group").value;
    const noise = $("ev-noise").checked;
    return view.events.filter((ev) =>
      (noise || !isNoise(ev)) && (!group || family(ev) === group) &&
      (!needle || `${ev.type} ${who(ev.actor)} ${ev.phase_id ?? ""} ${JSON.stringify(ev.payload)}`.toLowerCase().includes(needle)));
  }

  function renderEvents() {
    fillSelect("ev-group", [...new Set(view.events.map(family))].sort(), "all events");
    const matching = matchingEvents();
    const oldest = $("ev-oldest").checked;
    const ordered = oldest ? matching : matching.slice().reverse();
    const shown = ordered.slice(0, view.eventShown);
    const rows = shown.map((ev) => {
      const row = eventRow(ev);
      row.classList.toggle("ev-future", !isLive() && ev.seq > view.scrubSeq);
      row.classList.toggle("ev-at", !isLive() && ev.seq === view.scrubSeq);
      return row;
    });
    $("feed").replaceChildren(...rows);
    if (!rows.length) $("feed").append(empty(view.events.length ? "No event matches the filter." : "No events yet."));
    const first = view.events.length ? view.events[0].seq : 0;
    $("ev-count").textContent = `${shown.length} of ${matching.length} shown` +
      (first > 1 ? ` · log loaded from seq ${first}` : "");
    $("ev-more").hidden = ordered.length <= shown.length;
    $("ev-more").textContent = `Show ${Math.min(EVENT_RENDER, ordered.length - shown.length)} more`;
  }

  function setAllEvents(open) {
    for (const row of $("feed").querySelectorAll("details.ev")) row.open = open;
  }

  // -- rendering: agents ---------------------------------------------------------------------------

  function renderAgents() {
    paint("ag-roster", [proj("roster").agents], () => {
      const agents = dict(proj("roster").agents);
      const ids = Object.keys(agents).sort();
      if (!ids.length) return empty("No agents spawned.");
      return ids.map((id) => {
        const a = agents[id];
        const settings = dict(a.resolved_settings);
        const options = dict(a.options);
        return fold(`agent:${id}`, [
          authorTag(id, "swarm_agent"), " ", pill(a.status ?? "?"), has(a.health) ? pill(a.health) : null, " ",
          chip("harness", a.harness ?? "?"), chip("model", a.model ?? "?"),
          has(a.effort) ? chip("effort", a.effort) : null, has(a.role) ? chip("role", a.role) : null,
          has(a.session_id) ? chip("session", a.session_id) : null,
        ], () => [
          kv([
            ["session", a.session_id && el("span", {}, el("code", {}, a.session_id), " ", el("span", { class: "muted small" }, `attach: hc attach ${a.session_id}`))],
            ["working dir", settings.cwd ?? options.cwd],
            ["permission profile", settings.permission_profile ?? options.permission_profile],
            ["harness version", settings.harness_version],
            ["resolved model", settings.resolved_model],
            ["resolved effort", settings.resolved_effort],
            ["launch command", list(settings.argv).length ? el("code", {}, list(settings.argv).join(" ")) : null],
            ["spawned", has(a.spawned_at_seq) ? seqLink(a.spawned_at_seq) : null],
            ["last change", has(a.updated_at_seq) ? seqLink(a.updated_at_seq) : null],
            ["restarts", String(a.restarts ?? 0)],
          ]),
          has(options.task_prompt) ? fold(`agent:${id}:task`, "task prompt", () => el("p", { class: "body" }, options.task_prompt)) : null,
          has(options.system_prompt) ? fold(`agent:${id}:sys`, "system prompt", () => el("p", { class: "body" }, options.system_prompt)) : null,
          fold(`agent:${id}:settings`, "resolved launch settings", () => jsonBlock(settings, 2)),
          fold(`agent:${id}:caps`, "harness capabilities", () => jsonBlock(a.capability_descriptor ?? {}, 1)),
          list(a.pairing_history).length ? fold(`agent:${id}:pairings`, `pairing history (${list(a.pairing_history).length})`, () =>
            table(["seq", "harness", "model", "effort", "reason"], list(a.pairing_history).map((p) =>
              [seqLink(p.at_seq), p.harness ?? "", p.model ?? "", p.effort ?? "", p.reason ?? ""]))) : null,
        ]);
      });
    });

    const some = (v) => Object.keys(dict(v)).length > 0 || list(v).length > 0;
    paint("ag-health", [sansSeq(proj("health"))], () => {
      const { run_id: _run, ...health } = sansSeq(proj("health"));
      const parts = Object.entries(health).filter(([, v]) => some(v));
      if (!parts.length) return empty("No health check, probe or provider limit recorded.");
      return parts.map(([k, v]) => fold(`health:${k}`, `${k} (${Object.keys(v).length})`, () => jsonBlock(v, 2)));
    });
    paint("ag-workspace", [sansSeq(proj("workspace"))], () => {
      const { run_id: _run, ...ws } = sansSeq(proj("workspace"));
      const parts = Object.entries(ws).filter(([, v]) => (v !== null && typeof v === "object" ? some(v) : has(v)));
      if (!parts.length) return empty("No git forest: agents work directly in the run's working directory.");
      return parts.map(([k, v]) => (v !== null && typeof v === "object"
        ? fold(`ws:${k}`, `${k} (${Object.keys(v).length})`, () => jsonBlock(v, 2))
        : kv([[k, String(v)]])));
    });
  }

  // -- stop a run ---------------------------------------------------------------------------------

  // The stop dialog: outcome (from the registry's enum), the candidate to record, a reason.
  function openStop(outcome = "aborted", candidateId = null) {
    const rs = proj("run_state");
    const spec = view.registry.get(TERMINATE);
    const param = spec ? spec.params.find((p) => p.name === "outcome") : null;
    const outcomes = param && param.enum ? param.enum : [outcome];
    const hints = { accepted: "finish and accept the result", aborted: "cancel or abandon the run" };
    $("stop-outcome").replaceChildren(...outcomes.map((o) =>
      el("option", { value: o }, hints[o] ? `${o} — ${hints[o]}` : o)));
    $("stop-outcome").value = outcomes.includes(outcome) ? outcome : outcomes[0];
    const decisions = list(proj("control").decisions);
    const latest = decisions[decisions.length - 1];
    const preferred = candidateId ?? rs.selected_candidate_id ?? (latest && latest.accepted ? latest.selected_candidate_id : null);
    const cands = Object.values(dict(proj("candidates").candidates));
    $("stop-candidate").replaceChildren(
      el("option", { value: "" }, "none (let the latest accepted decision stand)"),
      ...cands.map((c) => el("option", { value: c.candidate_id },
        `${c.candidate_id} · ${c.author_id ?? "?"} · ✓ ${Object.keys(dict(c.approvals)).length}`)));
    $("stop-candidate").value = preferred && cands.some((c) => c.candidate_id === preferred) ? preferred : "";
    $("stop-run-id").textContent = view.runId;
    $("stop-reason").value = "";
    $("stop-error").textContent = "";
    syncStopDialog();
    $("stop-dialog").showModal();
  }

  function syncStopDialog() {
    const accepted = $("stop-outcome").value === "accepted";
    $("stop-candidate-box").hidden = !accepted;
    $("stop-confirm").textContent = accepted ? "Accept & finish" : "Stop run";
    $("stop-confirm").className = accepted ? "ok" : "bad";
  }

  async function confirmStop() {
    const params = { outcome: $("stop-outcome").value };
    const reason = $("stop-reason").value.trim();
    if (reason) params.reason = reason;
    if (params.outcome === "accepted" && $("stop-candidate").value) params.selected_candidate_id = $("stop-candidate").value;
    try {
      const reply = await submit(envelope(TERMINATE, params));
      if (reply.status === "rejected") {
        $("stop-error").textContent = reply.reason || "rejected";
        return;
      }
      $("stop-dialog").close();
      refreshRuns().catch(() => {});
    } catch (err) {
      $("stop-error").textContent = err.message || String(err);
    }
  }

  // -- launch: define a run and start it ----------------------------------------------------------

  const LAUNCH_FIELDS = ["l-aim", "l-id", "l-mode", "l-cwd", "l-count", "l-harness", "l-model", "l-effort",
    "l-topology", "l-lead", "l-interaction", "l-decision", "l-policy", "l-permission", "l-config",
    "l-verifier-mode", "l-verifier-preset", "l-v-cmd", "l-v-metric", "l-v-direction",
    "l-v-path", "l-v-required", "l-v-min-rows", "l-v-allowed", "l-v-protected", "l-v-timeout"];

  // What this swarmhd can launch, and the defaults an empty form resolves to.
  async function loadChoices() {
    const plan = await rpc.call("run.plan", {});
    view.choices = plan.choices;
    const fill = (id, values) => $(id).replaceChildren(...list(values).map((v) => el("option", { value: v })));
    fill("l-harnesses", plan.choices.harnesses);
    fill("l-topologies", plan.choices.topologies);
    fill("l-interactions", plan.choices.interactions);
    fill("l-decisions", plan.choices.decisions);
    fill("l-policies", [...list(plan.choices.control_policies), "none"]);
    fill("l-permissions", plan.choices.permission_profiles);
    const cfg = plan.config;
    $("l-topology").placeholder = cfg.topology;
    $("l-interaction").placeholder = cfg.interaction;
    $("l-decision").placeholder = cfg.decision;
    $("l-policy").placeholder = cfg.control_policy ?? "none";
    $("l-permission").placeholder = plan.permission_profile;
    $("l-count").placeholder = String(cfg.agents.length);
    $("l-harness").placeholder = cfg.agents[0].harness;
    $("l-model").placeholder = cfg.agents[0].model;
    if (!$("l-cwd").value && !view.launchFor) $("l-cwd").value = plan.choices.default_working_dir || "";
    schedulePlan();
  }

  // Open the launch form: for a new run, or to configure and start an existing draft.
  let bypassOverride = null; // null inherits the config file until the checkbox is changed
  function openLaunch(runId = null) {
    bypassOverride = null;
    view.launchFor = runId;
    $("l-bypass").checked = false;
    $("l-permission").disabled = false;
    $("l-verifier-mode").value = "";
    $("l-v-network").checked = false;
    $("l-v-auto").checked = false;
    syncVerifierForm();
    const rs = runId ? proj("run_state") : {};
    $("l-title").textContent = runId ? `Configure & start ${runId}` : "New run";
    $("l-id").value = runId || "";
    $("l-lead").value = "";
    $("l-id").disabled = $("l-mode").disabled = $("l-cwd").disabled = Boolean(runId);
    $("l-draft").hidden = Boolean(runId);
    $("l-start").textContent = runId ? "Start run" : "Create & start";
    if (runId) {
      $("l-aim").value = rs.aim || "";
      $("l-mode").value = rs.approval_mode || "";
      $("l-cwd").value = rs.working_dir || "";
    } else if (!$("l-cwd").value && view.choices) {
      $("l-cwd").value = view.choices.default_working_dir || "";
    }
    $("l-steps").replaceChildren();
    $("l-error").textContent = "";
    showScreen("launch");
    schedulePlan();
  }

  // The settings a run was launched with, as a config file `run.plan` resolves to the same launch.
  // Per-run values (prompts, working directory) are left out so they are rebuilt for the new run.
  function cloneConfig(config) {
    const out = {};
    for (const key of ["topology", "topology_config", "interaction", "decision", "control_policy",
      "control_policy_config", "evaluators", "interaction_config", "decision_config"]) {
      const value = config[key];
      if (value == null || (typeof value === "object" && !Object.keys(value).length)) continue;
      out[key] = value;
    }
    if (!config.control_policy) out.control_policy = null;
    const perRun = new Set(["system_prompt", "task_prompt", "cwd"]);
    const profiles = new Set(list(config.agents).map((a) => dict(a.options).permission_profile));
    if (profiles.size === 1) {
      perRun.add("permission_profile");
      const [profile] = profiles;
      if (profile) out.permission_profile = profile;
    }
    out.agents = list(config.agents).map((agent) => {
      const spec = {};
      for (const [key, value] of Object.entries(agent)) {
        if (key === "options" || value == null || value === "") continue;
        if (typeof value === "object" && !Object.keys(value).length) continue;
        spec[key] = value;
      }
      const options = Object.fromEntries(Object.entries(dict(agent.options)).filter(([key]) => !perRun.has(key)));
      if (Object.keys(options).length) spec.options = options;
      return spec;
    });
    return out;
  }

  // New run with the same aim, approval mode, working directory and configuration as this one.
  function cloneRun() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const configs = list(ctrl.configs);
    const config = configs.find((c) => c.revision === ctrl.approved_config_revision) ?? configs[configs.length - 1];
    const source = view.runId;
    const statement = latestObjective(rs, ctrl).statement || rs.aim || "";
    openLaunch(null);
    $("l-title").textContent = `New run (clone of ${source})`;
    for (const id of LAUNCH_FIELDS) $(id).value = "";
    $("l-aim").value = statement;
    $("l-mode").value = rs.approval_mode || "supervised";
    $("l-cwd").value = rs.working_dir || view.choices?.default_working_dir || "";
    $("l-agents").replaceChildren();
    $("l-roster-count").checked = true;
    $("l-roster-count").dispatchEvent(new Event("change", { bubbles: true }));
    $("l-file").value = "";
    $("l-config").value = config ? JSON.stringify(cloneConfig(config), null, 2) : "";
    $("l-verifier-mode").value = "";
    $("l-v-network").checked = false;
    $("l-v-auto").checked = false;
    syncVerifierForm();
    schedulePlan();
  }

  function agentRow(values = {}) {
    const input = (name, placeholder, listId) => el("input", {
      "data-k": name, placeholder, autocomplete: "off", list: listId, value: values[name] ?? "",
    });
    const row = el("div", { class: "agent-row" },
      input("agent_id", "id (generated)"), input("harness", "harness", "l-harnesses"),
      input("model", "model (harness default)"), input("effort", "effort", "l-efforts"),
      input("role", "role"), input("parent", "parent (hierarchy)"),
      el("button", { type: "button", class: "mini", title: "remove", onclick: () => { row.remove(); schedulePlan(); } }, "×"));
    return row;
  }

  function splitGlobs(text) {
    return String(text || "").split(",").map((s) => s.trim()).filter(Boolean);
  }

  function splitArgv(text) {
    const out = [];
    const re = /"([^"]*)"|'([^']*)'|(\S+)/g;
    let m;
    while ((m = re.exec(String(text || ""))) !== null) {
      out.push(m[1] ?? m[2] ?? m[3]);
    }
    return out;
  }

  function syncVerifierForm() {
    const mode = $("l-verifier-mode").value;
    const preset = $("l-verifier-preset").value || "script";
    const active = Boolean(mode);
    $("l-verifier-preset-box").hidden = !active;
    $("l-verifier-box").hidden = !active;
    if (!active) return;
    const isScript = preset === "script";
    $("l-v-script-box").hidden = !isScript;
    $("l-v-file-box").hidden = isScript;
    $("l-v-network-box").hidden = !isScript;
    $("l-v-auto-box").hidden = mode === "decision_only";
    $("l-v-min-rows-box").hidden = preset !== "csv";
    const labels = {
      json: ["output/result.json", "Required keys (comma-separated)", "optional, e.g. answer, confidence"],
      csv: ["output/submission.csv", "Required columns (comma-separated)", "optional, e.g. id, prediction"],
      markdown: ["output/report.md", "Required headings (comma-separated)", "optional, e.g. Summary, Results"],
      file: ["output/result.txt", "Required items (unused for file check)", "not needed for file presence"],
    };
    const [pathPh, reqLabel, reqPh] = labels[preset] || labels.json;
    $("l-v-path").placeholder = pathPh;
    $("l-v-required-label").textContent = reqLabel;
    $("l-v-required").placeholder = reqPh;
    $("l-v-required").disabled = preset === "file";
  }

  function buildVerifierOverride() {
    const mode = $("l-verifier-mode").value;
    if (!mode) return null;
    const preset = $("l-verifier-preset").value || "script";
    const timeoutRaw = Number($("l-v-timeout").value);
    const timeout = Number.isFinite(timeoutRaw) && timeoutRaw > 0 ? timeoutRaw : 30;
    const allowed = splitGlobs($("l-v-allowed").value);
    const protectedPaths = splitGlobs($("l-v-protected").value);
    const scoring = { policy: "all_required" };
    const checks = [];
    if (preset === "script") {
      const argv = splitArgv($("l-v-cmd").value);
      const isPy = argv.length >= 2 && /^(?:python|python3|sh|bash)$/.test(argv[0]);
      const scriptPath = isPy ? argv[1] : (argv[0] || "eval/score.py");
      const scriptArgs = isPy ? argv.slice(2) : argv.slice(1);
      const check = {
        id: "01_script",
        kind: "script.run",
        script: scriptPath,
      };
      if (scriptArgs.length) check.args = scriptArgs;
      if ($("l-v-network").checked) check.allow_network = true;
      checks.push(check);
      const metric = $("l-v-metric").value.trim();
      if (metric) {
        scoring.primary_metric = metric;
        scoring.primary_metric_direction = $("l-v-direction").value || "maximize";
      }
    } else {
      const defaults = { json: "output/result.json", csv: "output/submission.csv", markdown: "output/report.md", file: "output/result.txt" };
      const path = $("l-v-path").value.trim() || defaults[preset] || "output/result.json";
      checks.push({ id: "01_exists", kind: "file.exists", path });
      const reqItems = splitGlobs($("l-v-required").value);
      if (preset === "json") {
        checks.push({ id: "02_valid_json", kind: "json.valid", path });
        reqItems.forEach((key, idx) => {
          checks.push({ id: `03_key_${idx + 1}`, kind: "json.has_key", path, key });
        });
      } else if (preset === "csv") {
        if (reqItems.length) checks.push({ id: "02_headers", kind: "csv.headers", path, headers: reqItems });
        const minRowsRaw = Number($("l-v-min-rows").value);
        const minRows = Number.isFinite(minRowsRaw) && minRowsRaw >= 0 && $("l-v-min-rows").value.trim() !== "" ? minRowsRaw : 1;
        checks.push({ id: "03_row_count", kind: "csv.row_count", path, min: minRows });
      } else if (preset === "markdown") {
        if (reqItems.length) checks.push({ id: "02_headings", kind: "markdown.required_headings", path, headings: reqItems });
      }
    }
    const profile = {
      schema_version: 1,
      id: `ui_${preset}_verifier`,
      version: 1,
      allowed_paths: allowed,
      protected_paths: protectedPaths,
      scoring,
      limits: { max_files: 200, max_file_bytes: 2097152, timeout_seconds: timeout },
      artifact_checks: checks,
    };
    const evaluator = { evaluator_id: "eval:deterministic", usage: mode, profile };
    const checkpointTriggers = mode !== "decision_only" && $("l-v-auto").checked
      ? { enabled: true, events: ["candidate.published", "tree.merged"], debounce_seconds: 10, skip_unchanged: true }
      : null;
    return { evaluator, checkpointTriggers };
  }

  function launchOverrides() {
    const over = {};
    const put = (key, id) => {
      const v = $(id).value.trim();
      if (v) over[key] = v;
    };
    if ($("l-roster-list").checked) {
      const agents = [];
      for (const row of $("l-agents").querySelectorAll(".agent-row")) {
        const spec = {};
        for (const input of row.querySelectorAll("input")) {
          if (input.value.trim()) spec[input.dataset.k] = input.value.trim();
        }
        if (Object.keys(spec).length) agents.push(spec);
      }
      if (agents.length) over.agents = agents;
    } else {
      if ($("l-count").value.trim()) over.count = Number($("l-count").value);
      put("harness", "l-harness");
      put("model", "l-model");
      put("effort", "l-effort");
    }
    put("topology", "l-topology");
    put("lead", "l-lead");
    put("interaction", "l-interaction");
    put("decision", "l-decision");
    put("control_policy", "l-policy");
    if (bypassOverride !== null) over.bypass_permissions = bypassOverride;
    if (!bypassOverride) put("permission_profile", "l-permission");
    const verifier = buildVerifierOverride();
    if (verifier) {
      over.evaluators = [verifier.evaluator];
      if (verifier.checkpointTriggers) over.checkpoint_triggers = verifier.checkpointTriggers;
    }
    return over;
  }

  function syncLeadSelector(cfg, resolvedLead) {
    const showLead = cfg.topology === "hierarchy" || cfg.topology === "star" ||
      cfg.interaction === "delegation" || cfg.decision === "delegated";
    $("l-lead-box").hidden = !showLead;
    const select = $("l-lead");
    const current = select.value;
    const ids = list(cfg.agents).map((a) => String(a.agent_id));
    const defaultLabel = ids.length ? `auto (${ids[0]})` : "auto (first agent)";
    const opts = [
      el("option", { value: "" }, defaultLabel),
      ...ids.map((id) => el("option", { value: id }, id)),
    ];
    select.replaceChildren(...opts);
    if (current && ids.includes(current)) {
      select.value = current;
    } else if (current && !ids.includes(current)) {
      select.value = "";
    }
    select.title = resolvedLead ? `Resolved orchestrator / lead: ${resolvedLead}` : "";
  }

  function formatTopologySummary(cfg, resolvedLead) {
    const tc = dict(cfg.topology_config);
    if (cfg.topology === "hierarchy") {
      const parents = dict(tc.parents);
      const byParent = new Map();
      for (const [child, parent] of Object.entries(parents)) {
        if (!byParent.has(parent)) byParent.set(parent, []);
        byParent.get(parent).push(child);
      }
      const parts = [...byParent.entries()].map(([p, kids]) => `${p} → ${kids.sort().join(", ")}`);
      const rootTag = resolvedLead ? `Orchestrator: ${resolvedLead}` : "Hierarchy";
      return parts.length ? `${rootTag}  |  ${parts.join("  ;  ")}` : rootTag;
    }
    if (cfg.topology === "star") {
      const hub = tc.hub || resolvedLead || "?";
      const spokes = list(cfg.agents).map((a) => a.agent_id).filter((id) => id !== hub);
      return `Hub: ${hub}  →  Spokes: ${spokes.join(", ") || "(none)"}`;
    }
    if (cfg.topology === "linear" && Array.isArray(tc.stages)) {
      return `Stages: ${tc.stages.map((s) => (Array.isArray(s) ? s.join("+") : String(s))).join(" → ")}`;
    }
    if (cfg.topology === "sparse" && Array.isArray(tc.edges)) {
      return `Edges: ${tc.edges.map((e) => `${e[0]}→${e[1]}`).join(", ")}`;
    }
    return null;
  }

  function launchRunId() {
    if (view.launchFor) return view.launchFor;
    return $("l-id").value.trim() || null;
  }

  const planRequest = (runId) => ({
    run_id: runId || "<run-id>",
    aim: $("l-aim").value.trim(),
    working_dir: $("l-cwd").value.trim() || null,
    config_text: $("l-config").value,
    overrides: launchOverrides(),
  });

  let planTimer = null;
  let planGen = 0;
  let lastPlan = null;
  let probeGen = 0;
  const launchProbe = { sig: "", pending: false, results: new Map(), summary: null, error: null };

  function probeRosterSignature(plan) {
    const cfg = dict(plan && plan.config);
    const wd = (plan && plan.working_dir) || $("l-cwd").value.trim() || "";
    const agents = list(cfg.agents).map((a) => ({
      agent_id: a.agent_id || "",
      harness: a.harness || "",
      model: a.model || "",
      effort: a.effort || "",
    }));
    return JSON.stringify({ wd, agents });
  }

  function renderProbeSummary(currentSig) {
    const elSummary = $("l-probe-summary");
    if (!elSummary) return;
    if (launchProbe.pending) {
      elSummary.textContent = "Probing agents…";
      return;
    }
    if (launchProbe.error) {
      elSummary.textContent = `Probe error: ${launchProbe.error}`;
      return;
    }
    if (!launchProbe.summary) {
      elSummary.textContent = "";
      return;
    }
    const s = launchProbe.summary;
    const stale = currentSig && launchProbe.sig !== currentSig ? " (stale)" : "";
    const parts = [];
    if (s.ready) parts.push(`${s.ready} ready`);
    if (s.degraded) parts.push(`${s.degraded} degraded`);
    if (s.unreachable) parts.push(`${s.unreachable} unreachable`);
    elSummary.textContent = `${parts.join(" · ") || "probed"}${stale}`;
  }

  function probeStatusCell(agentId, currentSig) {
    if (launchProbe.pending && launchProbe.sig === currentSig) {
      return el("span", { class: "probe-cell" },
        el("span", { class: "dot dot-info" }), "probing…");
    }
    const res = launchProbe.results.get(agentId);
    if (!res) return el("span", { class: "muted small" }, "not probed");
    const stale = launchProbe.sig !== currentSig;
    const dotCls = res.verdict === "ready" ? "dot-on" : res.verdict === "degraded" ? "dot-wait" : "dot-off";
    const latency = typeof res.latency_ms === "number" ? ` ${res.latency_ms}ms` : "";
    const tip = [
      res.resolved_model ? `model: ${res.resolved_model}` : "",
      res.error_kind ? `error: ${res.error_kind}` : "",
      res.detail || "",
    ].filter(Boolean).join(" — ");
    const detailText = res.verdict !== "ready"
      ? [res.error_kind ? `[${res.error_kind}]` : "", res.detail || ""].filter(Boolean).join(" ")
      : "";
    return el("div", { class: stale ? "probe-wrap probe-stale" : "probe-wrap", title: tip },
      el("span", { class: "probe-cell" },
        el("span", { class: `dot ${dotCls}` }),
        el("span", { class: "mono small" }, `${res.verdict}${latency}${stale ? " · stale" : ""}`)),
      detailText ? el("div", { class: "probe-detail muted small" }, detailText) : null);
  }

  function renderLaunchPreview(plan) {
    if (!plan) return;
    const cfg = plan.config;
    const currentSig = probeRosterSignature(plan);
    renderProbeSummary(currentSig);
    const resolvedLead = plan.lead ?? null;
    syncLeadSelector(cfg, resolvedLead);
    if (!$("l-decision").value.trim()) $("l-decision").placeholder = cfg.decision;
    const diags = list(plan.diagnostics);
    const hasErrors = diags.some((d) => d.severity === "error");
    $("l-start").disabled = hasErrors;
    const rules = list(dict(cfg.control_policy_config).rules);
    const parentsMap = dict(dict(cfg.topology_config).parents);
    const showParentCol = cfg.topology === "hierarchy";
    const topoSummary = formatTopologySummary(cfg, resolvedLead);
    const diagBox = diags.length
      ? el("div", { class: "diags" }, diags.map((d) =>
          el("div", { class: `diag-banner ${d.severity === "error" ? "diag-error" : "diag-warn"}` },
            el("div", {}, pill(d.severity, d.severity === "error" ? "off" : "wait"), " ", d.message),
            d.suggestion ? el("div", { class: "diag-hint" }, `Hint: ${d.suggestion}`) : null)))
      : null;
    const showLeadChip = resolvedLead && (
      cfg.topology === "hierarchy" || cfg.topology === "star" ||
      cfg.interaction === "delegation" || cfg.decision === "delegated"
    );
    const sources = dict(plan.field_sources);
    const tagged = (val, key) => (sources[key] ? `${val} [${sources[key]}]` : String(val));
    $("l-preview").replaceChildren(
      diagBox,
      el("div", { class: "chips" },
        chip("agents", cfg.agents.length), chip("topology", tagged(cfg.topology, "topology")),
        showLeadChip ? chip("orchestrator", resolvedLead) : null,
        chip("interaction", tagged(cfg.interaction, "interaction")),
        chip("decision", tagged(cfg.decision, "decision")),
        chip("policy", tagged(cfg.control_policy ?? "none (manual)", "control_policy")),
        chip("permissions", plan.permission_profile),
        chip("approval", $("l-mode").value || "supervised"),
        list(cfg.evaluators).length ? chip("evaluators", list(cfg.evaluators).map((e) => (e.usage ? `${e.evaluator_id ?? "?"} (${e.usage})` : (e.evaluator_id ?? "?"))).join(", ")) : null,
        dict(dict(cfg.control_policy_config).checkpoint_triggers).enabled ? chip("checkpoints", "auto") : null),
      topoSummary ? el("div", { class: "topo-summary" }, topoSummary) : null,
      table(
        showParentCol
          ? ["agent", "harness", "model", "effort", "role", "parent", "readiness"]
          : ["agent", "harness", "model", "effort", "role", "readiness"],
        cfg.agents.map((a) => {
          const base = [authorTag(a.agent_id, "swarm_agent"), a.harness ?? "", a.model ?? "", a.effort ?? "", a.role ?? ""];
          if (showParentCol) base.push(parentsMap[a.agent_id] ?? "(root)");
          base.push(probeStatusCell(a.agent_id, currentSig));
          return base;
        })
      ),
      rules.length ? fold("launch:rules", `control policy rules (${rules.length})`, () =>
        table(["rule", "on event", "when", "then"], rules.map((r) => [
          r.name ?? "?", el("code", {}, r.event_type ?? ""),
          Object.entries(dict(r.when)).map(([k, v]) => el("div", { class: "mono small" }, `${k} = ${compact(v)}`)),
          list(r.actions).map((a) => el("div", { class: "mono small" }, actionText(a))),
        ]), "rules")) : null,
      fold("launch:config", "full configuration (config.propose parameters)", () => jsonBlock(cfg, 1)));
  }

  async function probeLaunchAgents() {
    if (!rpc.ready) return;
    if (!lastPlan) await previewPlan();
    if (!lastPlan || !list(dict(lastPlan.config).agents).length) return;
    const plan = lastPlan;
    const sig = probeRosterSignature(plan);
    const gen = ++probeGen;
    const btn = $("l-probe");
    launchProbe.sig = sig;
    launchProbe.pending = true;
    launchProbe.error = null;
    if (btn) btn.disabled = true;
    renderLaunchPreview(plan);
    try {
      const wd = plan.working_dir || $("l-cwd").value.trim() || undefined;
      const params = {
        agents: list(plan.config.agents),
        live: true,
        timeout_s: 30,
      };
      if (wd) params.working_dir = wd;
      const res = await rpc.call("agents.probe", params, 45000);
      if (gen !== probeGen) return;
      launchProbe.results = new Map();
      for (const item of list(res.agents)) {
        launchProbe.results.set(String(item.agent_id), item);
      }
      launchProbe.summary = dict(res.summary);
      launchProbe.pending = false;
      renderLaunchPreview(lastPlan);
      toast(
        res.ok
          ? `All ${res.summary.total} agent(s) ready (${res.wall_ms}ms)`
          : `${res.summary.unreachable} agent(s) unreachable — inspect readiness column`,
        res.ok ? "ok" : "bad",
      );
    } catch (err) {
      if (gen !== probeGen) return;
      launchProbe.pending = false;
      launchProbe.error = err.message || String(err);
      renderLaunchPreview(lastPlan);
      toast(`Agent probe failed: ${launchProbe.error}`, "bad");
    } finally {
      if (gen === probeGen && btn) btn.disabled = false;
    }
  }

  function schedulePlan() {
    clearTimeout(planTimer);
    planTimer = setTimeout(() => previewPlan().catch(() => {}), PLAN_DEBOUNCE_MS);
  }

  // The resolved launch, as swarmhd would receive it: what the buttons below will submit.
  async function previewPlan() {
    if (view.screen !== "launch" || !rpc.ready) return;
    const gen = ++planGen;
    let plan;
    try {
      plan = await rpc.call("run.plan", planRequest(launchRunId()));
    } catch (err) {
      if (gen !== planGen) return;
      if ($("l-lead").value && /lead\/orchestrator/i.test(String(err.message || err))) {
        $("l-lead").value = "";
        return previewPlan();
      }
      $("l-error").textContent = err.message || String(err);
      $("l-preview").classList.add("stale");
      return;
    }
    if (gen !== planGen) return;
    $("l-error").textContent = "";
    $("l-preview").classList.remove("stale");
    $("l-bypass").checked = bypassOverride ?? Boolean(plan.bypass_permissions);
    $("l-permission").disabled = $("l-bypass").checked;
    lastPlan = plan;
    renderLaunchPreview(plan);
  }

  function launchStep(text, tone = "") {
    $("l-steps").append(el("li", { class: tone }, text));
  }

  async function launchSubmit(runId, primitive, params) {
    const reply = await rpc.call("command.submit", { envelope: envelope(primitive, params, "command", runId) });
    const ok = reply.status === "accepted";
    launchStep(`${primitive}: ${reply.status}${reply.reason ? ` — ${reply.reason}` : ""}`, ok ? "ok" : "bad");
    if (!ok) throw new Error(`${primitive} was ${reply.status}${reply.reason ? `: ${reply.reason}` : ""}`);
    return reply;
  }

  // The same sequence as `swarmh new` + `swarmh start`: create, propose objective and config,
  // approve both (unless the run's approval mode already did).
  async function launch(start) {
    $("l-steps").replaceChildren();
    $("l-error").textContent = "";
    const existing = view.launchFor;
    const aim = $("l-aim").value.trim();
    if (!aim) throw new Error("the aim is empty");
    const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
    const runId = launchRunId() || `run_${stamp}_${crypto.getRandomValues(new Uint16Array(1))[0].toString(16)}`;
    // Resolve first: a bad config must fail before anything is created.
    const plan = await rpc.call("run.plan", planRequest(runId));
    const blocking = list(plan.diagnostics).filter((d) => d.severity === "error");
    if (blocking.length) {
      throw new Error(blocking.map((d) => `${d.message}${d.suggestion ? ` (${d.suggestion})` : ""}`).join("; "));
    }
    if (!existing) {
      const params = { aim };
      if ($("l-mode").value) params.approval_mode = $("l-mode").value;
      if ($("l-cwd").value.trim()) params.working_dir = $("l-cwd").value.trim();
      await launchSubmit(runId, CREATE, params);
    }
    if (start) {
      let control = (await rpc.call("run.snapshot", { run_id: runId })).projections.control;
      const objectives = list(control.objectives);
      let objectiveRev;
      if (objectives.length) {
        objectiveRev = objectives[objectives.length - 1].revision;
      } else {
        const reply = await launchSubmit(runId, OBJECTIVE_PROPOSE, { statement: plan.statement });
        objectiveRev = dict(reply.result).revision ?? 1;
      }
      const cfgReply = await launchSubmit(runId, CONFIG_PROPOSE, plan.config);
      const configRev = dict(cfgReply.result).revision ?? 1;
      control = (await rpc.call("run.snapshot", { run_id: runId })).projections.control;
      if (control.approved_objective_revision !== objectiveRev) {
        await launchSubmit(runId, OBJECTIVE_APPROVE, { revision: objectiveRev });
      }
      if (control.approved_config_revision !== configRev) {
        await launchSubmit(runId, CONFIG_APPROVE, { revision: configRev });
      }
    }
    toast(start ? `${runId} started` : `${runId} created as a draft`, "ok");
    view.launchFor = null;
    if (!existing) $("l-aim").value = "";
    $("l-id").value = "";
    await attach(runId);
  }

  function runLaunch(start) {
    const buttons = [$("l-start"), $("l-draft")];
    for (const b of buttons) b.disabled = true;
    launch(start)
      .catch((err) => {
        $("l-error").textContent = err.message || String(err);
        refreshRuns().catch(() => {});
      })
      .finally(() => { for (const b of buttons) b.disabled = false; });
  }

  // -- wiring ------------------------------------------------------------------------------------

  $("login-form").addEventListener("submit", (e) => {
    e.preventDefault();
    view.token = $("token").value.trim();
    $("token").value = "";
    connect();
  });
  $("refresh-runs").addEventListener("click", () => refreshRuns().catch(showError));
  $("run-filter").addEventListener("input", renderRuns);
  $("open-launch").addEventListener("click", () => openLaunch());
  $("launch-form").addEventListener("submit", (e) => {
    e.preventDefault();
    runLaunch(true);
  });
  $("l-draft").addEventListener("click", () => {
    if ($("launch-form").reportValidity()) runLaunch(false);
  });
  $("l-probe").addEventListener("click", () => probeLaunchAgents());
  $("l-bypass").addEventListener("change", () => {
    bypassOverride = $("l-bypass").checked;
    $("l-permission").disabled = $("l-bypass").checked;
    schedulePlan();
  });
  for (const id of LAUNCH_FIELDS) {
    $(id).addEventListener("input", schedulePlan);
    if ($(id).tagName === "SELECT") $(id).addEventListener("change", schedulePlan);
  }
  for (const id of ["l-verifier-mode", "l-verifier-preset"]) {
    $(id).addEventListener("change", () => {
      syncVerifierForm();
      schedulePlan();
    });
  }
  for (const id of ["l-v-network", "l-v-auto"]) {
    $(id).addEventListener("change", schedulePlan);
  }
  $("l-v-export").addEventListener("click", () => {
    const v = buildVerifierOverride();
    if (!v) return;
    let base = {};
    const existingText = $("l-config").value.trim();
    if (existingText) {
      try { base = JSON.parse(existingText); } catch { base = {}; }
    }
    base.evaluators = [v.evaluator];
    if (v.checkpointTriggers) {
      base.control_policy_config = { ...dict(base.control_policy_config), checkpoint_triggers: v.checkpointTriggers };
    }
    $("l-config").value = JSON.stringify(base, null, 2);
    $("l-verifier-mode").value = "";
    syncVerifierForm();
    schedulePlan();
    toast("Copied verifier profile into Config file for custom editing", "ok");
  });
  for (const id of ["l-roster-count", "l-roster-list"]) {
    $(id).addEventListener("change", () => {
      const rows = $("l-roster-list").checked;
      $("l-list-box").hidden = !rows;
      $("l-count-box").hidden = rows;
      if (rows && !$("l-agents").children.length) $("l-agents").append(agentRow(), agentRow());
      schedulePlan();
    });
  }
  $("l-agents").addEventListener("input", schedulePlan);
  $("l-add-agent").addEventListener("click", () => {
    $("l-agents").append(agentRow());
    schedulePlan();
  });
  $("l-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    $("l-config").value = await file.text();
    schedulePlan();
  });
  $("l-clear-config").addEventListener("click", () => {
    $("l-config").value = "";
    $("l-file").value = "";
    schedulePlan();
  });
  $("stop-outcome").addEventListener("change", syncStopDialog);
  $("stop-cancel").addEventListener("click", () => $("stop-dialog").close());
  $("stop-form").addEventListener("submit", (e) => {
    e.preventDefault();
    confirmStop();
  });
  $("tabs").addEventListener("click", (e) => {
    const button = e.target.closest("button[data-tab]");
    if (button) setTab(button.dataset.tab);
  });
  $("prim").addEventListener("input", renderParamForm);
  $("preview").addEventListener("click", async () => {
    try {
      const res = await rpc.call("command.validate", { envelope: paletteEnvelope() });
      $("reply").textContent = JSON.stringify(res, null, 2);
    } catch (err) {
      showError(err);
    }
  });
  $("palette").addEventListener("submit", (e) => {
    e.preventDefault();
    try {
      submit(paletteEnvelope()).catch(showError);
    } catch (err) {
      showError(err);
    }
  });
  $("scrub").addEventListener("input", (e) => scrubTo(Number(e.target.value)).catch(showError));
  $("scrub-live").addEventListener("click", () => goLive().catch(showError));
  for (const id of ["bb-search", "bb-topic", "bb-author", "bb-direct", "bb-newest"]) {
    $(id).addEventListener("input", renderBlackboard);
  }
  for (const id of ["ev-search", "ev-group", "ev-noise", "ev-oldest"]) {
    $(id).addEventListener("input", () => {
      view.eventShown = EVENT_RENDER;
      renderEvents();
    });
  }
  $("ev-more").addEventListener("click", () => {
    view.eventShown += EVENT_RENDER;
    renderEvents();
  });
  // -- RSI 5D Pareto Frontier & Genomes view (M17) ------------------------------------------

  function renderRsiFrontier(data) {
    const d = dict(data);
    const cats = list(d.categories);
    const sel = $("rsi-category");
    const curCat = sel.value;
    sel.replaceChildren(
      el("option", { value: "" }, "all categories"),
      ...cats.map((c) => el("option", { value: String(c) }, String(c)))
    );
    if (cats.includes(curCat)) sel.value = curCat;

    const counts = dict(d.stage_counts);
    const summaryChips = [
      chip("genomes", list(d.genomes).length),
      chip("evaluated", list(d.frontier).length),
      chip("negative memory", list(d.negative_memory).length),
      ...Object.entries(counts).map(([k, v]) => chip(k, v)),
    ];
    $("rsi-summary").replaceChildren(...summaryChips);

    const activeEntries = Object.values(dict(d.active_by_category));
    if (!activeEntries.length) {
      $("rsi-active").replaceChildren(empty("No active RSI genomes yet. Run `swarmh rsi cycle` to propose and verify candidates."));
    } else {
      $("rsi-active").replaceChildren(
        table(
          ["category", "promoted default", "canary", "environment stamp", "action"],
          activeEntries.map((a) => {
            const pd = dict(a.promoted_default);
            const cn = dict(a.canary);
            const pdId = pd.genome_id ? String(pd.genome_id) : "builtin_default_v1";
            const cnId = cn.genome_id ? String(cn.genome_id) : "—";
            const stamp = pd.environment_fingerprint || cn.environment_fingerprint || "—";
            const rbBtn = pd.genome_id
              ? el("button", {
                  type: "button",
                  class: "mini",
                  onclick: async () => {
                    try {
                      await rpc.call("rsi.rollback", { genome_id: String(pd.genome_id), reason: "web_cockpit_rollback" });
                      toast(`Rolled back ${pd.genome_id}`, "ok");
                      refreshRsiFrontier();
                    } catch (err) {
                      showError(err);
                    }
                  },
                }, "Rollback")
              : el("span", { class: "muted small" }, "—");
            return [
              String(a.task_category || "general"),
              el("span", { class: "mono small" }, pdId),
              el("span", { class: "mono small" }, cnId),
              el("span", { class: "mono small" }, String(stamp)),
              rbBtn,
            ];
          }),
          "rsi-active-table"
        )
      );
    }

    const frontier = list(d.frontier);
    if (!frontier.length) {
      $("rsi-frontier").replaceChildren(empty("No 5D Pareto evaluations recorded yet."));
    } else {
      $("rsi-frontier").replaceChildren(
        table(
          ["genome", "category", "stage", "frontier", "pass%", "score", "cost $", "tools", "p50 ms", "stall%", "safety", "verdict"],
          frontier.map((p) => [
            el("span", { class: "mono small" }, String(p.genome_id || "?")),
            String(p.task_category || "general"),
            pill(String(p.stage || "?"), p.stage === "promoted_default" ? "on" : p.stage === "canary" ? "info" : p.stage === "rejected" || p.stage === "rolled_back" ? "off" : "wait"),
            p.pareto_frontier ? pill("pareto", "on") : pill("dominated", "dim"),
            `${(Number(p.pass_rate || 0) * 100).toFixed(0)}%`,
            Number(p.mean_verified_score || 0).toFixed(3),
            Number(p.mean_cost_usd || 0).toFixed(4),
            Number(p.mean_tool_calls || 0).toFixed(1),
            String(Math.round(Number(p.p50_wall_ms || 0))),
            `${(Number(p.stall_rate || 0) * 100).toFixed(0)}%`,
            Number(p.safety_violations || 0) === 0 ? pill("0", "on") : pill(String(p.safety_violations), "off"),
            el("span", { class: "mono small" }, String(p.verdict_code || "—")),
          ]),
          "rsi-frontier-table"
        )
      );
    }

    const genomes = list(d.genomes);
    if (!genomes.length) {
      $("rsi-genomes").replaceChildren(empty("No genomes registered yet."));
    } else {
      $("rsi-genomes").replaceChildren(
        table(
          ["genome", "category", "stage", "opening", "workspace", "policy", "env stamp"],
          genomes.map((g) => [
            el("span", { class: "mono small" }, String(g.genome_id || "?")),
            String(g.task_category || "general"),
            pill(String(g.stage || "?"), g.stage === "promoted_default" ? "on" : g.stage === "canary" ? "info" : g.stage === "rejected" || g.stage === "rolled_back" ? "off" : "wait"),
            el("span", { class: "mono small" }, String(g.opening || "—")),
            String(g.workspace_mode || "shared"),
            String(g.control_policy || "rule_table"),
            el("span", { class: "mono small" }, String(g.environment_fingerprint || "—")),
          ]),
          "rsi-genomes-table"
        )
      );
    }

    const neg = list(d.negative_memory);
    if (!neg.length) {
      $("rsi-negative").replaceChildren(empty("No rejected verdicts in negative memory."));
    } else {
      $("rsi-negative").replaceChildren(
        table(
          ["verdict", "genome", "tier", "failing dim", "reason"],
          neg.map((v) => [
            el("span", { class: "mono small" }, String(v.verdict_id || "?")),
            el("span", { class: "mono small" }, String(v.genome_id || "?")),
            String(v.tier || "?"),
            pill(String(v.failing_dimension || "—"), "off"),
            String(v.rejection_reason || "rejected"),
          ]),
          "rsi-negative-table"
        )
      );
    }
  }

  async function refreshRsiFrontier() {
    if (!rpc.ready) return;
    try {
      const cat = $("rsi-category").value.trim();
      const params = cat ? { task_category: cat } : {};
      const data = await rpc.call("rsi.frontier", params);
      renderRsiFrontier(data);
    } catch (err) {
      showError(err);
    }
  }

  $("rsi-toggle").addEventListener("click", () => {
    if (view.screen === "rsi") {
      if (view.runId) showScreen("run");
      else openLaunch();
    } else {
      showScreen("rsi");
      refreshRsiFrontier();
    }
  });
  $("rsi-refresh").addEventListener("click", () => refreshRsiFrontier());
  $("rsi-category").addEventListener("change", () => refreshRsiFrontier());

  // -- Front Agent drawer (M13, operator-scoped hc concierge) -------------------------------

  const FRONT_POLL_MS = 750;
  let frontPollTimer = null;
  let frontReading = false;
  let frontRunning = false;

  function renderFrontState(status, output = null) {
    const st = dict(status);
    frontRunning = Boolean(st.running);
    const stateStr = String(st.state || (st.running ? "idle" : "stopped"));
    const statePill = $("front-state");
    statePill.textContent = stateStr;
    statePill.className = `pill ${
      stateStr === "blocked" ? "warn" : stateStr === "working" ? "on" : st.running ? "ok" : "dim"
    }`;

    const pairing = st.harness ? `${st.harness}/${st.model || "?"}${st.effort ? ` (${st.effort})` : ""}` : "stopped";
    const fb = st.fallback_used ? " · fallback" : "";
    const focus = st.focus_run_id ? ` · run ${st.focus_run_id}` : "";
    $("front-meta").textContent = `${pairing}${fb}${focus}`;

    const banner = $("front-banner");
    if (stateStr === "blocked") {
      const kind = st.blocked_kind ? ` (${st.blocked_kind})` : "";
      banner.textContent = `Waiting on interactive prompt${kind} — click the terminal and press Enter, or use the keys below.`;
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }

    const msgs = list(st.messages);
    const box = $("front-transcript");
    if (!msgs.length) {
      box.replaceChildren(el("div", { class: "muted small" }, "No messages yet. Ask Front Agent to plan or inspect a run."));
    } else {
      box.replaceChildren(
        ...msgs.map((m) => el("div", { class: "front-msg" },
          el("strong", {}, `${m.role || "user"}: `),
          String(m.text || "")))
      );
      box.scrollTop = box.scrollHeight;
    }
    if (output !== null) {
      const outEl = $("front-output");
      const nearBottom = outEl.scrollHeight - outEl.scrollTop - outEl.clientHeight <= 36;
      const nextText = output || "(no terminal output yet)";
      if (outEl.textContent !== nextText) {
        outEl.textContent = nextText;
        if (nearBottom) outEl.scrollTop = outEl.scrollHeight;
      }
    }
    const keysDisabled = !frontRunning;
    for (const btn of $("front-keys").querySelectorAll("button")) {
      btn.disabled = keysDisabled;
    }
  }

  async function refreshFront({ silent = false } = {}) {
    if (!rpc.ready || frontReading) return;
    frontReading = true;
    try {
      const res = await rpc.call("front.read", { lines: 160 });
      renderFrontState(res.status, res.output || "");
    } catch (err) {
      if (!silent) showError(err);
    } finally {
      frontReading = false;
    }
  }

  function startFrontPolling() {
    if (frontPollTimer !== null) return;
    frontPollTimer = setInterval(() => {
      const drawer = $("front-drawer");
      if (!drawer.hidden && rpc.ready && !document.hidden) {
        refreshFront({ silent: true });
      }
    }, FRONT_POLL_MS);
  }

  function stopFrontPolling() {
    if (frontPollTimer !== null) {
      clearInterval(frontPollTimer);
      frontPollTimer = null;
    }
  }

  function scheduleFrontBurstRefresh() {
    setTimeout(() => { if (!$("front-drawer").hidden) refreshFront({ silent: true }); }, 150);
    setTimeout(() => { if (!$("front-drawer").hidden) refreshFront({ silent: true }); }, 600);
  }

  async function sendFrontKeys(keys) {
    if (!rpc.ready || !keys.length) return;
    try {
      const res = await rpc.call("front.keys", { keys });
      renderFrontState(res.status);
      scheduleFrontBurstRefresh();
    } catch (err) {
      showError(err);
    }
  }

  function keyEventToHcKey(e) {
    if (e.metaKey) return null;
    if (e.ctrlKey) {
      const k = e.key.toLowerCase();
      if (k === "c" || k === "d" || k === "l" || k === "u" || k === "z") return `ctrl+${k}`;
      return null;
    }
    const map = {
      Enter: "enter",
      Escape: "esc",
      Tab: "tab",
      Backspace: "backspace",
      ArrowUp: "up",
      ArrowDown: "down",
      ArrowLeft: "left",
      ArrowRight: "right",
      " ": "space",
    };
    if (Object.prototype.hasOwnProperty.call(map, e.key)) return map[e.key];
    if (e.key.length === 1 && !e.altKey) return e.key;
    return null;
  }

  $("front-toggle").addEventListener("click", () => {
    const drawer = $("front-drawer");
    drawer.hidden = !drawer.hidden;
    if (!drawer.hidden) {
      refreshFront();
      startFrontPolling();
    } else {
      stopFrontPolling();
    }
  });
  $("front-close").addEventListener("click", () => {
    $("front-drawer").hidden = true;
    stopFrontPolling();
  });
  $("front-refresh").addEventListener("click", () => refreshFront());
  $("front-start").addEventListener("click", async () => {
    try {
      const params = view.runId ? { run_id: view.runId } : {};
      const st = await rpc.call("front.ensure", params);
      renderFrontState(st);
      toast(`Front Agent started (${st.harness}/${st.model})`, "ok");
      startFrontPolling();
      refreshFront();
      scheduleFrontBurstRefresh();
    } catch (err) {
      showError(err);
    }
  });
  $("front-reset").addEventListener("click", async () => {
    const btn = $("front-reset");
    btn.disabled = true;
    btn.textContent = "Resetting…";
    try {
      const params = {
        restart: true,
        clear_messages: true,
        ...(view.runId ? { run_id: view.runId } : {}),
      };
      $("front-output").textContent = "(restarting Front Agent…)";
      const st = await rpc.call("front.ensure", params);
      renderFrontState(st);
      toast(`Front Agent reset (${st.harness}/${st.model})`, "ok");
      startFrontPolling();
      refreshFront();
      scheduleFrontBurstRefresh();
    } catch (err) {
      showError(err);
    } finally {
      btn.disabled = false;
      btn.textContent = "Reset";
    }
  });
  $("front-stop").addEventListener("click", async () => {
    try {
      const res = await rpc.call("front.stop", {});
      renderFrontState(res.status, "");
      toast("Front Agent stopped", "ok");
    } catch (err) {
      showError(err);
    }
  });
  $("front-keys").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-key]");
    if (!btn) return;
    sendFrontKeys([btn.dataset.key]);
  });
  $("front-interrupt").addEventListener("click", async () => {
    if (!rpc.ready) return;
    try {
      const res = await rpc.call("front.interrupt", {});
      renderFrontState(res.status);
      toast("Interrupt sent to Front Agent", "ok");
      scheduleFrontBurstRefresh();
    } catch (err) {
      showError(err);
    }
  });
  $("front-output").addEventListener("focus", () => {
    $("front-kbd-hint").textContent = "Terminal focused — keys go live to session";
  });
  $("front-output").addEventListener("blur", () => {
    $("front-kbd-hint").textContent = "Click terminal to type keys";
  });
  $("front-output").addEventListener("keydown", (e) => {
    if (!frontRunning) return;
    const hcKey = keyEventToHcKey(e);
    if (!hcKey) return;
    e.preventDefault();
    sendFrontKeys([hcKey]);
  });
  $("front-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("front-input");
    const sendBtn = $("front-send");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    sendBtn.disabled = true;
    sendBtn.textContent = "Sending…";
    try {
      const params = view.runId ? { text, run_id: view.runId } : { text };
      const res = await rpc.call("front.send", params);
      renderFrontState(res.status);
      startFrontPolling();
      if (res.receipt && res.receipt.queued) {
        toast("Message queued — Front Agent will process it next", "ok");
      }
      refreshFront();
      scheduleFrontBurstRefresh();
    } catch (err) {
      input.value = text;
      showError(err);
      if (String(err && err.message || "").toLowerCase().includes("blocked")) {
        $("front-output").focus();
      }
    } finally {
      sendBtn.disabled = false;
      sendBtn.textContent = "Send";
    }
  });

  $("ev-expand").addEventListener("click", () => setAllEvents(true));
  $("ev-collapse").addEventListener("click", () => setAllEvents(false));
  setInterval(() => {
    if (view.token && rpc.ready && !document.hidden) refreshRuns().catch(() => {});
  }, RUNS_POLL_MS);

  const fragment = fromFragment();
  view.token = fragment.token || sessionStorage.getItem(TOKEN_KEY);
  view.runId = fragment.run;
  if (TABS.includes(fragment.tab)) view.tab = fragment.tab;
  try {
    const open = JSON.parse(sessionStorage.getItem(OPEN_KEY) || "[]");
    if (Array.isArray(open)) view.openRuns = open.filter((id) => typeof id === "string");
  } catch {
    view.openRuns = [];
  }
  if (view.runId && !view.openRuns.includes(view.runId)) view.openRuns.push(view.runId);
  if (view.runId) view.screen = "run";
  // Drop the secret from the address bar and history; keep it only for this tab.
  syncLocation();
  if (view.token) connect();
  else showLogin();
})();
