# Checker verdict — M4 Execution plane: agents, topology, router, shared state

- Commit/tag checked: `393bb12` (merge of `m04-execution-plane`) / tag `m4-done`
- `task check`: PASS (ruff format/check clean; mypy strict clean; all core + arch + integration + event-contract tests passed; import-linter **13 kept, 0 broken**)
- `task arch`: PASS (13 contracts kept; 22 arch tests passed, incl. M4 plugin-purity & plane-isolation guards)
- M4 test surface: **66 tests** across unit/module/contract/integration collected and passing
- Overall: **PASS**
- Blocking findings: none

## Per-task audit
- **M4-T1 Agent manager** — PASS. `core/domain/agents.py` defines `AgentLifecycleState` (9 states), a complete `ALLOWED_AGENT_TRANSITIONS` table, `validate_agent_transition`, and `session_state_to_agent_state`. `core/planes/execution/agent_manager.py` (826 L) drives `agent.spawn/kill/restart`, `agents.expand/reduce`, `agent.send`, `pairing.replace`, `observe_session`, `agent.health.changed`, `ingest_session_event`, `report_stall`; spawns/kills flow through `SessionPort` via the effect dispatcher. State-machine + module tests cover transitions and port routing.
- **M4-T2 Topology service** — PASS. `core/domain/topology.py` (885 L) is a pure graph model: `TopologyKind` covers all nine topologies, `V1_ACTIVE_TOPOLOGIES` activates the v1 subset, and `TopologyGraph.evaluate()` implements the per-kind matrix. `config → graph` via pure `build_topology_graph`. `TopologyService` (`core/planes/execution/topology.py`) handles `topology.reconfigure`/`topology.show` through `CommandBus` upserts; 11 unit tests exercise every topology and bus reconfiguration.
- **M4-T3 Message router** — PASS. `core/planes/execution/router.py` registers `message.send` and enforces `TopologyGraph.evaluate()` on direct + broadcast. On denial it emits `message.denied` + `primitive.rejected` with **zero `PendingEffectSpec`s**, so denied messages can never reach `SessionPort` (verified: integration test asserts the denied body string is absent from session reads). `check_access`/`deny_access_output` are reused by all shared-state primitives. 32 table-driven cases cover the arch §10.3 rows across v1 topologies.
- **M4-T4 Shared state** — PASS. `SharedStateService` (`core/planes/execution/shared_state.py`, 554 L) registers all 9 primitives (`blackboard.post/read/claim`, `hypothesis.add/dismiss/reopen`, `candidate.publish/approve/object`), routes each through `MessageRouter` before applying, rejects illegal transitions (already-claimed, not-open, not-dismissed, bad/duplicate revision, unknown target) with structured `_reject` outputs, and records full provenance (actor id+kind, cause, phase) on every event. Holds **zero authoritative mutable state** — everything folds into rebuildable `SharedStateProjection`/`CandidatesProjection` (`core/domain/projections.py`, `core/kernel/projections.py`). SQLite persistence + deterministic replay asserted.
- **M4-T5 Interaction protocol engine + plugins** — PASS. Three pure plugins (`independent_exploration`, `deliberation`, `peer_review`) import **only `core.domain`** (confirmed by grep + purity guard) and emit `phase.exit_condition_met` on their exit conditions. `InteractionProtocolEngine` (`core/planes/execution/interaction_engine.py`) translates `AgentDirective → agent.send`, `Emit → record_plugin_event`, `ProposedPrimitive → recorded/optional PROPOSAL dispatch`, `Done → deactivation`; subscribes to committed events and ignores its own directive/exit events to prevent feedback loops. Shared conformance kit (`tests/contract/plugin_conformance.py`) passes 12/12 across all 9 topology + 3 interaction plugins.
- **M4-T6 Trust journal lifecycle & startup wiring** — PASS (closes the M3 nit). `SessionSpawnEffectDispatcher` (`core/kernel/launch.py`) now acquires `setup_trust` **before** `session.spawn` (rolls back the lease if spawn raises), releases any superseded lease on restart/pairing-replace, and tears down the lease on `session.stop` inside a `finally`. `SwarmExecutionDaemon.startup_reconcile` (`core/daemon/runtime.py`) runs `RestartReconciler`, discovers active non-terminated runs, and calls `reconcile_trust(active_run_ids=...)` across every registered driver. `HarnessDriverPort.reconcile_trust`/`CodexHarnessDriver.reconcile_trust` distinguish `()` (zero active runs) from `None` (PID-only). Bus-driven tests assert a spawned Codex agent gets a real trust-journal lease and that kill tears it out of the on-disk `config.toml`; daemon-boot test seeds dead-PID/inactive/orphan leases and asserts only the live one survives.

## Architecture / test-quality audit
- Guards verified to **fire** (injected, observed BROKEN, reverted; tree left clean):
  - Added `from swarm_harness.plugins.topology.builtin import …` into `plugins/interaction/deliberation.py` → contract **#13 "Dimension plugins are mutually independent" BROKEN** as expected.
  - Added the same import into `core/planes/execution/router.py` → contract **"Planes import only kernel and domain internally" BROKEN** as expected.
- Plugin purity: `tests/arch/test_plugin_purity.py` runs all 12 built-in plugins under a frozen `ReadOnlyPluginContext` and rejects any impure effects.
- No live models in the default suite: everything runs on fakes + SQLite; the integration test exercises topology → router → shared-state → interaction → trust end-to-end on fakes.
- Event schemas: all M4 event types (`message.sent`, `message.denied`, `topology.access_denied`, `blackboard.posted/claimed`, `hypothesis.added/dismissed/reopened`, `candidate.published/approved/objected`, `phase.exit_condition_met`, `interaction.switched`) are registered in `core/domain/event_schemas.py` and pass the schema contract.
- Determinism: replay of a full multi-topology, multi-phase run reproduces the live projection set exactly.

## Non-blocking observations (not blocking)
- `README.md:43` still said M4 was "awaiting checker review" — updated with this verdict.
- M5 and beyond remain untagged/unstarted, as expected.

## Recommendation
Accept M4 — every task DoD is met, the full `task check` gate is green (13/13 import-linter contracts kept), guards genuinely fire, and the M3 trust-wiring nit (M4-T6) is fully closed with bus-driven and boot-reconciliation tests. Advance to M5.
