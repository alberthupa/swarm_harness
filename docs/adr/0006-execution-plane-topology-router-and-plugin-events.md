# ADR 0006 — Execution plane topology enforcement, shared-state projection, and plugin events

- **Status:** Accepted
- **Date:** 2026-12-06
- **Milestone:** M4 — Execution plane: agents, topology, router, shared state

## Context

`arch_summary.md` §3.2, §5.1, §9, and §10 require:
1. Only `CommandBus` mutates state or writes to the event log (single-write-path rule).
2. Communication boundaries and shared-state access are enforced at runtime by `TopologyGraph` and `MessageRouter`, not by prompt instructions (D5).
3. Plugins are strictly pure functions returning `Effects` (`AgentDirective | ProposedPrimitive | Emit | Done`) and depend only on `core/domain`.
4. Harness trust leases must be acquired on spawn, torn down on stop/kill, and reconciled on daemon startup (ADR 0005 follow-up, M4-T6).

Four design questions had to be settled cleanly in M4:
1. How do handlers reject execution-plane commands (such as topology-denied messages or invalid agent transitions) while logging denial events atomically through `CommandBus`?
2. Where do blackboard posts, claims, and hypotheses live so they remain deterministically replayable without mutating local state?
3. How do pure interaction plugins emit `Emit(event_type="phase.exit_condition_met", ...)` into the append-only event log without bypassing `CommandBus` or mutating `primitives.yaml`?
4. What is the default topology before `topology.reconfigure` runs?

## Decision

1. **Handler-level typed rejection on `CommandBus`**: `HandlerOutput` supports optional `status`, `reason`, and `error_code` (defaulting to `CommandStatus.ACCEPTED`), and `CommandContext` supplies the immutable `RunProjectionSet`. Handlers such as `MessageRouter`, `AgentManager`, and `SharedStateService` can therefore return `CommandStatus.REJECTED` with logged denial events (`message.denied`, `topology.access_denied`, `primitive.rejected`) and zero `PendingEffectSpec`s — guaranteeing denied messages are logged and never delivered.
2. **Rebuildable `SharedStateProjection`**: Added `PROJECTION_SHARED_STATE = "shared_state"` to `RunProjectionSet` and `ALL_PROJECTION_NAMES` (with graceful empty-default fallback when loading legacy 5-projection snapshots). `SharedStateService` holds zero mutable state; every `blackboard.*`, `hypothesis.*`, and `candidate.*` primitive emits provenance-bearing events folded into `SharedStateProjection` and `CandidatesProjection`.
3. **Bus-owned plugin event recording & post-commit subscriptions**: `CommandBus` exposes `subscribe(listener)` (invoked strictly post-commit, outside `commit_lock`) and `record_plugin_event(...)` (restricted to `POLICY`/`SERVICE` principals and an explicit allow-list of plugin-emitted events such as `phase.exit_condition_met` and `diagnostic.raised`). `InteractionProtocolEngine` subscribes to committed events, invokes pure plugins with a deep-frozen `ReadOnlyPluginContext`, validates returned effects with `validate_plugin_effects()`, translates `AgentDirective` into `agent.send`, and records `Emit` through `CommandBus.record_plugin_event`.
4. **Fail-closed default topology & daemon startup reconciliation**: Until `topology.reconfigure` is applied, `TopologyService.current_graph(run_id)` defaults fail-closed to `isolated`. `SwarmExecutionDaemon` (`core/daemon/runtime.py`) wires the execution plane, `SessionSpawnEffectDispatcher` (which acquires/tears down `HarnessDriverPort` trust leases around `session.spawn` / `session.stop`), and runs `startup_reconcile()` on boot — reconciling storage/pending effects and invoking `reconcile_trust(active_run_ids=...)` across all registered drivers.

## Consequences

- Every execution-plane mutation (agents, topology, routing denials, shared state, plugin exit conditions) passes exclusively through `CommandBus`, keeping `tests/arch/test_only_bus_mutates.py` strictly enforced.
- All 9 topologies are representable by `build_topology_graph(config)` while the v1 active subset (`isolated`, `star`, `mesh`, `blackboard`) is active by default per `arch_summary.md` §17.1.
- Dimension plugins remain independent (`plugins.*` independence contract in `.importlinter`) and import only `core/domain`.
- `HarnessDriverPort.reconcile_trust` distinguishes `active_run_ids=None` (PID liveness only) from `active_run_ids=()` (zero active runs), ensuring clean stale-lease cleanup on daemon restart.
