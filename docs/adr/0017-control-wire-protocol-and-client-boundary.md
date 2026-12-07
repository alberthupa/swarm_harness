# ADR 0017 — Control wire protocol, actor-from-token, and the client/SDK boundary

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M8-T1..T4 (arch_summary.md §8.1, §14, §15, §16.2)

## Context

M8 puts humans and an operator agent on top of the runtime. Arch §14 fixes the shape (framed
JSON-RPC 2.0 over a local socket, snapshot + `after_seq` reconnect, one registry for every
surface, a stateless TUI, an operator that previews before executing) but leaves the framing,
authentication, and how clients that "depend only on the wire protocol" get typed helpers.

## Decision

1. **Framing.** 4-byte big-endian length + one UTF-8 JSON-RPC 2.0 object per frame
   (`swarm_harness.sdk.wire`). Requests have ids; server pushes are `events.event`
   notifications. 16 MiB frame cap. The future WebSocket endpoint carries the same bodies, one
   per WebSocket message. (`hc`'s 9-byte channel header is `hc`'s protocol, not ours.)
2. **Methods.** `session.hello`, `registry.describe`, `command.validate`, `command.submit`,
   `runs.list`, `run.snapshot`, `events.read`, `events.subscribe`, `events.unsubscribe`,
   `daemon.shutdown` (user only; the stop is triggered only after the reply is queued, and the
   socket adapter flushes queued frames before closing a connection), and the MCP trio
   `initialize` / `tools/list` / `tools/call`.
   See `docs/architecture/control-api.md`.
3. **Actor from a token.** `session.hello {token}` binds the connection to an actor; every
   method but `session.hello`, `registry.describe` and `initialize` requires it. The gateway
   overwrites any `actor` a client puts in an envelope (§8.1). A local swarmd creates
   `<state>/tokens/user.token` and `operator.token` (0600, directory 0700) on first start;
   further principals (e.g. per-agent tokens) are a `principals` map on `ControlGateway`.
4. **Stream contract.** Fresh attach returns `snapshot` + `snapshot_seq` and pushes `seq >
   snapshot_seq`; reconnect with `after_seq = N` pushes `seq > N` from the log and continues live.
   Each subscription keeps a cursor and every push reads the log after it, so delivery is
   gap-free and strictly ordered even when bus notifications interleave (nested dispatch).
   A subscription is registered before its reply is sent but pushes only after the reply.
5. **Single writer in-process.** All gateway methods and the daemon's timer tick run under one
   `runtime_lock`; the socket adapter uses a reader and a writer thread per connection so a slow
   client never blocks the bus.
6. **Transport is an adapter.** The Unix socket server, token files and the `hc` PATH check live
   in `adapters/control_socket` behind the new domain ports `ControlEndpoint` /
   `ControlConnection`, which `ControlGateway` implements. Windows named pipes come later as
   another adapter. The composition root `core/daemon/serve.py` (`python -m
   swarm_harness.core.daemon`) wires SQLite storage, a session port (`hc` by default, `fake` for
   tests/demos), `SwarmDaemon`, the gateway and the socket.
7. **Client SDK package.** `swarm_harness.sdk` (wire codec, `SwarmClient`, generated registry
   surface) imports nothing else from `swarm_harness` (new import-linter contract). Clients may
   import only the SDK and each other; `core.api` may import the SDK's codec. Neither clients nor
   the SDK may import `sqlite3` or `yaml` (they hold no store and read no registry source).
8. **One registry, generated surfaces.** `sdk/registry_surface.json` is
   `PrimitiveRegistry.export_schema()` — byte-for-byte what `registry.describe` returns — and
   `docs/reference/primitives.md` is generated alongside it (`task primitives:gen`). The CLI
   parser, help text and cockpit palette are built from the JSON at runtime; MCP tools are built
   from the live registry. `tests/arch/test_registry_parity.py` checks all five surfaces and that
   a primitive added without regeneration fails. MCP excludes internal service primitives (no MCP
   client can hold a service principal); MCP tool names replace `.` with `_` (collision-checked).
9. **Client processes.** Starting swarmd (CLI auto-start) and handing the terminal to `hc
   attach` (cockpit jump-in) are client jobs (§14). They live in one module,
   `clients/launcher.py`, the only non-adapter module the subprocess guard allows.
10. **Operator.** No privileged path: the operator uses the operator token, previews each call
   with `command.validate`, and submits through `command.submit` only after confirmation. The
   built-in `RuleTranslator` is deterministic (tests need no model); an LLM operator connects
   through the MCP stdio server (`python -m swarm_harness.clients.operator`), where every
   primitive tool is preview-only and `confirm_preview` executes.

## Consequences

- Every surface — CLI, cockpit, operator, MCP — is a client of the same gateway and the same bus;
  the parity guard and import contracts keep it that way.
- The cockpit renders projections from daemon snapshots instead of re-folding events client
  side; it refetches at most one snapshot per frame. Cheap locally; a remote web client may later
  want incremental projection diffs.
- No Windows transport yet; no per-agent token issuance yet (the `agent_tool` client is still a
  stub); no LLM-backed translator in-process (MCP covers it).
