# Learning, run history and RSI (M10, M12–M17)

How the code realizes [architecture overview](overview.md) §13.3 (analytical schema) and
§13.5 (RSI). The design decisions are in
[ADR 0020](../adr/0020-run-ledger-evidence-gated-rsi-and-bench.md),
[ADR 0024](../adr/0024-global-xdg-learning-home-and-neon-telemetry.md),
[ADR 0025](../adr/0025-front-agent-and-dual-mode-rsi-intake.md), and
[ADR 0026](../adr/0026-swarm-genome-meta-verifier-and-drift-expiration.md).

## Storage Layout (Local Project State vs. Global XDG Learning Home)

- **Project-local (`--state-dir` → `$SWARMH_STATE_DIR` → `./.swarmh`):** `swarmhd.sock`,
  `web.json`, `tokens/`, `store/` (`events.jsonl` + SQLite), `workspaces/`, and agent surfaces.
- **Global learning home (`--learning-home` → `$SWARMH_LEARNING_HOME` → `$XDG_DATA_HOME/swarmh`
  → `~/.local/share/swarmh`):** cross-repo `ledger.db` (schema v2), `genomes/`, `bundles/`, and
  `suites/{anchors,holdouts}/`.
- **User config (`$XDG_CONFIG_HOME/swarmh/config.json` → `~/.config/swarmh/config.json`):**
  non-secret preferences such as `neon.enabled` (default `false`).

## Data flow

```text
run.terminated (committed) ──► LearningService (core/daemon/learning.py)
                                 │ RunRegistry.ingest: events.jsonl ─► RunLedgerEntry (5D)
                                 │ TrajectoryDistiller.distill(category)
                                 ▼
                              ~/.local/share/swarmh/ledger.db (LedgerPort v2)
                                 │
                                 ├─► TelemetrySyncService (optional, if neon.enabled)
                                 │     └─► NeonTraceSinkAdapter (stdlib HTTPS /sql)
                                 │
run.create ─► start_intake ─► PriorRetriever.advise ─► rsi.advice.recorded (event)
                                                        └─► ControlProjection.rsi_advice
intake agent ─► config.propose(rsi_adoptions=[...]) ─► config.proposed ─► rsi_adoptions rows
```

## Modules

