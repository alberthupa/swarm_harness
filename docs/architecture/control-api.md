# Control API, clients and approval gates (M8; web sibling M11)

How the code realizes arch_summary §14 (clients and interfaces) and the approval half of §8.4.
Decisions: [ADR 0016](../adr/0016-approval-gates-execution-timeout-and-per-run-overrides.md),
[ADR 0017](../adr/0017-control-wire-protocol-and-client-boundary.md),
[ADR 0021](../adr/0021-loopback-web-endpoint-and-web-cockpit.md) (web endpoint + web cockpit).

```text
 swarm (CLI)   cockpit TUI   operator (CLI / MCP stdio)        web cockpit (browser SPA)
      \             |              /                                   |
       SwarmClient (sdk.client) — framed JSON-RPC — Unix socket    JSON-RPC per WebSocket
                            |                                     text frame (same bodies)
             adapters/control_socket.UnixSocketServer      adapters/control_websocket
                            |                              .LoopbackWebServer (127.0.0.1)
                            +-------------------+-------------------+
                                                |        (ControlEndpoint port)
             core/api.ControlGateway  (+ core/api.mcp.McpMapping)
               |  command.submit / validate        |  run.snapshot / events.*
               v                                   v
          CommandBus.dispatch                event log + projections
               |
          AuthorityGuard -> ApprovalGate (timers) -> execute_approved
```

## Modules

| Module | Role |
| --- | --- |
| `sdk/wire.py` | Frame codec (4-byte length + JSON), JSON-RPC helpers, error codes. |
| `sdk/client.py` | `SwarmClient`: `hello`, `describe_registry`, `submit`, `validate`, `runs`, `plan_start`, `snapshot`, `replay`, `timeline`, `read_events`, `subscribe`, `unsubscribe`. |
| `sdk/run_config.py` | Launch resolver shared by `swarm start` and `run.plan`: defaults → config file text → overrides; builds the `config.propose` parameters and agent prompts. |
| `sdk/surface.py` + `registry_surface.json` | Generated registry export; help text, value coercion. |
| `core/api/gateway.py` | `ControlGateway`: methods, token -> actor binding, subscriptions. |
| `core/api/mcp.py` | Registry -> MCP tools; `tools/call` -> `ControlGateway.submit`. |
| `adapters/control_socket/` | Unix socket server, 0600 token files, binary lookup. |
| `sdk/websocket.py` | Pure RFC 6455 codec (frames, masking, fragmentation, accept key). |
| `sdk/ws_transport.py` | `WebSocketTransport`: `SwarmClient.connect_websocket` (same messages). |
| `adapters/control_websocket/` | Loopback HTTP/WebSocket server: `/rpc` + the static web cockpit, Host/Origin checks, CSP, `web.json`. |
| `clients/web/static/` | The web cockpit: `index.html`, `app.js`, `style.css` (static, no build). |
| `core/daemon/serve.py` | `LocalSwarmd` composition + `python -m swarm_harness.core.daemon`. |
| `core/kernel/approvals.py` | `ApprovalGate`: supervised auto-approve timers, resume after restart. |
| `clients/cli/` | `swarm`: one subcommand per primitive + `new/start/runs/events/snapshot/approvals/help/tui/web/operator/replay/fork/ledger/bench/daemon`. `clients/cli/config.py` re-exports `sdk/run_config.py`. |
| `clients/tui/` | `CockpitViewModel`, pure `render`, `palette`, `Cockpit` controller + curses loop. |
| `clients/operator/` | `RuleTranslator`, `OperatorAgent` (preview/execute), `OperatorMcpServer`. |
| `clients/launcher.py` | The only client module that starts processes (swarmd, `hc attach`, the browser). |

## Methods

