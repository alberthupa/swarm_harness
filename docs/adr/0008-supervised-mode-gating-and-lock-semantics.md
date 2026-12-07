# ADR 0008 — Supervised-mode approval gating, draft-proposal lock semantics, and per-run ID scoping

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M5 follow-up (triaging `progress/checks/M5-check.md` findings #1–#5)

## Context

The independent M5 checker (`progress/checks/M5-check.md`) returned `PASS-WITH-NITS` and flagged five items:
1. Daemon-wide `_cmd_seq` / `_eval_seq` counters shared across runs risked cross-run `command_id` / `eval_id` collisions under concurrency.
2. In `supervised` approval mode, non-structural primitives (`evaluation.request`, `decision.request`, `blackboard.*`, `candidate.*`) are `swarm_agent: allow` while structural primitives (`topology.reconfigure`, `interaction.switch`, `decision.switch`, `evaluation.configure`, `agents.*`, `objective.amend`, `config.amend`, `run.terminate`) are `by_mode`. The checker asked for an explicit ADR settling whether `supervised` mode gates structural changes only or also evidence/decision triggers before M8-T5 approval gates.
3. `objective.propose` and `config.propose` carried `lock_dimension` in `primitives.yaml`, which blocked even initial D6 draft proposals when the user locked a dimension.
4. `ObjectiveManager.apply_approved_config` did not guard on `run_state.status` being `running+`.
5. `CleanRoomContext.candidate_dirs` defaulted to `()` with `# type: ignore[assignment]`.

## Decision

1. **Per-run ID, timer, and bus idempotency scoping (Finding #1):**
   - Every internal ID generator (`KernelScheduler`, `EvaluationGateway`, `DecisionEngine`, `ObjectiveManager`, `ControlPolicyEngine`, `InteractionProtocolEngine`, `AgentManager`) keys its monotonic counter by `RunId` under a lock and namespaces emitted IDs with `run_id` (`env_{run_id}_{prefix}_{seq:06d}`, `cmd_{run_id}_{prefix}_{seq:06d}`, `eval_{run_id}_{seq:04d}`).
   - `KernelScheduler` keys active timers by `(run_id, timer_id)` so concurrent runs can independently use identical logical timer names (e.g. `"heartbeat"`).
   - `CommandBus._outcomes_by_command_id` is scoped by `(run_id, command_id)` to match `StoragePort.load_command_outcome(run_id, ...)`.
2. **Supervised-mode gating policy (Finding #2):**
   - Per `arch_summary.md` §8.4, `supervised` mode gates **structural** mutations (`structural: true`, `by_mode`) — including `topology.reconfigure`, `interaction.switch`, `decision.switch`, `evaluation.configure`, `agents.*`, `objective.amend`, `config.amend`, and `run.terminate`.
   - Non-structural evidence-gathering and collaboration primitives (`evaluation.request`, `decision.request`, `blackboard.*`, `candidate.*`, `hypothesis.*`, `escalate`) remain `allow` by default so agents and policies can gather independent evidence and surface proposals without deadlocking every turn, while never being able to change topology/protocols/evaluators/roster or terminate the run without `approval.grant`.
   - **Downstream M8-T5 extension:** M8-T5 (Approval gates) will expose per-run `actor_permission_overrides` (already supported by `AuthorityGuard` and `AuthorityStateView`) so operators can optionally tighten `evaluation.request` or `decision.request` to `by_mode` on high-scrutiny runs and configure optional auto-approve timeouts (`arch_summary.md` §8.4).
3. **Draft proposals vs. dimension locks (Finding #3):**
   - `objective.propose` and `config.propose` are non-structural draft proposals and do not carry `lock_dimension` in `primitives.yaml`. Locks (`lock.set objective`, `lock.set config`) freeze approved/amended state (`objective.amend`, `objective.approve`, `config.amend`, `config.approve`).
   - In addition, `ObjectiveManager` refuses to auto-approve a proposed objective or config in `autonomous` mode for non-user actors if either `objective` or `config` is locked, transitioning to `awaiting_approval` so the user retains the last word.
4. **Run-state guard & `CleanRoomContext` immutability (Findings #4 & #5):**
   - `ObjectiveManager.apply_approved_config` returns `()` without dispatching commands unless `run_state.status` is in `{running, evaluating, deciding}`.
   - `CleanRoomContext.candidate_dirs` uses `field(default_factory=lambda: MappingProxyType({}))` and freezes any mapping passed at construction.

## Consequences

- Multiple concurrent runs on a single `SwarmDaemon` have isolated IDs, timers, and idempotency caches.
- Supervised mode matches `arch_summary.md` §8.4 unambiguously, with a clear, tracked hook in M8-T5 for optional stricter per-run gating and timeouts.
- D6 intake works cleanly even when dimensions are pre-locked, while preserving user last-word guarantees.