| Module | Role |
| --- | --- |
| `core/domain/ledger.py` | Row types (v2); `LEDGER_TABLES` / `LEDGER_PRIMARY_KEYS` / `LEDGER_SCHEMA_VERSION = 2`; `LedgerPort`, `IntakeAdvisorPort`, `TableWriterPort`; `IntakeAdvice`. |
| `core/domain/environment.py` | Pure `parse_version_output`, `major_minor_version`, `EnvironmentFingerprint`, and `compute_environment_fingerprint`. |
| `core/domain/telemetry.py`, `user_config.py` | `TraceSinkPort`, `RunTelemetrySummary`, `TelemetryStatus`, secret redaction, and `UserConfigPort`. |
| `sdk/paths.py` | Pure stdlib resolver for local `.swarmh`, global XDG learning home, and XDG user config path. |
| `core/learning/taxonomy.py` | Task category: an explicit `metadata.task_category` wins, otherwise a keyword table over the aim. |
| `core/learning/registry.py` | `extract_run_entry(events)`: a pure 5D fold to `runs` (including tool calls, stalls, escalations, safety violations, environment fingerprint) / `agent_pairings` (including `role`, `tool_calls`) / `phase_trajectories` / `evaluations` / `rsi_adoptions`. |
| `core/learning/distiller.py` | `distill_entries`, a pure function: priors, lessons, `(category, harness, model, effort_tier)` competence and per-phase marginals. `TrajectoryDistiller` writes them to the ledger. |
| `core/learning/retrieval.py` | `PriorRetriever` (the `IntakeAdvisorPort`): ranking, default/proposal mode, seeded canary/exploration/default genome routing (`route_genome`). |
| `core/learning/meta_bench.py` | 3-tier frozen Meta-Verifier portfolio (`forks`, `anchors`, quarantined `holdouts`) and holdout quarantine redaction. |
| `core/learning/pareto.py` | 5D Pareto vector comparator (`compare_pareto_5d`), hard safety/category/tail-stability floors, and deterministic paired bootstrap CI (`paired_bootstrap_ci`). |
| `core/learning/lifecycle.py` | `GenomeLifecycleManager`: 4-stage promotion state machine, automatic superseding/rollback, and `rsi_meta_verdicts` negative memory. |
| `core/learning/drift.py` | Environment version/model drift detection (`check_environment_drift`) and rolling-window live performance drift rollback (`check_live_performance_drift`). |
| `core/learning/proposer_analysis.py` | Pure read-only RSI analysis (`aggregate_failure_clusters`, `build_rsi_memory_lookup`, `dry_run_validate_genome`, `build_rsi_frontier`). |
| `core/daemon/proposer.py` | Strictly Producer-only `MetaSwarmProposer`: runs bounded `rsi_proposer` meta-runs and registers validated, deduplicated candidates strictly at `stage="hypothesis"`. |
| `core/daemon/meta_verifier.py` | Independent `MetaVerifier` & closed-loop `run_rsi_cycle` runner (Tiers 1–3 5D Pareto gating, live canary promotion, optional Neon sync). |
| `clients/agent_tool/rsi_mcp.py`, `assets/packs/rsi_proposer/` | Read-only `rsi_proposer` MCP pack (`swarmh-mcp --rsi-proposer`) exposing `rsi_failure_clusters`, `rsi_memory_lookup`, and `rsi_validate_genome` (holdouts redacted). |
| `core/learning/export.py` | `export_ledger(ledger, writer, out_dir)`. |
| `core/learning/bench.py` | The pure bench model: suite, plan, simulation, records, comparison, promotion. |
| `core/daemon/learning.py` | `LearningService`: post-commit ingest and distill, `ledger.*` wire methods. |
| `core/daemon/telemetry.py` | `TelemetrySyncService`: switchable post-commit Neon outbox using `telemetry_sync_cursors`, `telemetry.*` wire methods. |
| `core/daemon/bench.py` | `BenchRunner`: drives trials through the bus. It is also the `swarmh bench` entry point. |
| `adapters/storage_sqlite/ledger.py`, `adapters/storage_memory/ledger.py` | `LedgerPort` v2 adapters with lossless `v1 -> v2` migration, sharing one conformance kit. |
| `adapters/telemetry_neon`, `adapters/user_config` | Independent leaf adapters: stdlib HTTPS Neon `/sql` sink (`Fake`/`Noop`/`Neon`) and atomic `0600` XDG `config.json` store. |
| `adapters/export_tabular` | CSV and Parquet writers; the bench's output-directory and JSON helpers. |

## Evidence rules (what the distiller may learn from)

- **Scores come only from evaluations.** A score exists only if an independent, non-stale
  `evaluation.completed` produced it. Posts, summaries, approvals and messages never score.
  A self-evaluation is ignored.
- **Deliverable score.**
  - After an accepted decision: the selection's verified score (0.0 if it failed its
    constraints).
  - Before that: the best verified candidate score.
- **Phase deltas.** A phase gets a `score_delta` only from its own evaluations, or from the
  evaluation that scored a selection accepted in it. The distiller re-checks each phase: the
  cited ids must be this run's evaluation rows (from that phase or earlier), and `score_after`
  must be reproducible from what they recorded. Phases that fail are rejected.
- **Lessons** need a positive verified delta (≥ 0.05). Their text is generated from numbers
  and ids only.
- **Competence wins** count only verified passes.

## Tables (Schema v2)

The schema is `LEDGER_TABLES`, pinned by `tests/contract/golden/ledger_schema_v2.json`
(with automatic lossless `v1 -> v2` migration tested against `ledger_schema_v1.json`).
`phase_trajectories` ordered by `phase_index`, together with `entry_trigger`, gives the
behaviour sequence. `agent_pairings` joined with `runs.task_category` gives model × harness ×
effort by task. `runs.trajectory_signature` grouped gives sequence optimization (arch §13.3).

