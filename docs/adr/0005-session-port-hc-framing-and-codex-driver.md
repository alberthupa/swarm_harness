# ADR 0005 — SessionPort, `hc` framed JSON-RPC wire protocol, and Codex harness driver

- **Status:** Accepted
- **Date:** 2026-12-06
- **Milestone:** M3

## Context

Swarm Harness owns the outer swarm loop (`swarmd`), while individual agent terminals run behind a driven `SessionPort` (`arch_summary.md` §1.2, §10.6–§10.8). M3 requires:

1. A strongly typed `SessionPort` and `HarnessCapabilityDescriptor` vocabulary in `core/domain`.
2. A scriptable, deterministic `FakeSessionAdapter` so the default test suite runs with zero live models.
3. A concrete `hc` (herdr-core) adapter speaking `hc connect` framed JSON-RPC 2.0, enforcing mandatory launch labels (`swarm_run`, `swarm_agent`, `swarm_harness`), `no_parent`, `outlive_parent`, and turn-gated sends.
4. Recording *resolved* launch settings (model, effort, permission profile, flags, argv, harness version) alongside each agent's capability descriptor in the persisted run record.
5. One real harness driver (Claude Code or Codex) with descriptor-driven command building and an advisory-locked, reference-counted workspace trust journal reconciled on startup.

## Decision

1. **Pure domain contracts (`core/domain/session.py`, `ports.py`, `errors.py`):**
   - Split session lifecycle transport (`SessionPort`) from harness-specific command/trust resolution (`HarnessDriverPort`).
   - `SessionSpawnSpec.effective_labels()` always enforces `swarm_run`, `swarm_agent`, and `swarm_harness` and defaults `no_parent=True`, `outlive_parent=True`, `no_notify=True`.
   - `ResolvedLaunchSettings` records both `requested_*` and `resolved_*` fields and provides canonical `comparable_dict()`, `pairing_fingerprint()` (SHA-256), and `diff()` helpers so runs and agents are directly comparable.

2. **`hc` binary framing (`adapters/session_hc/protocol.py` & `adapter.py`):**
   - Verified empirically against `hc 0.1.22` (`hc schema` and `hc connect`):
     - Initial handshake is line-delimited JSON-RPC 2.0 `hello` with `{"framed": true}`.
     - Post-handshake frames use a 9-byte little-endian header `struct.pack("<IBI", channel, kind, length)` followed by `length` payload bytes (`channel=0, kind=0` for RPC calls; `channel=N, kind=0` for newline-delimited `events.subscribe` notifications).
   - `HcFramedClient` runs a background demultiplexing reader thread with zero-race pre-registration buffering for subscription channels and maps `hc` error `data.kind` (`not_found`, `blocked`, `status_mismatch`, `finished`) to typed domain `SessionError` subclasses.
   - `HcSessionAdapter` implements both `SessionPort` and `ReconciliationProbe` (reconciling surviving `hc` terminals after a core crash) and enforces turn-gated sends (refusing `BLOCKED` without `force`, waiting/queuing while `WORKING`).
   - An in-process wire-compatible `MockHcFramedServer` lets `HcSessionAdapter` execute the exact shared `SessionPort` conformance kit in `task check` without requiring an installed `hc` binary in CI, while a tagged `@pytest.mark.e2e` suite runs the same conformance kit against a real local `hc` daemon.

3. **Resolved settings & descriptor recording (`core/kernel/launch.py`, `projections.py`, `event_schemas.py`):**
   - `register_agent_launch_handlers()` wires `agent.spawn` and `pairing.replace` on `CommandBus`, resolving requested settings through the registered `HarnessDriverPort`, emitting versioned `agent.spawned` / `pairing.replaced` events carrying `resolved_settings`, `capability_descriptor`, and `pairing_fingerprint`, folding them into `RosterProjection` (`AgentRecord`), and enqueueing `session.spawn` as a post-commit `PendingEffect`.

4. **First harness driver: Codex (`adapters/harness_codex/`):**
   - Selected Codex because `codex-cli 0.174.0` is locally verifiable and matches `arch_summary.md` §10.7's canonical descriptor.
   - `CodexHarnessDriver` validates requested effort tiers and permission profiles against its `HarnessCapabilityDescriptor`, constructs `--no-daemon`, `--model`, `-c model_reasoning_effort=...`, `-c mcp_servers.swarm.*`, permission flags, and `-C <cwd>` args, and emits complete `ResolvedLaunchSettings`.
   - `CodexTrustJournal` manages `[projects."<path>"]` entries in `$CODEX_HOME/config.toml` using `fcntl.flock` advisory locking, reference-counted leases, atomic temp-file writes, managed section markers (preserving preexisting user trust and unrelated config untouched), and startup reconciliation of dead-PID, inactive-run, and orphaned trust entries.

## Consequences

- `FakeSessionAdapter` and `HcSessionAdapter` share one reusable conformance kit (`tests/contract/session_conformance.py`), preventing test-double drift.
- Architecture guards enforce that `subprocess`, `pty`, and `fcntl` live exclusively inside `adapters/`, that only `adapters/session_hc` (and `core/daemon`) imports `session_hc`, and that concrete adapters remain mutually independent leaves.
- Adding future harness drivers (`harness_claude`, `harness_agy`, `harness_opencode`, `harness_pi`) requires implementing only `HarnessDriverPort` with zero changes to `core/kernel`.
