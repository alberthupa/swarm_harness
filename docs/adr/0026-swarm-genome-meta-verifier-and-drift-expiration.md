# ADR 0026 — 6-Layer `SwarmGenome`, Option-B Sandboxed Pure Code Overlays, Meta-Verifier & Drift Expiration

- **Status:** Accepted
- **Date:** 2026-12-23
- **Scope:** Milestones M14–M16 (`core/domain/{genome,genome_ast,ledger,environment}`, `core/learning/{genome_ast,taxonomy,meta_bench,pareto,lifecycle,drift,retrieval}`, `plugins/policy/{rule_table,pruning}`, `core/planes/{control/objective_manager,evaluation/diagnostics,execution/{interaction_engine,workspace_manager}}`, `core/api/mcp`, `adapters/{genome_store,workspace_git/archive,storage_sqlite/adapter}`, `core/daemon/{runtime,serve,bench,learning}`, `assets/anchors/anchors_core_v1`)

## Context

In M10–M13, RSI could distill isolated phase priors and lessons and apply promoted defaults to un-overridden fields at intake. However, real multi-agent swarm optimization spans **six coupled design layers**—not just a single topology or interaction name—and some structural improvements require pure declarative or algorithmic plugins (e.g., custom adaptive relay policies or custom paired-critique interaction protocols) rather than static JSON knobs alone.

Executing generated or evolved swarm configurations across concurrent runs demands:

1. **One canonical, content-addressed `SwarmGenome` contract** covering all 6 RSI-evolvable layers so every run's complete blueprint hashes to a stable `genome:<sha256[:16]>`.
2. **Strict per-run runtime isolation** so two concurrent runs inside a single `LocalSwarmd` can execute different genomes, different diagnostic thresholds, different surfaces/denylists, and different Option-B custom plugins with zero cross-run interference and 100% `ReplayScrubber` determinism.
3. **Defense-in-depth sandboxing for Option-B pure Python overlays** that statically blocks imports, dunder escapes, forbidden builtins, AST bombs, and `PluginKind.EVALUATOR` overrides, and then dynamically certifies every overlay inside an isolated networkless `RLIMIT` subprocess before it can ever be registered in `PluginRegistry`.

## Decision (Part 1 — M14: 6-Layer Genome & Sandboxed Code Overlays)

### 1. Canonical 6-Layer `SwarmGenome` (`core/domain/genome.py`)

`SwarmGenome` (`schema_version = 1`, content-addressed ID `genome:<sha256[:16]>`, baseline `genome:builtin_default_v1`) captures six immutable layers plus optional `code_overlays`:

1. **Layer 1 (`1_trajectories`):** Opening `(topology, interaction, decision)` and context-conditioned multi-phase transitions (`on_phase_exit`, `on_stagnation`, `on_premature_convergence`, `on_minority_neglect`, `on_excessive_communication`), compiled into deterministic `PolicyRule`s inside `RuleTableControlPolicy` / `HybridControlPolicy`.
2. **Layer 2 (`2_roster`):** `workspace_mode` (`shared` | `isolated_forest`) and multi-slot roster (`slot_id`, `role`, `harness`, `model`, `effort`, `permission_profile`, `fallbacks`). When `workspace_mode == "isolated_forest"`, `ObjectiveManager` automatically initializes the git forest (`workspace.init`) and isolates per-agent worktrees (`workspace.isolate`) on `workspace.initialized`.
3. **Layer 3 (`3_reflexes`):** `control_policy`, `control_policy_config`, and per-run `diagnostic_configs`. `DiagnosticEngine` resolves per-run configs from `control_policy_config["diagnostic_configs"]` (plus `set_run_configs`) strictly keyed by `run_id`, supporting per-run numeric threshold tuning and `enabled: false`.
4. **Layer 4 (`4_surface`):** `pack_ids`, subtractive `tool_denylist`, per-interaction `brief_overrides`, and `nudge_template`. `InteractionProtocolEngine.brief_for` injects `brief_overrides` and `nudge_template`; `McpMapping.tools_for` applies `tool_denylist` strictly subtractively (`permitted_tools - denylist`, never elevating above `AuthorityGuard`); `LocalSwarmd._build_agent_surface` forwards `pack_ids`.
5. **Layer 5 (`5_intake_routing`):** `category_cues` and bounded `exploration_rate` (`[0.0, 1.0]`). `core/learning/taxonomy.py` adds deterministic multi-signal scoring (`score_task_categories` / `classify_task`) combining base keywords, genome `category_cues`, and optional repo file-extension histograms with zero LLM calls.
6. **Layer 6 (`6_early_pruning`):** `max_cost_without_verified_lift_usd`, `min_checkpoint_score_by_phase_2`, and `on_breach_action`. Pure component `plugins/policy/pruning.py` (`EarlyPruningPolicy`) evaluates `evaluation.checkpoint.completed` cost/score deltas and emits pure `ProposedPrimitive` effects (`pairing.replace` or `escalate`).

