# ADR 0026 — 6-Layer `SwarmGenome`, Option-B Sandboxed Pure Code Overlays, Meta-Verifier & Drift Expiration

- **Status:** Draft (M14 genome & sandbox implemented; M15–M16 meta-verifier, 5D Pareto promotion, and drift expiration pending)
- **Date:** 2026-12-23
- **Scope:** Milestones M14–M16 (`core/domain/{genome,genome_ast}`, `core/learning/{genome_ast,taxonomy}`, `plugins/policy/{rule_table,pruning}`, `core/planes/{control/objective_manager,evaluation/diagnostics,execution/interaction_engine}`, `core/api/mcp`, `adapters/genome_store`, `core/daemon/{runtime,serve}`)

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

## Decision (Part 2 — Planned for M15–M16)

- **M15:** Automatic landmark `workspace.bundle` snapshots cached to XDG and 3-tier frozen Meta-Verifier (`forks`, `anchors_core_v1`, quarantined `holdouts`).
- **M16:** 5D Pareto dominance + hard safety/tail-stability/category floors + paired bootstrap CI, 4-stage promotion (`hypothesis` → `fork_anchor_verified` → `canary` → `promoted_default`), negative memory, and harness/metric drift expiration.

## Consequences

- Every RSI-evolvable knob—and certified pure Python policy/interaction/topology/decision/diagnostic plugins—travels as one immutable, hash-addressed `SwarmGenome` bundle.
- Evaluators, the `CommandBus`, and `AuthorityGuard` remain strictly frozen outside RSI; subtractive `tool_denylist` can never elevate permissions.
- Multiple concurrent runs inside one `LocalSwarmd` execute independent genomes and Option-B plugins with zero cross-run state leakage and exact `ReplayScrubber` reproducibility.