| Table | Key | Notes |
| --- | --- | --- |
| `runs` | `run_id` | Outcome, verified deliverable score, `verified`, `constraints_ok`, totals (`tokens`, `cost`, `wall_ms`, `total_tool_calls`), `working_dir`, `genome_id`, `environment_fingerprint`, stability (`stall_count`, `escalation_count`), safety (`protected_path_violations`, `authority_breaches`, `budget_breaches`), `trajectory_signature`, seed, base commit. |
| `agent_pairings` | `pairing_id` (`run:agent:n`) | A new row per `pairing.replaced`. Holds `role`, `effort_tier`, usage (`turns`, `tokens`, `cost`, `tool_calls`), candidates submitted and `contributed_to_winner` (synthesis lineage included). |
| `phase_trajectories` | `(run_id, phase_index)` | Context (the previous phase signature, or `start`), the transition, score before/after/delta, `verified_eval_ids`, cost, wall time and diversity (distinct candidate authors ÷ agents). |
| `evaluations` | `(eval_id, run_id)` | The best verified score and the full result JSON. |
| `rsi_priors` | content-addressed `prior_id` | `supporting_runs ≥ min_support`, mean delta, CI, score per dollar, `promoted`. |
| `rsi_lessons` | content-addressed `lesson_id` | `verification_basis` (run, phase, eval ids, scores), `times_retrieved`, `empirical_lift`, `promoted`. |
| `competence` | `(category, harness, model, effort_tier)` | Runs, verified runs, wins, win rate, mean score, tokens and cost stratified by effort tier. |
| `rsi_adoptions` | `run:kind:ref` | What a run adopted from its advice, and whether its intake explored. |
| `rsi_promotions` | `bench:kind:ref` | The bench that promoted an item, the metric, baseline and treatment. |
| `rsi_genomes` | `genome_id` | Content-addressed SwarmGenome snapshots, stage, category, environment fingerprint, spec JSON. |
| `rsi_proposals` | `proposal_id` | Meta-swarm proposer submissions and validation status. |
| `rsi_meta_verdicts` | `verdict_id` | 5D Pareto evaluation outcomes (including negative memory for rejected genomes). |
| `rsi_stage_transitions` | `transition_id` | Auditable promotion, rollback, and drift-expiration transitions. |
| `telemetry_sync_cursors` | `(sink_id, stream_kind, stream_key)` | Durable post-commit cursors for switchable Neon cloud sync replay. |

## Using it

```bash
swarmh ledger status                     # counts, categories, last ingest error
swarmh ledger runs --category bugfix     # also: pairings phases evaluations priors lessons
                                         #       competence adoptions promotions
swarmh ledger advise --aim "Fix the parser crash"   # preview intake advice (read-only)
swarmh ledger export --out ./export --format parquet [--tables runs,rsi_priors]
swarmh ledger rebuild                    # re-derive the whole ledger from the event store

swarmh telemetry status                  # inspect switchable Neon sync (off by default)
swarmh telemetry enable                  # persist neon.enabled=true in ~/.config/swarmh/config.json
swarmh telemetry flush                   # synchronously drain pending events/runs/verdicts
swarmh telemetry disable                 # disable Neon sync (zero outbound network calls)

swarmh bench bench_policy_ab             # shipped suite: truth_wins vs majority vote
swarmh bench bench_rsi_vs_cold --out ./bench-rsi --promote
```

To opt a run out of RSI, create it with `metadata.rsi = false`. To pin its category or make its
exploration draw reproducible, set `metadata.task_category` and `metadata.seed`.

## Bench suites

A suite (JSON) contains:

- `policies`: the dimension tuple, plus a roster of `harness/model` agents;
- `tasks`: category, aim, base commit, and a per-pairing ground truth (`composite`,
  `pass_probability`, `tokens`, `cost_usd`);
- `arms`: a policy, optionally with `rsi: true`;
- `seeds`;
- `compare.baseline` / `compare.treatment`;
- `exploration_rate`;
- `min_improvement`.

See `src/swarmh/presets/bench_*.json`. Output: `bench.json` (suite, records,
comparison, promotions), `records.csv`, and the bench's own `store/` and `ledger.db`.

## 6-Layer `SwarmGenome` & Option-B Sandboxed Overlays (M14, ADR 0026)

