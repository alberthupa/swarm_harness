// Swarm Harness web cockpit (M11-T2, arch §14 / §18.4, ADR 0021).
//
// A sibling of the cockpit TUI over the same API: it sends the same JSON-RPC messages to the
// same gateway, over a loopback WebSocket instead of the Unix socket. It holds no authority:
// the panels are swarmd's projections as of the last snapshot, the feed is the event stream,
// and every action is an envelope submitted through `command.submit` (the command bus decides).
// The primitive list comes from `registry.describe`; nothing here hard-codes a command list.
//
// Data from swarmd is only ever inserted with textContent, never as HTML.
"use strict";

(() => {
  const FEED_LIMIT = 200;
  const SNAPSHOT_MIN_MS = 250; // coalesce: at most one snapshot per frame window
  const TOKEN_KEY = "swarm.token";
  const FEED_ONLY = new Set(["agent.heartbeat", "internal.signal.recorded"]);
  // The two approval primitives, passed on as data exactly like the TUI's shortcuts.
  const GRANT = "approval.grant";
  const DENY = "approval.deny";
  const CREATE = "run.create";

  const $ = (id) => document.getElementById(id);
  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    for (const child of children) {
      node.append(child instanceof Node ? child : document.createTextNode(String(child ?? "")));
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
          for (const { reject: fail } of this.pending.values()) fail(new Error("connection closed"));
          this.pending.clear();
          this.onState("closed");
        };
        ws.onmessage = (msg) => this.route(JSON.parse(msg.data));
      });
    }

    route(message) {
      if (message.id !== undefined && message.id !== null && message.method === undefined) {
        const waiter = this.pending.get(message.id);
        if (!waiter) return;
        this.pending.delete(message.id);
        if (message.error) waiter.reject(Object.assign(new Error(message.error.message), message.error));
        else waiter.resolve(message.result);
        return;
      }
      if (message.method === "events.event") this.onEvent(message.params);
    }

    call(method, params = {}) {
      return new Promise((resolve, reject) => {
        if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
          reject(new Error("not connected"));
          return;
        }
        const id = this.nextId++;
        this.pending.set(id, { resolve, reject });
        this.ws.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
      });
    }
  }

  // -- state (a disposable local view, never an authority) ----------------------------------

  const view = {
    token: null,
    registry: new Map(), // primitive name -> spec (public only)
    runId: null,
    subId: null,
    projections: {},
    snapshotSeq: 0,
    lastSeq: 0,
    stale: false,
    scrubSeq: null,
    timeline: [],
    feed: [],
    backoff: 500,
  };

  const rpc = new Rpc(onEvent, onConnState);

  function setConn(text, kind) {
    const pill = $("conn");
    pill.textContent = text;
    pill.className = `pill pill-${kind}`;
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
    setConn("reconnecting…", "wait");
    setTimeout(connect, view.backoff);
    view.backoff = Math.min(view.backoff * 2, 8000);
  }

  // -- connect / authenticate ----------------------------------------------------------------

  function fromFragment() {
    const params = new URLSearchParams(location.hash.replace(/^#/, ""));
    const token = params.get("token");
    const run = params.get("run");
    // Drop the secret from the address bar and history; keep it only for this tab.
    if (token) history.replaceState(null, "", location.pathname + location.search);
    return { token, run };
  }

  async function connect() {
    try {
      await rpc.open();
      const hello = await rpc.call("session.hello", { token: view.token });
      $("actor").textContent = `${hello.actor.kind}:${hello.actor.id} · protocol v${hello.protocol_version}`;
      sessionStorage.setItem(TOKEN_KEY, view.token);
      $("login").hidden = true;
      $("app").hidden = false;
      await loadRegistry();
      await refreshRuns();
      if (view.runId) await attach(view.runId, { resume: view.lastSeq > 0 });
    } catch (err) {
      if (err && err.code === -32001) {
        view.token = null;
        sessionStorage.removeItem(TOKEN_KEY);
        showLogin(err.message);
        if (rpc.ws) rpc.ws.close();
      }
      // otherwise onclose schedules the reconnect
    }
  }

  function showLogin(error = "") {
    $("app").hidden = true;
    $("login").hidden = false;
    $("login-error").textContent = error;
  }

  // -- registry-driven palette ----------------------------------------------------------------

  async function loadRegistry() {
    const schema = await rpc.call("registry.describe");
    view.registry.clear();
    const list = $("prims");
    list.replaceChildren();
    for (const spec of schema.primitives) {
      if (spec.internal_only) continue;
      view.registry.set(spec.name, spec);
      list.append(el("option", { value: spec.name }, spec.description || ""));
    }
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
    // The actor is never sent: swarmd binds it from the authenticated session (arch §8.1).
    return { envelope_id: `env_${token}`, command_id: `cmd_${token}`, run_id: runId, mode, primitive, params };
  }

  async function submit(env) {
    const reply = await rpc.call("command.submit", { envelope: env });
    $("reply").textContent = `${reply.status}${reply.reason ? ` — ${reply.reason}` : ""}\n` +
      JSON.stringify(reply.result ?? {}, null, 2);
    return reply;
  }

  // -- runs + subscription ----------------------------------------------------------------------

  async function refreshRuns() {
    const { runs } = await rpc.call("runs.list");
    const ul = $("runs");
    ul.replaceChildren();
    for (const run of runs) {
      const li = el("li", { class: run.run_id === view.runId ? "sel" : "" },
        `${run.status} · ${run.aim || "(no aim)"}`,
        el("span", { class: "rid" }, `${run.run_id} · seq ${run.last_seq}` +
          (run.pending_approvals ? ` · ${run.pending_approvals} pending` : "")));
      li.addEventListener("click", () => attach(run.run_id));
      ul.append(li);
    }
  }

  async function attach(runId, { resume = false } = {}) {
    if (view.subId && rpc.ws && rpc.ws.readyState === WebSocket.OPEN) {
      await rpc.call("events.unsubscribe", { subscription_id: view.subId }).catch(() => {});
    }
    const switching = runId !== view.runId;
    view.runId = runId;
    view.subId = null;
    if (switching) {
      view.feed = [];
      view.lastSeq = 0;
      view.scrubSeq = null;
    }
    $("no-run").hidden = true;
    $("run").hidden = false;
    let result;
    if (resume && !switching && view.lastSeq > 0) {
      // Reconnect (arch §14): exact missed events after our cursor, then live push.
      result = await rpc.call("events.subscribe", { run_id: runId, after_seq: view.lastSeq });
      await refreshSnapshot();
    } else {
      result = await rpc.call("events.subscribe", { run_id: runId });
      view.projections = result.snapshot;
      view.snapshotSeq = result.snapshot_seq;
      view.lastSeq = result.snapshot_seq;
      const floor = Math.max(0, view.lastSeq - FEED_LIMIT);
      const back = await rpc.call("events.read", { run_id: runId, after_seq: floor, limit: FEED_LIMIT });
      for (const ev of back.events) if (ev.seq <= view.lastSeq) pushFeed(ev);
    }
    view.subId = result.subscription_id;
    await refreshTimeline();
    render();
    refreshRuns();
  }

  const isWatchdogTick = (ev) => Boolean(ev && ev.payload && ev.payload.kind === "health_watch");

  function onEvent({ subscription_id: subId, event }) {
    if (subId !== view.subId || event.seq <= view.lastSeq) return;
    view.lastSeq = event.seq;
    if (isWatchdogTick(event)) {
      renderSeq();
      return;
    }
    pushFeed(event);
    if (!FEED_ONLY.has(event.type)) scheduleSnapshot();
    renderFeed();
    renderSeq();
  }

  let snapshotTimer = null;
  function scheduleSnapshot() {
    view.stale = true;
    if (snapshotTimer) return;
    snapshotTimer = setTimeout(async () => {
      snapshotTimer = null;
      if (view.stale) await refreshSnapshot();
    }, SNAPSHOT_MIN_MS);
  }

  async function refreshSnapshot() {
    if (!view.runId) return;
    view.stale = false;
    const snap = await rpc.call("run.snapshot", { run_id: view.runId });
    if (snap.run_id !== view.runId) return;
    view.snapshotSeq = snap.snapshot_seq;
    if (view.scrubSeq === null) view.projections = snap.projections;
    await refreshTimeline();
    render();
  }

  async function refreshTimeline() {
    try {
      const tl = await rpc.call("run.timeline", { run_id: view.runId, landmarks_only: false });
      view.timeline = tl.markers.map((m) => m.seq);
    } catch {
      view.timeline = [];
    }
    const scrub = $("scrub");
    scrub.max = String(Math.max(0, view.timeline.length - 1));
    if (view.scrubSeq === null) scrub.value = scrub.max;
  }

  async function scrubTo(index) {
    const seq = view.timeline[index];
    if (seq === undefined) return;
    if (index === view.timeline.length - 1) return goLive();
    const frame = await rpc.call("run.replay", { run_id: view.runId, at_seq: seq });
    view.scrubSeq = frame.at_seq;
    view.projections = frame.projections;
    render();
  }

  async function goLive() {
    view.scrubSeq = null;
    await refreshSnapshot();
  }

  // -- rendering ----------------------------------------------------------------------------------

  function summarize(ev) {
    const p = ev.payload || {};
    if (ev.type === "primitive.rejected") return `${p.primitive} rejected [${p.error_code}]`;
    if (ev.type === "primitive.pending_approval") return `${p.primitive} awaits approval (${p.command_id})`;
    const text = JSON.stringify(p);
    return text.length <= 160 ? text : `${text.slice(0, 157)}...`;
  }

  function pushFeed(ev) {
    if (isWatchdogTick(ev)) return;
    view.feed.push(ev);
    if (view.feed.length > FEED_LIMIT) view.feed.splice(0, view.feed.length - FEED_LIMIT);
  }

  const proj = (name) => {
    const v = view.projections ? view.projections[name] : null;
    return v && typeof v === "object" ? v : {};
  };

  function render() {
    const rs = proj("run_state");
    const ctrl = proj("control");
    const shared = proj("shared_state");
    const cands = proj("candidates").candidates || {};
    const postCount = Array.isArray(shared.posts) ? shared.posts.length : 0;
    const hypCount =
      shared.hypotheses && typeof shared.hypotheses === "object"
        ? Object.keys(shared.hypotheses).length
        : 0;
    $("run-aim").textContent = rs.aim || view.runId;
    $("run-meta").textContent = [
      view.runId, `status:${rs.status ?? "?"}`, `mode:${rs.approval_mode ?? "?"}`,
      `policy:${ctrl.control_policy ?? "manual"}`,
      `phase:${rs.current_phase_id ?? "-"}`, `interaction:${rs.interaction_protocol ?? "-"}`,
      `decision:${rs.decision_protocol ?? "-"}`,
      `posts:${postCount}`, `hypotheses:${hypCount}`, `candidates:${Object.keys(cands).length}`,
    ].join("  ");
    renderSeq();
    renderAgents();
    renderApprovals(rs);
    renderObjective(rs);
    renderEvals();
    renderFeed();
  }

  function renderSeq() {
    $("run-seq").textContent = `seq ${view.lastSeq}${view.stale ? " (refreshing)" : ""}`;
    $("scrub-label").textContent = view.scrubSeq === null ? "live" : `@ seq ${view.scrubSeq}`;
  }

  function table(id, columns, rows) {
    const t = $(id);
    t.replaceChildren(el("tr", {}, ...columns.map((c) => el("th", {}, c))));
    for (const row of rows) t.append(el("tr", {}, ...row.map((c) => el("td", {}, c))));
  }

  function renderAgents() {
    const agents = proj("roster").agents || {};
    table("agents", ["agent", "role", "harness", "model", "status", "health"],
      Object.keys(agents).sort().map((k) => {
        const a = agents[k];
        return [k, a.role ?? "", a.harness ?? "", a.model ?? "", a.status ?? "", a.health ?? ""];
      }));
  }

  function renderApprovals(rs) {
    const ul = $("approvals");
    ul.replaceChildren();
    const pending = rs.pending_approvals || {};
    const ids = Object.keys(pending).sort();
    const policy = proj("control").control_policy;
    if (!ids.length) {
      const emptyText = policy ? "none" : "none (manual control — no control policy active)";
      ul.append(el("li", { class: "muted" }, emptyText));
    }
    for (const cmdId of ids) {
      const item = pending[cmdId];
      const live = view.scrubSeq === null;
      const grant = el("button", { type: "button", class: "ok" }, "approve");
      const deny = el("button", { type: "button", class: "bad" }, "deny");
      grant.disabled = deny.disabled = !live;
      grant.addEventListener("click", () => submit(envelope(GRANT, { command_id: cmdId })).catch(showError));
      deny.addEventListener("click", () => {
        const reason = prompt("Reason for denying?");
        if (reason) submit(envelope(DENY, { command_id: cmdId, reason })).catch(showError);
      });
      ul.append(el("li", {}, el("span", { class: "grow mono" }, `${item.primitive ?? "?"} · ${cmdId}`), grant, deny));
    }
  }

  function renderObjective(rs) {
    const box = $("objective");
    const objectives = proj("control").objectives || {};
    const keys = Object.keys(objectives);
    const latest = keys.length
      ? objectives[keys.reduce((a, b) => ((objectives[a].revision || 0) >= (objectives[b].revision || 0) ? a : b))]
      : { statement: rs.aim || "", revision: 0 };
    const budget = proj("budget");
    box.replaceChildren(
      el("p", {}, latest.statement || ""),
      el("p", { class: "muted mono" }, `revision ${latest.revision ?? 0}`),
      el("pre", { class: "reply" }, JSON.stringify(budget, null, 2)),
    );
  }

  function renderEvals() {
    const results = Object.values(proj("evaluation").results || {});
    results.sort((a, b) => (a.recorded_at_seq || 0) - (b.recorded_at_seq || 0));
    table("evals", ["eval", "category", "ok", "score", "by"], results.slice(-20).map((r) => [
      r.eval_id ?? "", r.category ?? "", String(r.constraints_satisfied ?? "-"),
      r.score ?? "-", r.evaluator_id ?? "?",
    ]));
  }

  function renderFeed() {
    const ol = $("feed");
    ol.replaceChildren(...view.feed.slice().reverse().map((ev) => {
      const actor = ev.actor ? `${ev.actor.kind}:${ev.actor.id}` : "";
      return el("li", { class: ev.type === "primitive.rejected" ? "rejected" : "", title: JSON.stringify(ev.payload) },
        el("span", { class: "seq" }, ev.seq), el("span", { class: "type" }, ev.type), `${actor}  ${summarize(ev)}`);
    }));
  }

  function showError(err) {
    $("reply").textContent = `error: ${err.message || err}${err.data ? `\n${JSON.stringify(err.data)}` : ""}`;
  }

  // -- wiring ------------------------------------------------------------------------------------

  $("login-form").addEventListener("submit", (e) => {
    e.preventDefault();
    view.token = $("token").value.trim();
    $("token").value = "";
    connect();
  });
  $("refresh-runs").addEventListener("click", () => refreshRuns().catch(showError));
  $("new-run").addEventListener("submit", async (e) => {
    e.preventDefault();
    const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
    const runId = `run_${stamp}_${crypto.getRandomValues(new Uint16Array(1))[0].toString(16)}`;
    const params = { aim: $("new-aim").value.trim() };
    if ($("new-mode").value) params.approval_mode = $("new-mode").value;
    try {
      const reply = await submit(envelope(CREATE, params, "command", runId));
      if (reply.status !== "rejected") {
        $("new-aim").value = "";
        await attach(runId);
      }
    } catch (err) {
      showError(err);
    }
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

  const fragment = fromFragment();
  view.token = fragment.token || sessionStorage.getItem(TOKEN_KEY);
  view.runId = fragment.run;
  if (view.token) connect();
  else showLogin();
})();
