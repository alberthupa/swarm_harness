# Checker verdict — M5 Control + evaluation planes; first end-to-end loop

- Commit/tag checked: `4c88372` (merge of `m05-control-evaluation-loop`) / tag `m5-done`
- `task check`: PASS (ruff format/check clean; mypy strict clean, 169 source files; 348 core + 26 arch + 5 integration + 4 event-contract tests passed; import-linter **13 kept, 0 broken**)
- `task arch`: PASS (13 contracts kept; 26 arch tests passed, incl. M5 plugin-purity, plane-isolation, and `tests/checker/m1/` repro 8/8)
- M5 test surface: unit `test_run_lifecycle`, `test_control_policy`, `test_decision_plugins`; module `test_objective_intake`, `test_scheduler`, `test_control_policy_engine`, `test_decision_engine`, `test_evaluation_gateway`, `test_lifecycle_termination`; contract `test_evaluator_contract`; integration `test_end_to_end_loop_fakes` — all collected and passing.
- Overall: **PASS-WITH-NITS**
- Blocking findings: none
- Non-blocking nits: 5 (see "Findings worth flagging" — latent correctness issues for M6+; #1 and #2 should be triaged before M6)

## Per-task audit
- **M5-T1 Objective manager + intake (D6)** — PASS. `core/domain/lifecycle.py` defines `RunLifecycleState`, terminal sets, and `parse_run_state`; `ObjectiveManager` (`core/planes/control/objective_manager.py`, 862 L) handles `run.create`, `objective.{propose,amend,approve,show}`, `config.{propose,amend,approve,show}`, `start_intake`, `apply_approved_config` strictly through `CommandBus`. Versioned objectives/configs fold into rebuildable `ControlProjection`; `tests/module/test_objective_intake.py` proves supervised lifecycle + versioning + replay.
- **M5-T2 Scheduler / outer loop** — PASS. `KernelScheduler` + `ManualClock` + `ScheduledTimer` (`core/kernel/scheduler.py`, 497 L): non-reentrant FIFO event queue, priority-heap one-shot/periodic timers, `threading.Event`-backed `wait_and_tick` with **zero busy-wait**, `deadline.reached` dispatched as a service primitive, automatic timer cancel on `run.terminated`, `phase.ended`/`phase.started` on `interaction.switched`. Deterministic tick tests pass.
- **M5-T3 Control policy engine (static + rule table + hybrid)** — PASS. Pure plugins in `plugins/policy/` (import only `core.domain`) return only `ProposedPrimitive`; `ControlPolicyEngine` rejects forbidden effects (`PluginError`), enforces anti-thrash cooldowns, and routes every policy & hybrid agent proposal through `CommandBus` under `AuthorityGuard`. `test_control_policy_engine.py` proves autonomous auto-apply, supervised PENDING_APPROVAL, dimension-lock denial, and agent-proposal authority.
- **M5-T4 Decision engine (subset)** — PASS. Five plugins (`none`, `unanimity`, `majority`, `best_of_n`, `truth_wins`) in `plugins/decision/builtin.py`. `DecisionEngine` re-checks `find_verified_independent_evaluation` for every `decision.result` under truth-based protocols and rejects with `truth_invariant_violation`. Reducer unit tests + bus module tests pass.
- **M5-T5 Evaluation gateway + shell evaluator + fake evaluator** — PASS. `EvaluationGateway` rejects roster-agent evaluators at configure (logs `evaluation.denied`), enforces producer≠evaluator at request/completed, marks late results `stale=True`, and commits via the service-principal `evaluation.completed` only. `ShellEvaluatorAdapter` builds a clean-room checkout with protected-path overlay (defeats reward hacking); `FakeEvaluatorAdapter` obeys the same contract. Shared `EvaluatorPort` conformance kit green for both. `test_producer_cannot_self_verify_*` proves self-verification is impossible.
- **M5-T6 Lifecycle/termination** — PASS. `LifecycleManager` (382 L) handles `run.pause/resume/terminate/status`, `budget.set/show`, `escalate`; truth-wins terminate guard; clean shutdown (`session.stop` effects + `agent.exited` + trust lease release); `FinalRunReport` persisted as `final_report.json` blob + projection via `ReportPersistEffectDispatcher`/`CompositeEffectDispatcher`. Tests prove all three outcomes, guard, shutdown, blob, and SQLite replay.
- **M5-T7 First end-to-end on fakes** — PASS. `SwarmDaemon` (`core/daemon/runtime.py`, 414 L) wires `CommandBus`, `KernelScheduler`, all three planes and all 20 built-in plugins with no cross-plane imports. `test_end_to_end_loop_fakes.py` proves deterministic aim→intake→phase1(isolated/independent_exploration)→phase2(blackboard/peer_review)→independent eval→truth_wins→terminate→clean shutdown→full & mid-stream SQLite replay, plus a supervised clean-room `ShellEvaluatorAdapter` E2E that catches a reward-hacking candidate.

## Architecture / test-quality audit
- Hard invariants genuinely enforced (defense-in-depth, not just claimed): the truth-wins gate is re-checked at domain (`find_verified_independent_evaluation`), plugin (`builtin.py:419`), engine (`decision_engine.py:215`), and terminate (`lifecycle_manager.py:239`).
- Producer≠evaluator firewall enforced at configure/request/completed; `evaluation.completed` is internal-principal-only (`internal_principal_required`).
- Scheduler is FIFO non-reentrant; timers fire only through the `deadline.reached` bus primitive; no busy-wait.
- Determinism/replay: E2E asserts seq-0 and mid-stream replay projection equality.
- Guards honest: `.importlinter` leaf-adapter independence includes `evaluator_fake`/`evaluator_shell`; `tests/arch/test_architecture_guards.py` proves control↔evaluation, decision↔policy, evaluator_shell↔evaluator_fake imports fail; `tests/arch/test_plugin_purity.py` runs all 20 plugins under a frozen `ReadOnlyPluginContext`.
- No live models in the default suite: everything runs on fakes + SQLite.

## Findings worth flagging (non-blocking for M5 DoD; triage before M6)

All five below are **latent** — the current suite exercises single-run-on-fakes scripts and does not trip them. None violates M5's DoD as written. #1 and #2 will bite at M6+ (prototype parity, health, concurrent agents), so record them as follow-up tasks (new `M6-T*` or a small `M5-T8` cleanup) rather than treating M5 as fully closed.

1. **Shared time/count/id counters are instance-wide, not per-run.** `KernelScheduler._cmd_seq`, `EvaluationGateway._eval_seq`/`_cmd_seq`, `DecisionEngine._cmd_seq`, and `ObjectiveManager._cmd_seq` are daemon-lifetime counters shared across every run. With two concurrent runs this produces duplicate `command_id`s and duplicate `eval_id`s across runs, and the idempotency/dedup path may collapse distinct commands.
   - *Why it's latent:* the E2E determinism test compares two **sequential** runs that reset per-run state, so it never sees the collision.
   - *Fix:* key each counter by `RunId` (or namespace the token with `run_id`), and add a two-concurrent-runs test asserting unique ids + independent idempotency.
   - *Reference:* `core/kernel/scheduler.py:151`, `core/planes/evaluation/gateway.py:108-109`, `core/planes/control/decision_engine.py:105`, `core/planes/control/objective_manager.py:104`.

2. **Supervised approval mode does not gate the follow-on steps.** Only structural primitives are `swarm_agent: by_mode`; `evaluation.request`, `decision.request`, `evaluation.configure`, `blackboard.*`, and `candidate.*` are `swarm_agent: allow`. So in `supervised` mode a swarm agent can request an evaluation or trigger a decision (and configure evaluators / post to the blackboard) with no human approval, even though the structural transitions correctly queue as `PENDING_APPROVAL` (`tests/module/test_control_policy_engine.py:94`).
   - *Why it matters:* the owner's "supervised" intent (and M8 approval gates) implies the operator/user has meaningful gating over the run's key milestones, not just topology/interaction/decision switches.
   - *Action:* this is a design decision, not a bug to silently patch. Record an ADR either (a) promoting the consequential non-structural primitives (`evaluation.request`, `decision.request`, `evaluation.configure`) to `by_mode`, or (b) documenting explicitly that supervised mode only gates structural change. Decide before M8-T5 approval gates.
   - *Reference:* `primitives.yaml` (`evaluation.request`, `decision.request`, `evaluation.configure` = `allow`), `core/kernel/authority.py:177-198`.

3. **`objective.propose` / `config.propose` inherit dimension locks.** Both carry `lock=objective`/`lock=config` in `primitives.yaml`, so once the objective/config dimension is locked, the very first draft *proposal* in the D6 intake flow is denied for non-user actors (`dimension_locked`). This is almost certainly unintended — a lock should freeze approved state, not block drafting a proposal.
   - *Fix:* give propose/amend distinct lock semantics (or exempt `*.propose` from the dimension lock), and add a locked-objective intake test.
   - *Reference:* `primitives.yaml` (`objective.propose`, `config.propose`), `core/kernel/authority.py:119-132`.

4. **`auto_apply_approved_config` can spawn into a non-running run.** When `SwarmDaemon(auto_apply_approved_config=True)` and an approved config exists while the run is still `DRAFT`, `apply_approved_config` dispatches `agent.spawn` against a non-running run and relies on the session/driver layer to reject it. A state guard (`run_state.status` must be `running`+) inside `apply_approved_config` would fail cleanly and avoid a confusing rejected-spawn path.
   - *Fix:* guard `apply_approved_config` on run state; test that DRAFT never spawns.
   - *Reference:* `core/planes/control/objective_manager.py:707-731`.

5. **Code smell:** `CleanRoomContext` is a `frozen=True, slots=True` dataclass with `candidate_dirs: Mapping[str, str] = ()` (an immutable empty tuple as a mutable-mapping default). Harmless today but inconsistent; use `field(default_factory=dict)` with a frozen wrapper or `MappingProxyType`. Reference: `core/planes/evaluation/gateway.py:64-72`.

## Recommendation
Accept M5 as **PASS-WITH-NITS**: every task DoD is met, the full `task check` gate is green (13/13 import-linter contracts kept), and the two hard invariants (truth-wins firewall + producer≠evaluator / clean-room) are enforced with defense-in-depth and proven by negative tests. Owner should log findings #1–#4 as follow-up tasks: **#1 (per-run id counters) and #2 (supervised-mode gating decision — ADR)** before starting M6, since prototype-parity/concurrency and M8 approval gates depend on them; #3/#4 as quick fixes during M6; #5 cosmetic. Advance to M6 once those follow-ups are recorded.