Cross-layer compatibility (`validate_genome_compatibility`) enforces the dimension matrix (e.g., `isolated` vs peer-dependent interactions, `blackboard_collaboration` requiring a shared board, `singleton` slot count `<= 1`, and forbidding `PluginKind.EVALUATOR` overlays). `SwarmGenome.to_config_propose_params()` compiles all 6 layers into schema-valid `config.propose` parameters with zero breaking changes to `primitives.yaml`.

### 2. Option-B Pure Python Overlay AST Whitelist (`core/domain/genome_ast.py`, `core/learning/genome_ast.py`)

Before any generated plugin overlay is ever executed, `validate_plugin_source` statically enforces:
- Imports strictly limited to `swarmh.core.domain` (and submodules), `from __future__ import annotations`, and pure stdlib `{collections, dataclasses, enum, functools, itertools, math, operator, re, statistics, typing, types}` (no relative or wildcard imports).
- `PluginKind.EVALUATOR` and `"evaluator"` kind declarations are unconditionally forbidden (evaluators remain frozen outside RSI).
- Forbidden builtins (`open`, `eval`, `exec`, `compile`, `__import__`, `getattr`, `setattr`, `delattr`, `globals`, `locals`, `vars`, `dir`, `type`, `breakpoint`, `input`, `memoryview`) and `global` statements are rejected.
- Any attribute access whose name starts or ends with `__` is rejected (blocking `__class__`, `__mro__`, `__subclasses__`, `__globals__`, `__dict__`, `__code__` escapes).
- Total AST node count is bounded (`<= 2500`).

### 3. Isolated `RLIMIT` Subprocess Conformance Certification (`adapters/genome_store/`)

`FileGenomeStoreAdapter` (independent leaf adapter under `.importlinter`, storing bundles at `$SWARMH_LEARNING_HOME/genomes/<genome_id>/`) implements `GenomeStorePort`:
- Verifies SHA-256 of every overlay file before certification, before saving, and again on `load_certified_plugins` (tamper-evident on disk).
- Runs `sandbox_runner.py` in an isolated child process (`python -s`, scrubbed `env`, disabled `socket.socket`/`create_connection`, `RLIMIT_CPU`, `RLIMIT_AS` 256 MB, hard 5s wall timeout, restricted `__builtins__` and `__import__`).
- Executes a 2-pass `PluginConformanceKit` + `assert_plugin_effects_pure` over a synthetic event stream with a deeply frozen `MappingProxyType` `PluginContext`—rejecting infinite loops, memory bombs, read-only state mutations (`ctx.state["x"] = 1`), non-`Effect` returns, illegal effect types per plugin kind, and non-deterministic replays.
- `SwarmDaemon.load_genome_plugins(genome_id)` loads certified plugins into `PluginRegistry` idempotently.

## Decision (Part 2 — M15: Auto-Snapshotting & 3-Tier Frozen Meta-Verifier)

### 4. Landmark Deduplicated Auto-Snapshots & XDG Bundle Archiving (`workspace_manager.py`, `adapters/workspace_git/archive.py`)

- `WorkspaceManager` automatically triggers `workspace.bundle` whenever a git-forest run reaches a landmark event (`phase.ended`, `diagnostic.raised`, `decision.completed(accepted=false)`, `escalation.raised`, `run.terminated`).
- Before writing a bundle, `WorkspaceManager` computes a deterministic sorted `(tree_id, head_sha)` digest; if unchanged since the previous covering bundle, snapshotting short-circuits in 0 ms with zero duplicate files.
- When a run terminates unaccepted, stalled, or escalated, `adapters/workspace_git/archive.py` archives its covering `repo.bundle` and `events.jsonl` into `$SWARMH_LEARNING_HOME/bundles/<run_id>/`. `ForkService` transparently falls back to this XDG bundle archive whenever the project-local `.swarmh/workspaces/` directory has been cleaned up.

### 5. 3-Tier Frozen Meta-Verifier & Holdout Quarantine (`core/learning/meta_bench.py`, `core/daemon/bench.py`, `assets/anchors/anchors_core_v1/`)

