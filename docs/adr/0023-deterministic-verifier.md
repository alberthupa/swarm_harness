# ADR 0023 — Standalone Deterministic Verifier, Mid-Run Checkpoints, and Truth-Wins Hardening

- **Status:** Accepted
- **Date:** 2026-12-18
- **Scope:** Phases 1–5 (`swarmh.verifier`, `adapters/evaluator_deterministic`, `core/planes/evaluation`, `core/domain/decision`, `plugins/policy/rule_table`, `clients/web`)

## Context

Prior to this change, `swarmh` supported independent evaluation via `ShellEvaluatorAdapter` and `DocumentRulesEvaluator`, but lacked:

1. A pure, standalone deterministic verification engine reusable outside the daemon with zero I/O or hidden state.
2. Safe, non-authoritative mid-run progress checkpoints (`evaluation.checkpoint`) that report how a swarm is doing without blocking the command bus, altering run lifecycle status, or authorizing truth-based decisions.
3. Generic support for operator-pinned ad-hoc evaluation scripts (`script.run`) and continuous numeric metrics/leaderboard trajectories (e.g., for optimization or competition workflows such as Kaggle) without embedding domain-specific logic in harness core.
4. Hardened truth-wins gating where newer failures or pending/failed/superseded retries cannot expose an older passing evaluation, and where protected-path tampering or unpinned working directories cannot pass authoritative decision gates.

## Decision

### 1. Standalone pure engine (`swarmh.verifier`)

- `src/swarmh/verifier/` implements the canonical spec, check registry, scoring, verification engine, and progress/delta aggregator with zero imports from any other `swarmh.*` package and zero direct filesystem/clock/network/subprocess I/O.
- Enforced by two `.importlinter` contracts (`verifier-is-standalone` and `only-adapters-import-verifier`) plus AST purity guards in `tests/arch/test_architecture_guards.py`.
- Only leaf adapters (`swarmh.adapters.*`, wired by the composition root `swarmh.core.daemon`) may import `swarmh.verifier`.
- Built-in check families cover `file.*`, `json.*`, `text.*`, `markdown.*`, `csv.*`, `run.*` (pre-publication run facts), and `script.run` (generic operator-pinned ad-hoc script execution behind an injected `CommandExecutor` port that parses structured numeric metrics and findings).
- `ProgressSummary` tracks both pass/fail check scores (`score_bps`, `required_passed/required_total`) and optional continuous numeric metrics (`primary_metric`, `direction: "maximize" | "minimize"`, `best_metric_value`) without cross-candidate cherry-picking.

### 2. `SnapshotReader` port, isolated adapter, and persistent blob cache

- `core/domain/ports.py` defines `SnapshotEntry`, `SnapshotReader` (`manifest`, `read_bytes`), and `EvaluatorConfigValidator`. Both `GitWorkspaceAdapter` and `FakeWorkspaceAdapter` implement `SnapshotReader`.
- `src/swarmh/adapters/evaluator_deterministic/` (`eval:deterministic`, registered in `LocalSwarmd` without changing default launch behavior) materializes immutable clean-room overlays from `base_sha` + `allowed_paths`, rejects path traversal/symlinks/size-cap overflows, restores `protected_paths` from `base_sha`, and records `protected_path_violations` (which force `verdict = "fail"`).
- Execution runs in an isolated subprocess worker (`SubprocessRunner` / `worker_entry.py`) with timeouts, output caps, and explicit `allow_network` opt-in.
- Content-addressed report caching persists canonical reports as blobs in `StoragePort` (`eval_cache/<verification_key>.json`) across daemon restarts, and is bypassed whenever any check sets `allow_network: true` or `cacheable: false`.

### 3. Dual event contract, `usage` modes, and `operator_only` redaction

