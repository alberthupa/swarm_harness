# ADR 0021 — Loopback web endpoint, web cockpit, packaging and release

- **Status:** Accepted
- **Date:** 2026-12-08
- **Milestone:** M11-T1..T5 (arch_summary.md §14, §18)

## Context

M11 ships v1 to the public. It needs:

- a web client that is a *sibling* of the TUI over one API (arch §14, §18.4);
- a loopback WebSocket endpoint "speaking the same messages" as the local socket;
- packaging with the `hc` prerequisite documented, cross-platform CI, license,
  credentials docs, a static hub stub for `swarmharness.dev`, and a release.

Some choices were open:

- whether the WebSocket server is a dependency or stdlib;
- where the endpoint lives (inside swarmd, or a separate bridge process);
- how a browser gets the token without leaking it;
- how a page on another site is kept from driving a loopback port;
- what "packaging" means while the core is a Python package.

## Decision

### 1. One gateway, two transports

- `adapters/control_websocket/` serves any `ControlEndpoint` (the existing
  `ControlGateway`) over RFC 6455 on `127.0.0.1`. It is a leaf adapter like
  `control_socket`, in the same import-linter independence contract.
- **Same messages.** One JSON-RPC 2.0 message per WebSocket text frame; the body is
  byte-identical to the body of a length-prefixed socket frame
  (`test_text_frame_carries_the_same_json_body_as_the_socket_frame`). Authentication is
  unchanged: `session.hello {token}` binds the actor.
- swarmd embeds it: `swarmd --web-port PORT` (or `SWARM_WEB_PORT`; `0` = any free port). It
  is off by default. The endpoint is a second transport on the same gateway, not a second
  API, so no method, authority rule or stream semantic can drift.
- The codec is pure and lives in the SDK (`sdk/websocket.py`), shared by the server and a
  Python `WebSocketTransport` (`SwarmClient.connect_websocket`). That transport is what lets
  the test suite run the **TUI's own controller unchanged over the WebSocket**, the strongest
  sibling check we have.
- **No new dependency.** The protocol subset we need (text, close, ping/pong,
  fragmentation, masking, size cap; no extensions or subprotocols) is ~250 lines of stdlib
  code with unit tests including the RFC example key.

Rejected: a bridge process that relays a WebSocket to the Unix socket. It works with any
running daemon, but adds a second process and a second failure mode for no gain once the
gateway is transport-independent.

### 2. Browser hardening

Any web page can try to reach `127.0.0.1`. The endpoint therefore:

- binds IPv4 loopback only (constructor refuses anything else);
- requires `Host` to be this loopback port (blocks DNS rebinding);
- requires a WebSocket `Origin`, when present, to be this server's own origin (blocks
  cross-site WebSocket hijacking). Browsers always send `Origin`; the Python SDK does not;
- serves static files with a strict CSP (`default-src 'none'; script-src 'self'; ...;
  connect-src ws://127.0.0.1:PORT ws://localhost:PORT; frame-ancestors 'none'`), `nosniff`,
  `no-store` and `no-referrer`;
- serves only files that exist in the shipped static directory, by allowlisted suffix, with
  `..`/empty/backslash segments refused.

**Token delivery.** `swarm web` prints (and opens) `http://127.0.0.1:PORT/#token=…`. A URL
fragment is never sent to a server. The page moves the token into `sessionStorage` (this tab
only) and strips it from the address bar and history on load. A user can also paste the
token. `web.json` (endpoint URL, port, pid) is published next to the socket and holds no
secret.

### 3. The web cockpit is static

- `clients/web/static/` holds `index.html`, `app.js` and `style.css`; no build step, no
  framework, no server-side rendering or user code. The daemon reads the files through
  `importlib.resources`; it never imports client code (new import-linter contract
  `composition-root-reads-client-assets-only`).
- Panels mirror the TUI: run header, agents, pending approvals (approve / deny), objective and
  budget, evaluations, live event feed, a replay scrubber over `run.timeline` / `run.replay`,
  and a command palette generated from `registry.describe` with `command.validate` preview.
- The view is disposable, like the TUI's: events mark it stale, at most one `run.snapshot`
  per 250 ms, and a reconnect resumes with `events.subscribe {after_seq}`.
- Arch guards (`tests/arch/test_web_client.py`): every method `app.js` calls is one the
  gateway dispatches **and** one the SDK (hence the TUI) uses; the only primitive names in
  the page are the same shortcuts the CLI/TUI name; the static directory holds only static
  assets; the page has no inline script/handler/style and no HTML-injection sink
  (`innerHTML`, `eval`, …); the page never sends an `actor`.

### 4. Packaging (v0.x)

- The core ships as a Python package (`swarm-harness` wheel + sdist), with the web cockpit
  and `primitives.yaml` as package data. Console scripts: `swarm`, `swarmd`.
- Supported install paths: `uv tool install` / `pipx install` from a wheel or the git tag.
  `scripts/smoke_install.py` installs a built wheel into a fresh virtualenv and drives the
  installed `swarmd` + `swarm` (socket and web endpoint) on the fake session.
- `hc` is a documented prerequisite for real runs, not a Python dependency.
- **Windows** is out of scope for v0.x: the control transport is a Unix socket (arch §18.1
  plans a named pipe). CI runs `task check` on Linux and macOS; the single-binary build stays
  a later option (arch §20.1).

### 5. Release

- `CHANGELOG.md` + `docs/releases/v0.1.0.md`.
- `.github/workflows/release.yml` runs on a `v*` tag: full gate, build, install smoke,
  build-provenance attestation (Sigstore, via GitHub's `attest-build-provenance`) and a
  GitHub release carrying the wheel and sdist. The tag itself is created by the owner.

## Consequences

- The web client cannot do anything the TUI cannot: same gateway, same methods, same
  authority; guarded by tests, not convention.
- A user who exposes the port beyond loopback (e.g. via a tunnel, arch §18.4 "remote runs")
  must add their own authenticated tunnel; the endpoint refuses to bind elsewhere.
- Windows users need WSL until the named-pipe transport lands.
- The hand-written WebSocket codec is ours to maintain; it is small, pure and unit-tested.

## Amendment (2026-12-09): the cockpit as a full front end

§3 still holds (static, no build step, same gateway, disposable view); the page is no longer a
mirror of the TUI panels:

- Opened runs are tabs; each has the views Overview, Results, Control plane, Blackboard, Events
  (one foldable row per event with the whole payload), Agents and Commands. The replay scrubber
  moves every view.
- Without a run the page shows a **New run** form. The launch is resolved by the daemon — the
  read-only gateway extension `run.plan`, backed by `sdk/run_config.py`, the same resolver
  `swarm start` uses — so the page carries no copy of the defaults or of the config-file parser.
  It then submits `run.create`, `objective.propose`, `config.propose` and the two approvals.
- Run header buttons submit `run.pause`, `run.resume` and `run.terminate`.
- The arch guard changed accordingly: gateway methods now include the composition root's
  extensions, and the primitive names the page may contain are an explicit list (the launch and
  lifecycle primitives above, `approval.grant` / `approval.deny`, `agent.heartbeat`), each of which
  a Python client also names. The other guards (no inline script/style/handler, no injection
  sink, never an `actor`) are unchanged.