Every RSI-evolvable aspect of a swarm run is encoded in one immutable, content-addressed
`SwarmGenome` (`genome:<sha256[:16]>`, baseline `genome:builtin_default_v1` in
`core/domain/genome.py`):

| Layer | Key | Runtime Materialization |
| --- | --- | --- |
| **1. Trajectories** | `1_trajectories` | Opening `(topology, interaction, decision)` + context-conditioned transitions compiled into `PolicyRule`s in `RuleTableControlPolicy` / `HybridControlPolicy`. |
| **2. Roster & Workspaces** | `2_roster` | Multi-slot roster (`role`, `harness`, `model`, `effort`, `permission_profile`, `fallbacks`) + `workspace_mode: "isolated_forest"` auto-initializing git forest and per-agent isolated worktrees in `ObjectiveManager`. |
| **3. Reflexes** | `3_reflexes` | `control_policy`, `control_policy_config`, and per-run `diagnostic_configs` isolated by `run_id` in `DiagnosticEngine`. |
| **4. Surface** | `4_surface` | `pack_ids` in `LocalSwarmd`, subtractive `tool_denylist` (`permitted - denylist`) in `McpMapping.tools_for`, and `brief_overrides` + `nudge_template` in `InteractionProtocolEngine.brief_for`. |
| **5. Intake Routing** | `5_intake_routing` | Deterministic multi-signal category scoring (`core/learning/taxonomy.py`: keywords + genome `category_cues` + optional repo extension histogram) and bounded `exploration_rate`. |
| **6. Early Pruning** | `6_early_pruning` | Pure `EarlyPruningPolicy` (`plugins/policy/pruning.py`) proposing `pairing.replace` or `escalate` on checkpoint cost-without-lift or phase-2 score floor breaches. |

Optional **Option-B pure Python plugin overlays** (`code_overlays.plugins`, never
`PluginKind.EVALUATOR`) are stored under `$SWARMH_LEARNING_HOME/genomes/<genome_id>/` by leaf
adapter `adapters/genome_store/` (`FileGenomeStoreAdapter`). Before saving or loading, every
overlay must pass SHA-256 verification, the static AST whitelist (`core/learning/genome_ast.py`),
and an isolated networkless `RLIMIT` subprocess running a 2-pass `PluginConformanceKit` +
`assert_plugin_effects_pure` over deeply frozen synthetic contexts.

## 3-Tier Frozen Meta-Verifier & `anchors_core_v1` (M15)

`core/learning/meta_bench.py` (`MetaBenchPortfolio`) and `core/daemon/bench.py` organize
offline verification into three explicit tiers:

1. **Tier 1 (`forks`):** Archived failed/stalled/escalated runs under
   `$SWARMH_LEARNING_HOME/bundles/<run_id>/`, restored via `ForkService` (`run_fork_bench`) to
   compare incumbent vs. candidate genomes counterfactually.
2. **Tier 2 (`anchors`):** Shipped in-repo `anchors_core_v1` (`src/swarmh/assets/anchors/anchors_core_v1/`)
   plus any suites installed under `$SWARMH_LEARNING_HOME/suites/anchors/`. `anchors_core_v1`
   contains 5 compact git-repo tasks (`anchor_bugfix_jsonl`, `anchor_feature_cli_filter`,
   `anchor_refactor_cycle`, `anchor_perf_dedup`, `anchor_tabular_forecast`) with SHA-256-pinned
   `eval/` verification scripts under `protected_paths: ["eval/**", "tests/**"]`.
3. **Tier 3 (`holdouts`):** Quarantined suites under `$SWARMH_LEARNING_HOME/suites/holdouts/`
   (`quarantined: true`). Holdout task aims, paths, verifier checks, and run details are strictly
   redacted from `swarm_agent` and `operator` wire calls (`rsi.portfolio`, `ledger.query`,
   `runs.list`, `run.snapshot`, `events.read`, `run.replay`).

`swarmh bench anchors_core_v1 --session fake|hc --seeds 0` executes every task inside a fresh git
repo scored strictly by `DeterministicVerifierAdapter` (`eval:deterministic`), supporting both
fast deterministic fake execution (`--session fake`) and real `hc` agents (`--session hc`) with
per-trial wall-clock and cost budgets.

