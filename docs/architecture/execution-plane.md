# Execution Plane & Dimension Plugins (M4)

This document explains how Milestone M4 implements the Execution plane, topology
enforcement, shared state, interaction protocol engine, and daemon trust-journal
lifecycle (`arch_summary.md` §5.1, §9, §10.1, §10.3, §10.4, §10.8).

## Components

| Component | Module | Responsibility |
| --- | --- | --- |
| Agent lifecycle domain | `core/domain/agents.py` | Pure `AgentLifecycleState` (`created`, `starting`, `working`, `idle`, `done`, `blocked`, `exited`, `lost`, `failed`), transition table `ALLOWED_AGENT_TRANSITIONS`, `validate_agent_transition`, `SessionState` mapping. |
| Agent manager | `core/planes/execution/agent_manager.py` | Handles `agent.spawn`, `agent.kill`, `agent.restart`, `agents.expand`, `agents.reduce`, `agent.send`, `pairing.replace`, `observe_session`, `agent.health.changed` through `CommandBus`; dispatches session operations strictly post-commit via `SessionPort`; translates `SessionEvent` push telemetry via `ingest_session_event()` and stall signals via `report_stall()`. |
| Topology graph model | `core/domain/topology.py` | Pure `config -> graph` builder (`build_topology_graph`) representing all 9 topologies (`singleton`, `isolated`, `star`, `hierarchy`, `linear`, `sparse`, `mesh`, `blackboard`, `hybrid`), `V1_ACTIVE_TOPOLOGIES` (`isolated`, `star`, `mesh`, `blackboard`), and `TopologyGraph.evaluate(caller, operation, target)` implementing `arch_summary.md` §10.3. |
| Topology service | `core/planes/execution/topology.py` | Handles `topology.reconfigure` and `topology.show` via `CommandBus`; derives live `TopologyGraph` purely from immutable projections (fail-closed `isolated` default). |
| Message router | `core/planes/execution/router.py` | Enforces `TopologyGraph.evaluate()` on `message.send` (direct & broadcast) and provides `check_access()` / `deny_access_output()` to `SharedStateService`. Denied messages emit `message.denied` + `primitive.rejected` and ZERO `PendingEffectSpec`s, so denied messages are never delivered. |
| Shared state | `core/planes/execution/shared_state.py` & `core/domain/projections.py` | Handles `blackboard.{post,read,claim}`, `hypothesis.{add,dismiss,reopen}`, and `candidate.{publish,approve,object}` via `CommandBus` with router enforcement and full provenance, folding into rebuildable `SharedStateProjection` and `CandidatesProjection`. |
| Plugin registry & context | `core/kernel/plugins.py` | Versioned `PluginRegistry`, deep-frozen `ReadOnlyPluginContext`, and `validate_plugin_effects()` purity guard. |
| Interaction engine | `core/planes/execution/interaction_engine.py` | Handles `interaction.switch` / `interaction.show`; subscribes post-commit to `CommandBus`; activates/deactivates interaction plugins; translates `AgentDirective` -> `agent.send`, `Emit` -> `CommandBus.record_plugin_event`, `ProposedPrimitive` -> recorded/optional proposals. |
| Built-in plugins | `plugins/topology/builtin.py`, `plugins/interaction/{independent_exploration,deliberation,peer_review,coordination,argumentation}.py` | Pure, mutually independent dimension plugins importing only `core/domain`. Verified by the shared conformance kit (`tests/contract/plugin_conformance.py`). M9 adds delegation, competition, blackboard collaboration, emergent, negotiation, adversarial reasoning and synthesis (ADR 0019). |
| Topology spec (M9-T1) | `core/domain/topology.py` (`normalize_topology_spec`, `topology_config_from_spec`) | All nine topologies are live. `topology.reconfigure` records a declarative spec: `hub`, `parents`, `stages`, `edges` as `{from, to}`, hybrid `subgraphs`, `blackboard_slices`, `allow_peer_candidate_read`. The graph is rebuilt from the spec, so hierarchy and hybrid replay exactly. Matrix: `tests/module/test_topology_matrix_full.py`. |
| Daemon composition root | `core/daemon/runtime.py` | `SwarmExecutionDaemon` wires storage, session port, harness drivers, plugins, bus, and execution plane; runs `startup_reconcile()` on boot (storage/effect reconciliation + `HarnessDriverPort.reconcile_trust(active_run_ids=...)`). |

## Trust journal lifecycle (M4-T6)

- Before `SessionPort.spawn(spec)`, `SessionSpawnEffectDispatcher` acquires a reference-counted `TrustLease` via `driver.setup_trust(run_id, agent_id, workspace_path)` whenever a driver is registered and `spec.cwd` is set. If `spawn` raises, the lease is immediately released.
- On `session.stop` (`agent.kill`, `agents.reduce`, `agent.restart`, `pairing.replace`), the session is stopped and `driver.teardown_trust(lease)` releases the lease.
- On daemon startup (`SwarmExecutionDaemon.startup_reconcile()`), active non-terminated run IDs are discovered from durable projections and passed to `driver.reconcile_trust(active_run_ids=...)` so dead-PID, inactive-run, and orphaned trust entries are cleaned up automatically.

## Architecture decision record

See [ADR 0006](../adr/0006-execution-plane-topology-router-and-plugin-events.md).
