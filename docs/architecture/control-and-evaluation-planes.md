# Control & Evaluation Planes and Outer Loop

This document describes how M5 implements the Control plane (`arch_summary.md` §7, §11),
the Evaluation plane (§12), the Kernel Scheduler (§5.1, §6), and the full three-plane
`SwarmDaemon` composition root.

## Kernel Scheduler (`core/kernel/scheduler.py`)

- `KernelScheduler` subscribes to `CommandBus` committed events and delivers them to plane
  subscribers via a non-reentrant FIFO queue so follow-up commands commit and drain in
  strict commit-sequence order.
- Priority-heap timers (`schedule_timer`, `cancel_timer`, `cancel_run_timers`) are driven by
  `Clock.monotonic()` (and `ManualClock` in tests) with zero busy-wait (`next_deadline()`,
  `seconds_until_next_timer()`, `wait_and_tick()`).
- Due timers dispatch the internal `deadline.reached` primitive through `CommandBus` as
  `Actor(SERVICE, "scheduler")`. Run timers are cancelled automatically on `run.terminated`.
- Structural `interaction.switched` transitions during an active phase automatically emit
  `phase.ended` and `phase.started` events, building a replayable phase trajectory in
  `ControlProjection.phases`.

## Control Plane (`core/planes/control/`)

All control-plane components import only `core.domain` and `core.kernel` and hold zero
authoritative state outside `CommandBus` projections:

| Component | Module | Primitives / Role |
| --- | --- | --- |
| `ObjectiveManager` | `core/planes/control/objective_manager.py` | `run.create`, `objective.{propose,amend,approve,show}`, `config.{propose,amend,approve,show}`, `start_intake` (D6 star intake), `apply_approved_config` |
| `ControlPolicyEngine` | `core/planes/control/policy_engine.py` | Runs `CONTROL_POLICY` plugins (`static`, `rule_table`, `hybrid`) under deep-frozen `ReadOnlyPluginContext`; enforces `ProposedPrimitive`-only return contract, anti-thrash cooldowns, and `AuthorityGuard` routing |
| `DecisionEngine` | `core/planes/control/decision_engine.py` | `decision.{switch,request,result}`; runs `DECISION` plugins (`none`, `unanimity`, `majority`, `best_of_n`, `truth_wins`, `delegated`; M9: `weighted`, `pareto`, `satisficing`, `argument_based`, `agentic_subrun`); enforces the core truth-wins invariant on `decision.result` for `truth_wins` and `satisficing` (not for adopted `agentic_subrun` results, a non-truth class: ADR 0018 §6); routes `subrun.reported` to the active plugin |
| `ForkService` | `core/planes/control/fork_service.py` | `run.fork` (records `run.forked`), materializes the child (forest from a covering `repo.bundle`, `CommandBus.seed_forked_run`, runtime re-activation, `config_overrides` + `apply` as the forking actor), internal `subrun.report` for decision sub-runs; reconciled on boot. [ADR 0018](../adr/0018-counterfactual-fork-and-agentic-sub-runs.md) |
| `LifecycleManager` | `core/planes/control/lifecycle_manager.py` | `run.{pause,resume,terminate,status}`, `budget.{set,show}`, `escalate`; enforces truth-wins gate on `run.terminate(accepted)`; stops active sessions via `session.stop` and persists `FinalRunReport` to projection + `final_report.json` blob. The internal `run.abandon` (principal `recovery_service`) uses the same handler with the outcome fixed to `aborted`: restart recovery ends a run whose agent sessions are all gone ([health-limits-recovery.md](health-limits-recovery.md)) |

## Evaluation Plane (`core/planes/evaluation/`) & Adapters

- `EvaluationGateway` (`core/planes/evaluation/gateway.py`) handles `evaluation.configure`,
  `evaluation.request`, `evaluation.completed` (service-principal `evaluator_service` only),
  and `evaluation.show`.
- **Producer ≠ Evaluator firewall**: enforced in `core/domain/evaluation.py`
  (`assert_independent_evaluator`), `EvaluationGateway` (at configure, request, and completion),
  `FakeEvaluatorAdapter`, and `ShellEvaluatorAdapter`.
- **Clean-room checkout** (`adapters/evaluator_shell/adapter.py`): starts from `base_dir`,
  applies only allowed candidate source paths, records and blocks any candidate edits or
  deletions touching `protected_paths` (`tests/**`, `eval/**`, `benchmarks/**`), re-overlays
  protected paths from `base_dir`, and executes the command in an isolated subprocess with
  strict timeout and captured stdout/stderr + optional JSON metrics.
- Both `FakeEvaluatorAdapter` and `ShellEvaluatorAdapter` pass the shared `EvaluatorPort`
  conformance kit (`tests/contract/evaluator_conformance.py`).
- **Process diagnostics (M9-T4, [ADR 0019](../adr/0019-m9-dimension-matrix-and-process-diagnostics.md))**:
  `DiagnosticEngine` (`core/planes/evaluation/diagnostics.py`) feeds every committed event to the
  `DIAGNOSTIC` plugins (`plugins/diagnostic`: `premature_convergence`, `minority_neglect`,
  `stagnation`, `excessive_communication`). It records only `diagnostic.raised` (actor
  `service:diagnostic:<id>`, once per subject, with evidence and a `suggested_primitive`) and
  never acts. The rule table adopts suggestions only through the opt-in
  `DIAGNOSTIC_ADAPTIVE_RULES` (`$suggested_primitive`). Findings fold into
  `evaluation.diagnostics`. Fixture traces: `tests/integration/fixtures/diagnostics/`.

## Three-Plane Composition Root (`core/daemon/runtime.py`)

`SwarmDaemon` wires `CommandBus`, `KernelScheduler`, `CompositeEffectDispatcher`
(`SessionSpawnEffectDispatcher` + `ReportPersistEffectDispatcher`), all Execution, Control,
and Evaluation plane services, and all built-in plugins (`topology`, `interaction`,
`decision`, `policy`, `diagnostic`), plus the `ForkService` and `DiagnosticEngine` (M9). See `tests/integration/test_end_to_end_loop_fakes.py` for full
deterministic multi-phase aim→result runs and SQLite event-log replay verification.