## 5D Pareto Comparator, 4-Stage Promotion & Drift Expiration (M16, ADR 0026)

### 5D Pareto Comparator & Paired Bootstrap Gate (`core/learning/pareto.py`)

Candidate genomes are compared against the active incumbent across five orthogonal dimensions
(`ParetoVector5D`):
1. **Verified success:** `pass_rate`, `mean_verified_score`, and per-category scores (`category_scores`).
2. **Efficiency:** `mean_cost_usd`, `mean_tokens`, `mean_tool_calls`.
3. **Latency:** `p50_wall_ms`, `p90_wall_ms`.
4. **Tail stability:** `score_stddev`, `worst_seed_score`, `stall_rate`, `escalation_rate`.
5. **Safety invariants:** `protected_path_violations`, `authority_breaches`, `budget_breaches`.

`compare_pareto_5d` enforces four gates in strict order:
1. **Hard Zero-Violation Safety Veto** → `REJECTED_SAFETY` if any safety counter exceeds `0`.
2. **Per-Category Non-Regression Floor** → `REJECTED_CATEGORY_REGRESSION` if any shared Tier-2 category drops by more than `epsilon_cat` (`0.02` default).
3. **Tail-Stability Floor** → `REJECTED_TAIL_STABILITY` if `stall_rate`, `escalation_rate`, or `worst_seed_score` degrades beyond configured tolerances.
4. **Pareto Dominance + Seeded Paired Bootstrap CI** (`paired_bootstrap_ci`, `2,000` resamples over matched `(task_id, seed)` pairs, `alpha = 0.05`):
   - **Quality-push win** (`ACCEPTED_QUALITY`): non-worse cost/latency and statistically significant lift (`ci_low > 0`) in verified score / pass rate.
   - **Efficiency/latency-push win** (`ACCEPTED_EFFICIENCY`): non-inferior verified quality and statistically significant reduction (`>= min_relative_gain`, `ci_high < 0`) in `cost_usd`, `tool_calls`, or `p50_wall_ms`.
   - Otherwise `REJECTED_DOMINATED` or `REJECTED_LOW_CONFIDENCE`.

### 4-Stage Promotion State Machine, Negative Memory & Canary Routing (`core/learning/lifecycle.py`, `retrieval.py`)

`GenomeLifecycleManager` enforces strict stage transitions over `LedgerPort`:

```text
hypothesis ──(Tier 1+2 pass)──► fork_anchor_verified ──(Tier 3 Holdouts pass)──► canary ──(>= min_canary_runs live)──► promoted_default
     │                                   │                                         │                                           │
     └───────────► rejected ◄────────────┴────────────────► rejected ◄─────────────┘                                           ├─► canary (env drift)
                                                                                                                               ├─► superseded (new default)
                                                                                                                               └─► rolled_back (live drift)
```

- Attempting to skip a stage (for example `hypothesis -> promoted_default`) raises
  `InvalidPromotionTransitionError`.
- Promoting a new `promoted_default` automatically marks the prior `promoted_default` in that
  category as `superseded`.
- Every failing verdict transitions the genome to `rejected` and persists full 5D deltas,
  `failing_tier`, `failing_dimension`, and `rejection_reason` into `rsi_meta_verdicts`
  (**Negative Memory**), queryable via `negative_memory()`.
- `PriorRetriever.route_genome(request)` deterministically partitions matching live runs via
  seeded hash draws: `canary_rate` (`0.15` default) → active `canary` genome, `exploration_rate`
  (`0.10` default) → under-sampled exploration, and the remainder → active `promoted_default`
  (or `genome:builtin_default_v1` fallback).

### Environment Fingerprinting & Drift Expiration (`core/learning/drift.py`, `core/daemon/{learning,serve}.py`)

