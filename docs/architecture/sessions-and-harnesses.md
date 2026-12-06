# Sessions, `hc` Adapter, Fake Harness, and Harness Drivers

This document describes how Swarm Harness realizes the session substrate and harness driver boundaries defined in [arch_summary.md](../../arch_summary.md) (§5.1, §10.6–§10.8) and [ADR 0005](../adr/0005-session-port-hc-framing-and-codex-driver.md).

## Overview

All agent sessions are launched, steered, inspected, and terminated strictly behind `SessionPort`, while harness-specific flags, capability descriptors, and trust setup live behind `HarnessDriverPort`:

```text
CommandBus (agent.spawn / pairing.replace)
  ├─ resolves request via HarnessDriverPort (e.g. CodexHarnessDriver)
  ├─ commits agent.spawned / pairing.replaced (with resolved_settings + capability_descriptor)
  └─ post-commit SessionSpawnEffectDispatcher -> SessionPort.spawn(SessionSpawnSpec)
                                                    ├─ FakeSessionAdapter (deterministic tests)
                                                    └─ HcSessionAdapter (framed JSON-RPC over `hc connect`)
```

## Ports and Domain Contracts

- `core/domain/session.py`:
  - `SessionState`, `SessionEventKind`, `LimitKind`, `CwdRebindStrategy`, `PermissionChangeSupport`.
  - `HarnessCapabilityDescriptor` (`models`, `options`, `supports`, `health`, `limits`, `cwd_rebind_strategy`).
  - `ResolvedLaunchSettings` — records both `requested_*` and `resolved_*` fields, plus `comparable_dict()`, `pairing_fingerprint()`, and `diff()`.
  - `SessionSpawnSpec` — enforces mandatory `swarm_run`, `swarm_agent`, `swarm_harness` labels and defaults `no_parent=True`, `outlive_parent=True`, `no_notify=True`.
  - `SessionStatus`, `SendReceipt`, `InterruptResult`, `SessionEvent`, `SessionSubscription`.
  - `HarnessLaunchRequest`, `ResolvedLaunchPlan`, `TrustLease`, `TrustReconciliationReport`.
- `core/domain/ports.py`:
  - `SessionPort`: `spawn`, `send`, `interrupt`, `stop`, `read`, `status`, `list_sessions`, `subscribe`, `capability_descriptor`.
  - `HarnessDriverPort`: `harness_id`, `capability_descriptor`, `resolve_launch`, `setup_trust`, `teardown_trust`, `reconcile_trust`.

## Adapters

### `adapters/session_fake` (`FakeSessionAdapter`)
- Pure in-memory, thread-safe, deterministic `SessionPort` + `ReconciliationProbe`.
- Scriptable via `FakeSessionScript` / `FakeTurnStep` and imperative helpers (`simulate_idle`, `simulate_working`, `simulate_blocked`, `simulate_exited`, `simulate_lost`, `simulate_limit`, `emit_heartbeat`).
- Enforces turn-gated sends (refusing `BLOCKED` without `force`; waiting or FIFO-queuing while `WORKING`, flushing on idle/interrupt).

### `adapters/session_hc` (`HcSessionAdapter` & `HcFramedClient`)
- Spawns `hc connect`, negotiates `hello(framed=true)`, and speaks 9-byte `<IBI` (little-endian `channel`, `kind`, `length`) framed JSON-RPC 2.0.
- Maps `terminal.run`, `terminal.send`, `terminal.interrupt`, `terminal.kill`, `terminal.rm`, `terminal.read`, `terminal.get`, `terminal.list`, `terminal.wait`, and `events.subscribe`.
- Launches every terminal with `swarm_run`, `swarm_agent`, `swarm_harness` labels, `no_parent=True`, `outlive_parent=True`, and `no_notify=True`.
- Implements turn-gated send (`wait_until_idle=True` waits on `terminal.wait`; `wait_until_idle=False` FIFO-queues for background delivery; `BLOCKED` without `force` raises `SessionBlockedError`).
- Implements `ReconciliationProbe.inspect()` so `RestartReconciler` can rebind surviving `hc` terminals by label after a daemon crash.

### `adapters/harness_codex` (`CodexHarnessDriver` & `CodexTrustJournal`)
- Publishes Codex's `HarnessCapabilityDescriptor` and builds concrete launch commands (`--no-daemon`, `--model`, `-c model_reasoning_effort=...`, `-c mcp_servers.swarm.*`, `-c developer_instructions=...`, permission profile flags, `-C <cwd>`, optional prompt).
- Manages workspace trust in `$CODEX_HOME/config.toml` through `CodexTrustJournal`:
  - `fcntl.flock` advisory locking on `<journal>.lock`.
  - Reference-counted leases per canonical workspace path.
  - Preexisting user trust entries and unrelated `config.toml` keys are preserved untouched.
  - Startup `reconcile()` removes dead-PID leases, inactive-run leases, and orphaned managed trust blocks.

## Resolved Settings Recording & Comparison

- `core/kernel/launch.py` provides `register_agent_launch_handlers()` and `SessionSpawnEffectDispatcher`.
- `agent.spawn` and `pairing.replace` emit versioned `agent.spawned` and `pairing.replaced` events carrying `resolved_settings`, `capability_descriptor`, and `pairing_fingerprint`.
- `RosterProjection` (`AgentRecord`) persists both fields in SQLite and reconstructs them deterministically on replay from `events.jsonl`.
- `compare_agent_settings(left, right)` compares two persisted `AgentRecord`s by canonical fingerprint and field-by-field diffs.

## Verification

- **Shared conformance kit** (`tests/contract/session_conformance.py`):
  - Runs against `FakeSessionAdapter` and wire-framed `HcSessionAdapter` in `tests/contract/test_session_contract.py` (default `task check`).
  - Runs against a real local `hc` daemon in `tests/e2e/test_hc_session_conformance_e2e.py` (`task test:e2e`).
- **Driver & recording tests**:
  - `tests/unit/test_codex_driver.py` (arg construction, validation, refcounted trust journal, startup reconciliation, concurrent `flock`).
  - `tests/module/test_launch_settings_recording.py` (bus -> SQLite -> replay -> comparison).
  - `tests/e2e/test_codex_driver_e2e.py` (spawns & stops a real `codex` session through `hc` + cleans up trust journal; `task test:e2e`).