| Method | Auth | Result |
| --- | --- | --- |
| `session.hello {token}` | — | `{actor, protocol_version, registry_version}` |
| `registry.describe` | — | registry export (same as `registry_surface.json`) |
| `command.validate {envelope}` | yes | `{valid, envelope?, error?, message?}` — no state touched |
| `command.submit {envelope}` | yes | bus reply `{status, command_id, events, reason, error_code, result, replayed}` |
| `runs.list` | yes | `{runs: [{run_id, status, aim, working_dir, approval_mode, last_seq, pending_approvals}]}` |
| `run.plan {run_id?, aim?, working_dir?, config_text?, overrides?}` | yes | `{run_id, statement, working_dir, permission_profile, config, choices}`: the launch `swarm start` would submit, resolved by `sdk/run_config.py` (defaults → `swarm.yaml`/`swarm.json` text → overrides named like the `swarm start` flags). `config` is the `config.propose` parameter set; `choices` lists this daemon's harnesses, plugins, evaluators and its default working directory. Read-only: no run is read or changed. Registered by the composition root as a gateway extension; the web cockpit's launch form uses it |
| `run.snapshot {run_id}` | yes | `{run_id, snapshot_seq, projections}` |
| `events.read {run_id, after_seq, limit<=1000}` | yes | `{events, last_seq}` |
| `run.replay {run_id, at_seq?}` | yes | `{run_id, at_seq, last_seq, event, changed, projections}`: the run folded from its log up to `at_seq` (M9, arch §13.4); read-only, no LLM |
| `run.timeline {run_id, landmarks_only?=true}` | yes | `{run_id, last_seq, markers: [{seq, type, actor, phase_id}]}` |
| `events.subscribe {run_id, after_seq?}` | yes | `{subscription_id, snapshot+snapshot_seq | after_seq}` then `events.event` pushes |
| `events.unsubscribe {subscription_id}` | yes | `{unsubscribed: true}` |
| `daemon.shutdown` | user | `{stopping: true}`, sent before the daemon stops; connections flush queued frames on close. `swarm daemon stop` then waits for the socket to go away and prints `swarmd stopped` |
| `initialize`, `tools/list`, `tools/call` | `tools/*` yes | MCP shapes |

`run.plan` rejects an unknown override or an invalid config text with `-32602` (the resolver's
message, as `swarm start` prints it). Envelope bodies omit `actor` (ignored if present). Validation failures are JSON-RPC errors
(`-32002`, `data.error` = exception type) and are not logged; authority outcomes (`rejected`,
`pending_approval`) are normal replies and are logged.

## Approval flow (supervised)

```text
agent: topology.reconfigure ──► primitive.pending_approval (actor=agent, mode)
                                   │  ApprovalGate arms approval:<cmd> if auto_approve_after_seconds
user/operator: approval.grant ─────┤  or timer: approval.expire (service approval_gate)
                                   ▼
                     approval.granted ──► execute_approved (approved=True; locks/budget/rights rechecked)
                                   ▼
                topology.reconfigured (actor=agent, cause=grant) + approval.executed {status}
user: approval.deny ──► approval.denied (timer cancelled; nothing runs)
```

`approval.configure` (user only) sets mode, timeout, per-run overrides
(`swarm_agent:evaluation.request -> by_mode`, ...) and operator delegation as run state.

## Cockpit

Panels come from the daemon's projections (snapshot at attach, then at most one refresh per
frame when events arrive); the event feed comes from the stream. Keys: `:` palette (`approve`,
`deny ID reason`, `propose <primitive> k=v`, any `<primitive> k=v`), `a`/`d` approve/deny the
oldest pending, `tab` select agent, `j` jump into the agent's session with `hc attach`, `r`
refresh, `q` quit. Losing the connection shows `RECONNECTING`; the cockpit resubscribes with
`after_seq=last_seq` and refetches the snapshot. `swarm tui` passes the cockpit a reconnect
factory (`clients/cli/main.py:reconnect_factory`) that reuses the state dir and token and never
auto-starts swarmd.

## Web cockpit (M11)

`swarm web [--run R] [--port N] [--no-open]` starts swarmd with its loopback web endpoint if
none is running (`swarmd --web-port N`; `0` picks a free port), then prints and opens
`http://127.0.0.1:PORT/#token=…[&run=R]`. The token travels in the URL fragment, which the
browser never sends to a server; the page moves it into `sessionStorage` and strips it from the
address bar. A swarmd started without the endpoint is reported, with the restart hint.

The page is the TUI's sibling over the same gateway. The sidebar lists every run from `runs.list`.
Each opened run is a tab with seven views
over the same snapshot (overview with approve/deny, results, control plane, blackboard, foldable
event log, agents, and a palette generated from `registry.describe` with a `command.validate`
preview) and a replay scrubber (`run.timeline` / `run.replay`) that moves all of them. Without a
run it shows the **New run** form, which resolves the launch with `run.plan` and then submits the
`swarm new` + `swarm start` sequence (`run.create`, `objective.propose`, `config.propose`, the
two approvals) through `command.submit`. Pause / resume / stop are `run.pause`, `run.resume` and
`run.terminate` envelopes. The page names only those primitives, the two approval ones and
`agent.heartbeat` (to hide health ticks); anything else goes through the palette. The arch guard
`tests/arch/test_web_client.py` pins that list and the methods the page may call. It coalesces snapshot refreshes (at most one per 250 ms) and on a
dropped connection reconnects with backoff and resubscribes with `after_seq=last_seq`.

Security model (ADR 0021): IPv4 loopback bind only; `Host` must be the loopback port (DNS
rebinding); a browser `Origin` must be the page's own origin (cross-site WebSocket hijacking);
strict CSP, `nosniff`, `no-store`; only shipped static files are served. The actor is still
bound from the token by `session.hello`; the page never sends one.