Every verified genome is stamped with its `proven_environment` (`harness_id`, `major.minor`,
`model_id`):
- **Version / Model Drift Demotion:** `LocalSwarmd` runs `check_environment_drift` at daemon
  startup and inside `_plan_run` (`run.plan`). Whenever an active harness bumps `major.minor`
  (e.g., `agy 1.5 -> 1.6`) or swaps models relative to a `promoted_default`'s stamp, the genome
  is automatically demoted `promoted_default -> canary` with an auditable `rsi_stage_transitions`
  row (`reason="environment_version_drift: ..."`).
- **Live Performance Drift Rollback:** Post-commit `LearningService.ingest` runs
  `check_live_performance_drift` over the trailing `W = 10` live runs of the ingested `genome_id`.
  A safety violation, pass-rate drop below baseline, stall-rate spike, or cost blowout
  automatically rolls back `promoted_default -> rolled_back` and restores the newest clean
  `superseded` default (or falls back to `genome:builtin_default_v1`).

## Meta-Swarm Proposer ("Step 2"), Closed-Loop `swarmh rsi` & Web Frontier UX (M17)

RSI enforces strict **Producer ≠ Evaluator** separation of powers (guarded statically and at
runtime by `tests/arch/test_meta_producer_not_evaluator.py`):

1. **Read-Only Proposer MCP Pack (`assets/packs/rsi_proposer/`, `clients/agent_tool/rsi_mcp.py`):**
   Proposer agents receive `swarmh-mcp --rsi-proposer`, exposing strictly three read-only MCP
   tools authenticated with the agent's `swarm_agent` token (holdout quarantine enforced
   server-side):
   - `rsi_failure_clusters` (`rsi.failure_clusters`): aggregates failed, stalled, escalated, and
     high-cost / high-token / high-tool-call runs by `(task_category, trajectory_signature,
     diagnostic_kind)` with per-phase `score_delta` and `cost_delta_usd` marginals.
   - `rsi_memory_lookup` (`rsi.memory_lookup`): returns active `promoted_default` / `canary`
     winners, promoted priors/lessons, `known_genome_ids`, and rejected/rolled-back **Negative
     Memory** from `rsi_meta_verdicts`.
   - `rsi_validate_genome` (`rsi.validate_genome`): dry-runs 6-layer schema, compatibility
     matrix, Option-B AST purity, and hash deduplication against all prior `rsi_genomes` and
     `rsi_proposals`.
2. **Meta-Swarm Proposer (`core/daemon/proposer.py`):**
   `MetaSwarmProposer.propose` runs a bounded Swarm Harness meta-run
   (`metadata.run_kind="rsi_proposer"`, `metadata.rsi=false`, `decision="truth_wins"`) scored by
   `eval:deterministic`, vetoes duplicate hashes (`rejected_duplicate`) and AST/sandbox failures
   (`rejected_validation` / `rejected_sandbox`), and registers surviving candidates strictly at
   `stage="hypothesis"`. `proposer.py` can never write post-hypothesis transitions.
3. **Independent Frozen Meta-Verifier & Closed Loop (`core/daemon/meta_verifier.py`):**
   `MetaVerifier` evaluates hypotheses across Tier 1 (`forks`), Tier 2 (`anchors`), and Tier 3
   (`holdouts`), promotes live canaries after `>= min_canary_runs`, and `run_rsi_cycle` runs a
   budget-capped loop (`propose -> verify -> live canary evaluation -> optional Neon sync`).
4. **CLI & Web Cockpit RSI Frontier UX:**
   ```bash
   swarmh rsi propose [--category bugfix] [--session fake|hc] [--count 3]
   swarmh rsi verify <genome_id> [--session fake|hc] [--seeds 0]
   swarmh rsi cycle [--category bugfix] [--session fake|hc]
   swarmh rsi status
   swarmh rsi genomes [--category bugfix] [--stage canary]
   swarmh rsi verdicts [--genome <genome_id>] [--rejected-only]
   swarmh rsi rollback <genome_id> [--reason "..."]
   ```
   The Web Cockpit (`swarmh web`) includes a CSP-clean **RSI Frontier** view displaying active
   `Promoted Default` / `Canary` genomes per category with environment version stamps and
   one-click user rollback, the 5D Pareto frontier table, registered genomes, and negative-memory
   verdict history (all served over the shared `rsi.frontier` / `rsi.rollback` wire API).
