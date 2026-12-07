# ADR 0007 — Control & Evaluation planes, FIFO kernel scheduler, and truth-wins firewall

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M5 — Control + evaluation planes; first end-to-end loop

## Context

`arch_summary.md` §1.2, §5.1, §6, §7, §9, §11, and §12 establish four core constraints for M5:
1. **Plane isolation**: `core.planes.execution`, `core.planes.control`, and `core.planes.evaluation` must not import each other; all coordination flows through `CommandBus`, `KernelScheduler`, and rebuildable projections.
2. **Single write path**: Objectives, configurations, phase transitions, control-policy proposals, evaluations, decisions, and run termination must mutate state solely through `CommandBus`.
3. **Producer ≠ Evaluator firewall**: A candidate's author may never verify their own candidate, and artifact evaluation runs in a clean-room checkout where protected evaluation paths (`tests/**`, `eval/**`, `benchmarks/**`) are overlaid from the base tree to defeat reward hacking.
4. **Hard truth-wins invariant**: `truth_wins` and `satisficing` cannot resolve to accepted or unlock `run.terminate(accepted)` based on peer applause or self-assertion; they require an independent artifact evaluation bound to the candidate's current revision with `constraints_satisfied == true`.

## Decision

1. **Rebuildable `ControlProjection` and `EvaluationProjection`**: Added `PROJECTION_CONTROL = "control"` and `PROJECTION_EVALUATION = "evaluation"` to `RunProjectionSet` and `ALL_PROJECTION_NAMES` (with graceful empty-default fallback when loading legacy snapshots). Every objective revision, config revision, phase record, decision record, escalation, final report, evaluator config, evaluation request, and evaluation result is deterministically folded from the append-only event log.
2. **Non-reentrant FIFO `KernelScheduler` + `ManualClock` in `core/kernel/scheduler.py`**: `KernelScheduler` subscribes once to `CommandBus`, drains committed events iteratively via a FIFO queue (avoiding recursive re-entrancy when subscribers dispatch follow-up commands), manages priority-heap one-shot and periodic timers backed by `threading.Event` wakeup (zero busy-wait), dispatches due timers strictly via the internal `deadline.reached` primitive (`Actor(SERVICE, "scheduler")`), cancels run timers automatically on `run.terminated`, and records `phase.ended`/`phase.started` transitions on `interaction.switched` during active runs.
3. **Defense-in-depth enforcement of Producer ≠ Evaluator and Truth-Wins**:
   - **Pure domain**: `assert_independent_evaluator()` (`core/domain/evaluation.py`) and `find_verified_independent_evaluation()` (`core/domain/decision.py`) encode the exact identity, revision, criteria, and `constraints_satisfied == True` checks.
   - **Adapters**: Both `FakeEvaluatorAdapter` and `ShellEvaluatorAdapter` call `assert_independent_evaluator()` on every `evaluate(request)`. `ShellEvaluatorAdapter` builds an isolated temporary clean-room checkout from `base_dir`, blocks and records candidate modifications/deletions touching `protected_paths`, and overlays protected paths from `base_dir` before running the verification command under a strict timeout.
   - **EvaluationGateway**: Rejects roster-agent ids at `evaluation.configure`, rejects producer-evaluator collisions at `evaluation.request` (logging `evaluation.denied`) and `evaluation.completed`, marks late/out-of-revision results `stale=True`, and submits completed results solely via the service-principal `evaluation.completed` primitive (`Actor(SERVICE, "evaluator_service")`).
   - **DecisionEngine & LifecycleManager**: Both `decision.result` and `run.terminate(outcome="accepted")` re-verify `find_verified_independent_evaluation()` whenever the active decision protocol is truth-based (`truth_wins`, `satisficing`), rejecting unverified acceptance with `error_code="truth_invariant_violation"`.
4. **Post-commit `CompositeEffectDispatcher` + `ReportPersistEffectDispatcher`**: `LifecycleManager` emits `run.finalizing`, `agent.exited` for active agents, `run.report.written`, and `run.terminated` atomically, paired with `session.stop` and `report.persist` pending effects so active sessions stop, trust leases release, and `final_report.json` is written to `StoragePort` post-commit without touching storage from the control plane.
5. **Full three-plane composition root (`SwarmDaemon`)**: `core/daemon/runtime.py` adds `SwarmDaemon` wiring `CommandBus`, `KernelScheduler`, Execution, Control, and Evaluation planes, plus all 20 built-in plugins (`topology`, `interaction`, `decision`, `policy`), while preserving `SwarmExecutionDaemon` for M4 callers.

## Consequences

- Complete multi-phase runs (`aim → intake → phase 1 → phase 2 → independent evaluation → decision → terminate`) run deterministically on fakes and are 100% replayable from offset 0 or any mid-stream offset.
- Neither a rogue plugin, a cheating candidate modifying test files, a self-evaluating author, nor a premature `run.terminate(accepted)` call can bypass the evaluation firewall or truth-wins invariant.
- All 13 `.importlinter` contracts remain enforced, including strict mutual independence across all three planes, all concrete adapters (`evaluator_fake`, `evaluator_shell` added), and all seven dimension plugin packages.