Offline verification is separated into three explicit tiers scored exclusively by `eval:deterministic` (`DeterministicVerifierAdapter`):
1. **Tier 1 (`forks`):** Historical failed/stalled runs replayed counterfactually via `ForkService` (`run_fork_bench`).
2. **Tier 2 (`anchors`):** Shipped in-repo `anchors_core_v1` (5 compact git-repo tasks with SHA-256-pinned `eval/` verification scripts under `protected_paths: ["eval/**", "tests/**"]`) plus optional installed suites under `$SWARMH_LEARNING_HOME/suites/anchors/`.
3. **Tier 3 (`holdouts`):** Quarantined suites under `$SWARMH_LEARNING_HOME/suites/holdouts/` (`quarantined: true`). All holdout aims, repo paths, check definitions, and run payloads are redacted at the wire boundary for `swarm_agent` and `operator` actors (`rsi.portfolio`, `ledger.query`, `runs.*`, `events.*`).

`swarmh bench` supports both `--session fake` (fast deterministic CI execution) and `--session hc` (real agent sessions in isolated git worktrees with per-trial time and cost budgets).

## Decision (Part 3 — M16: 5D Pareto Comparator, 4-Stage Promotion & Drift Expiration)

### 6. 5D Pareto Comparator & Paired Bootstrap Confidence Gate (`core/learning/pareto.py`)

`compare_pareto_5d` evaluates candidate vs. incumbent `ParetoVector5D` summaries across verified success, efficiency (`cost_usd`, `tokens`, `tool_calls`), latency (`p50_wall_ms`, `p90_wall_ms`), tail stability (`score_stddev`, `worst_seed_score`, `stall_rate`, `escalation_rate`), and safety invariants (`protected_path_violations`, `authority_breaches`, `budget_breaches`) in strict order:
1. Hard zero-violation safety veto (`REJECTED_SAFETY`).
2. Per-category non-regression floor `epsilon_cat` (`REJECTED_CATEGORY_REGRESSION`).
3. Tail-stability floor (`REJECTED_TAIL_STABILITY`).
4. Pareto dominance + deterministic seeded paired bootstrap CI (`2,000` resamples over matched `(task_id, seed)` pairs, `alpha = 0.05`) admitting either a statistically significant quality-push win (`ACCEPTED_QUALITY`) or a statistically significant cost/tool-call/latency-push win at non-inferior quality (`ACCEPTED_EFFICIENCY`), otherwise rejecting as `REJECTED_DOMINATED` or `REJECTED_LOW_CONFIDENCE`.

### 7. 4-Stage Promotion State Machine, Negative Memory & Canary Routing (`core/learning/lifecycle.py`, `retrieval.py`)

- `GenomeLifecycleManager` enforces `hypothesis` → `fork_anchor_verified` → `canary` → `promoted_default` (plus `superseded`, `rejected`, and `rolled_back`) with `InvalidPromotionTransitionError` on any skipped or illegal transition.
- Promoting a new `promoted_default` atomically transitions the previous default in that category to `superseded`.
- Failed verifications transition the genome to `rejected` and persist full 5D deltas, `failing_tier`, `failing_dimension`, and `rejection_reason` into `rsi_meta_verdicts` (**Negative Memory**) so future proposers avoid repeating dead ends.
- `PriorRetriever.route_genome` deterministically routes `canary_rate` (`0.15`) of matching runs to `canary`, `exploration_rate` (`0.10`) to under-sampled exploration, and the remainder to `promoted_default`.

### 8. Environment Version & Live Performance Drift Expiration (`core/learning/drift.py`, `core/daemon/{learning,serve}.py`)

- Every verified genome records its `proven_environment` (`(harness_id, major.minor, model_id)`).
- **Version / Model Drift:** `LocalSwarmd` runs `check_environment_drift` on daemon boot and `run.plan`; a harness `major.minor` bump or model swap automatically demotes `promoted_default` → `canary` with an auditable `rsi_stage_transitions` row (`environment_version_drift`).
- **Live Performance Drift:** `LearningService.ingest` runs `check_live_performance_drift` over a rolling window (`W = 10` live runs) for the ingested `genome_id`; any live safety violation, pass-rate collapse, stall spike, or cost blowout rolls back `promoted_default` → `rolled_back` and restores the latest clean `superseded` default (or `genome:builtin_default_v1`).

## Consequences

- Every RSI-evolvable knob—and certified pure Python policy/interaction/topology/decision/diagnostic plugins—travels as one immutable, hash-addressed `SwarmGenome` bundle.
- Evaluators, the `CommandBus`, and `AuthorityGuard` remain strictly frozen outside RSI; subtractive `tool_denylist` can never elevate permissions; quarantined holdouts cannot leak to agents or operators.
- Promotions require multi-dimensional, statistically significant improvements over matched trials without regressing safety, per-category baselines, or tail stability, and stale or regressing defaults expire automatically without manual intervention.
- Multiple concurrent runs inside one `LocalSwarmd` execute independent genomes and Option-B plugins with zero cross-run state leakage and exact `ReplayScrubber` reproducibility.