- Mid-run checkpoints emit `evaluation.checkpoint.requested` and `evaluation.checkpoint.completed`, folding into `EvaluationProjection.{checkpoints, pending_checkpoints, latest_checkpoint_id}` without transitioning `run_state.status` or affecting phase exits, decisions, or ledger scores.
- Authoritative evaluations emit `evaluation.requested`, `evaluation.completed`, `evaluation.failed`, and `evaluation.superseded`.
- Deterministic evaluator configs declare `usage: "checkpoints_only" | "decision_only" | "both"`. Entries with `usage: "checkpoints_only"` are excluded from `sdk/run_config.py` default decision switching, competition defaults, and policy evaluation rules.
- `evaluation.checkpoint` allows `swarm_agent` by default (bounded by per-run quota and rate limit in `EvaluationGateway` plus coalescing and `checkpoint_busy` backpressure).
- Findings with `visibility: "operator_only"` are stripped (along with private blob references/digests) from shared events and persisted only in `eval_private/<eval_id>.json` blobs, exposed via `evaluation.show` strictly to `USER` and `OPERATOR` principals.

### 4. Async priority coordinator and two-layer crash recovery

- `EvaluationCoordinator` (`core/planes/evaluation/coordinator.py`) implements `EffectDispatcher` for `PendingEffectSpec("evaluation.execute")`, using a bounded `PriorityQueue` (`decision` ahead of `checkpoint`) and a single serialized daemon completion pump under `LocalSwarmd._runtime_lock`. Worker threads never call `CommandBus.dispatch` directly.
- **Layer A** (`PendingEffectSpec` outbox + `RestartReconciler`) protects against crashes before enqueue. **Layer B** (`EvaluationGateway.resume_pending` called by `RunRecovery`) requeues unfinished pending checkpoints and deterministic decision requests whose terminal commit did not survive a crash, deduplicated by `(run_id, eval_id)`.

### 5. Authoritative decision gating and newest-first truth-wins eligibility

- When a deterministic verifier is configured with `usage: "both" | "decision_only"`, it is enforced as the sole decision evaluator (`ambiguous_decision_evaluator` rejects weaker fallback evaluators).
- Deterministic decision requests pin candidate revisions, `tree_commit`, criteria revision, profile `spec_digest`, and `binding_digest`, rejecting unbound or unpinned targets. At completion, a double applicability check emits `evaluation.superseded` if revisions, criteria, profile, or phase changed in flight, or `evaluation.failed` on worker errors/timeouts/unpinned provenance (releasing policy wait flags like `StaticPhaseScriptPolicy.eval_requested_for_step`).
- `core/domain/decision.py:find_verified_independent_evaluation` (shared by `DecisionEngine`, `LifecycleManager`, `TruthWinsDecisionPlugin`, and `SatisficingDecisionPlugin`) selects the **newest** applicable decision record across `evaluation_requests` and `evaluation_results` before checking pass status, rejecting checkpoints and ensuring newer failures or pending/failed/superseded retries cannot expose older passes. Legacy `ShellEvaluatorAdapter` overlay behavior remains unchanged.

### 6. Opt-in automation, static web cockpit UX, and zero-worker replay

- `RuleTableControlPolicy` supports opt-in `checkpoint_triggers` on `candidate.published`, `tree.merged`, and `deadline.reached`, with configurable debounce (`debounce_seconds` / `debounce_seqs`), unchanged-state skipping, pending-checkpoint avoidance, and a hard rule that `evaluation.checkpoint.*` events never trigger another checkpoint. Default `DEFAULT_ADAPTIVE_RULES` are unchanged.
- The static web cockpit adds a CSP-clean **Run Check** button (`evaluation.checkpoint`, shared as a `checkpoint` shortcut in `clients/command_line.py`) and a live **Checkpoint Scoreboard** rendered from `EvaluationProjection.checkpoints` / `pending_checkpoints` with live freshness annotations and metric display.
- Event log replay (`core/kernel/replay.py`) folds both legacy pre-verifier snapshots/logs and new verifier events purely from stored events with zero worker/adapter/subprocess invocations.

## Consequences

- Operators and agents gain deterministic, non-blocking mid-run visibility (including generic script-based leaderboard metrics) without weakening `truth_wins` guarantees or altering existing default run flows.
- Legacy runs, snapshots, and existing `fake`/`shell`/`document` evaluators remain backward-compatible.
- All hexagonal boundaries, purity guards, CSP rules, and registry parity checks remain enforced by automated tests.
