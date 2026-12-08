# Control API, clients and approval gates (M8)

How the code realizes arch_summary §14 (clients and interfaces) and the approval half of §8.4.
Decisions: [ADR 0016](../adr/0016-approval-gates-execution-timeout-and-per-run-overrides.md),
[ADR 0017](../adr/0017-control-wire-protocol-and-client-boundary.md).

```text
 swarm (CLI)   cockpit TUI   operator (CLI / MCP stdio)        clients/*  -> sdk only
      \             |              /
       SwarmClient (sdk.client) — framed JSON-RPC (sdk.wire) — Unix socket
                            |
             adapters/control_socket.UnixSocketServer        (ControlEndpoint port)
                            |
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
| `sdk/client.py` | `SwarmClient`: `hello`, `submit`, `validate`, `snapshot`, `read_events`, `subscribe`. |
| `sdk/surface.py` + `registry_surface.json` | Generated registry export; help text, value coercion. |
| `core/api/gateway.py` | `ControlGateway`: methods, token -> actor binding, subscriptions. |
| `core/api/mcp.py` | Registry -> MCP tools; `tools/call` -> `ControlGateway.submit`. |
| `adapters/control_socket/` | Unix socket server, 0600 token files, binary lookup. |
| `core/daemon/serve.py` | `LocalSwarmd` composition + `python -m swarm_harness.core.daemon`. |
| `core/kernel/approvals.py` | `ApprovalGate`: supervised auto-approve timers, resume after restart. |
| `clients/cli/` | `swarm`: one subcommand per primitive + `new/runs/events/snapshot/approvals/help/tui/operator/daemon`. |
| `clients/tui/` | `CockpitViewModel`, pure `render`, `palette`, `Cockpit` controller + curses loop. |
| `clients/operator/` | `RuleTranslator`, `OperatorAgent` (preview/execute), `OperatorMcpServer`. |
| `clients/launcher.py` | The only client module that starts processes (swarmd, `hc attach`). |

## Methods

| Method | Auth | Result |
| --- | --- | --- |
| `session.hello {token}` | — | `{actor, protocol_version, registry_version}` |
| `registry.describe` | — | registry export (same as `registry_surface.json`) |
| `command.validate {envelope}` | yes | `{valid, envelope?, error?, message?}` — no state touched |
| `command.submit {envelope}` | yes | bus reply `{status, command_id, events, reason, error_code, result, replayed}` |
| `runs.list` | yes | `{runs: [{run_id, status, aim, approval_mode, last_seq, pending_approvals}]}` |
| `run.snapshot {run_id}` | yes | `{run_id, snapshot_seq, projections}` |
| `events.read {run_id, after_seq, limit<=1000}` | yes | `{events, last_seq}` |
| `run.replay {run_id, at_seq?}` | yes | `{run_id, at_seq, last_seq, event, changed, projections}`: the run folded from its log up to `at_seq` (M9, arch §13.4); read-only, no LLM |
| `run.timeline {run_id, landmarks_only?=true}` | yes | `{run_id, last_seq, markers: [{seq, type, actor, phase_id}]}` |
| `events.subscribe {run_id, after_seq?}` | yes | `{subscription_id, snapshot+snapshot_seq | after_seq}` then `events.event` pushes |
| `events.unsubscribe {subscription_id}` | yes | `{unsubscribed: true}` |
| `daemon.shutdown` | user | `{stopping: true}`, sent before the daemon stops; connections flush queued frames on close. `swarm daemon stop` then waits for the socket to go away and prints `swarmd stopped` |
| `initialize`, `tools/list`, `tools/call` | `tools/*` yes | MCP shapes |

Envelope bodies omit `actor` (ignored if present). Validation failures are JSON-RPC errors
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
