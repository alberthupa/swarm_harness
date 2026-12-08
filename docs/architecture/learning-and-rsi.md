# Learning, run history and RSI (M10)

How the code realizes [arch_summary.md](../../arch_summary.md) §13.3 (analytical schema) and
§13.5 (RSI). The design decisions are in [ADR 0020](../adr/0020-run-ledger-evidence-gated-rsi-and-bench.md).

## Data flow

```text
run.terminated (committed) ──► LearningService (core/daemon/learning.py)
                                 │ RunRegistry.ingest: events.jsonl ─► RunLedgerEntry
                                 │ TrajectoryDistiller.distill(category)
                                 ▼
                              ledger.db  (LedgerPort: SqliteLedgerAdapter)
                                 │
run.create ─► start_intake ─► PriorRetriever.advise ─► rsi.advice.recorded (event)
                                                        └─► ControlProjection.rsi_advice
intake agent ─► config.propose(rsi_adoptions=[...]) ─► config.proposed ─► rsi_adoptions rows
```

## Modules

| Module | Role |
| --- | --- |
| `core/domain/ledger.py` | Row types; `LEDGER_TABLES` / `LEDGER_PRIMARY_KEYS` / `LEDGER_SCHEMA_VERSION`; `LedgerPort`, `IntakeAdvisorPort`, `TableWriterPort`; `IntakeAdvice`. |
| `core/learning/taxonomy.py` | Task category: an explicit `metadata.task_category` wins, otherwise a keyword table over the aim. |
| `core/learning/registry.py` | `extract_run_entry(events)`: a pure fold to `runs` / `agent_pairings` / `phase_trajectories` / `evaluations` / `rsi_adoptions`. `RunRegistry` ingests from any event source. |
| `core/learning/distiller.py` | `distill_entries`, a pure function: priors, lessons, competence and per-phase marginals. `TrajectoryDistiller` writes them to the ledger. |
| `core/learning/retrieval.py` | `PriorRetriever` (the `IntakeAdvisorPort`): ranking, default/proposal mode, the seeded exploration floor. |
| `core/learning/export.py` | `export_ledger(ledger, writer, out_dir)`. |
| `core/learning/bench.py` | The pure bench model: suite, plan, simulation, records, comparison, promotion. |
| `core/daemon/learning.py` | `LearningService`: post-commit ingest and distill, `ledger.*` wire methods. |
| `core/daemon/bench.py` | `BenchRunner`: drives trials through the bus. It is also the `swarm bench` entry point. |
| `adapters/storage_sqlite/ledger.py`, `adapters/storage_memory/ledger.py` | `LedgerPort` adapters, sharing one conformance kit. |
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

## Tables

The schema is `LEDGER_TABLES`, pinned by `tests/contract/golden/ledger_schema_v1.json`.
`phase_trajectories` ordered by `phase_index`, together with `entry_trigger`, gives the
behaviour sequence. `agent_pairings` joined with `runs.task_category` gives model × harness by
task. `runs.trajectory_signature` grouped gives sequence optimization (arch §13.3).

| Table | Key | Notes |
| --- | --- | --- |
| `runs` | `run_id` | Outcome, the verified deliverable score, `verified`, `constraints_ok`, totals, `trajectory_signature` (`topo/inter/dec>…`), seed, base commit. |
| `agent_pairings` | `pairing_id` (`run:agent:n`) | A new row per `pairing.replaced`. Holds usage, candidates submitted and `contributed_to_winner` (synthesis lineage included). |
| `phase_trajectories` | `(run_id, phase_index)` | Context (the previous phase signature, or `start`), the transition, score before/after/delta, `verified_eval_ids`, cost, wall time and diversity (distinct candidate authors ÷ agents). |
| `evaluations` | `(eval_id, run_id)` | The best verified score and the full result JSON. |
| `rsi_priors` | content-addressed `prior_id` | `supporting_runs ≥ min_support`, mean delta, CI, score per dollar, `promoted`. |
| `rsi_lessons` | content-addressed `lesson_id` | `verification_basis` (run, phase, eval ids, scores), `times_retrieved`, `empirical_lift`, `promoted`. |
| `competence` | `(category, harness, model)` | Runs, verified runs, wins, win rate, mean score, tokens and cost. |
| `rsi_adoptions` | `run:kind:ref` | What a run adopted from its advice, and whether its intake explored. |
| `rsi_promotions` | `bench:kind:ref` | The bench that promoted an item, the metric, baseline and treatment. |

## Using it

```bash
swarm ledger status                     # counts, categories, last ingest error
swarm ledger runs --category bugfix     # also: pairings phases evaluations priors lessons
                                        #       competence adoptions promotions
swarm ledger advise --aim "Fix the parser crash"   # preview intake advice (read-only)
swarm ledger export --out ./export --format parquet [--tables runs,rsi_priors]
swarm ledger rebuild                    # re-derive the whole ledger from the event store

swarm bench bench_policy_ab             # shipped suite: truth_wins vs majority vote
swarm bench bench_rsi_vs_cold --out ./bench-rsi --promote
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

See `src/swarm_harness/presets/bench_*.json`. Output: `bench.json` (suite, records,
comparison, promotions), `records.csv`, and the bench's own `store/` and `ledger.db`.
