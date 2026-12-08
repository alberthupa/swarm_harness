# ADR 0020 — Run ledger, evidence-gated RSI, and `swarm bench`

- **Status:** Accepted
- **Date:** 2026-12-08
- **Milestone:** M10-T1..T4 (arch_summary.md §13.1, §13.3, §13.5)

## Context

M10 adds cross-run learning. The architecture asks for:

- a ledger schema with a run registry and exports;
- a distiller that learns priors, competence tables and lessons, but only from verified
  evaluation transitions;
- retrieval of priors and lessons at intake, with an exploration floor;
- a bench that compares policy A vs B, or RSI vs cold start, reproducibly, and promotes what
  measurably helps.

Some choices were open:

- where the ledger lives;
- what counts as a "verified transition";
- how advice reaches a run without becoming a silent mutation;
- how a bench can run on fakes when fake agents do not act on their own.

## Decision

### 1. The ledger is derived data, behind a domain port

- `core/domain/ledger.py` holds three things:
  - the row types;
  - `LEDGER_TABLES`, the single schema description;
  - three ports: `LedgerPort`, `IntakeAdvisorPort` and `TableWriterPort`.
- There are two adapters:
  - `SqliteLedgerAdapter` (`adapters/storage_sqlite/ledger.py`, the file `ledger.db`);
  - `InMemoryLedgerAdapter`.
  - The SQLite DDL is generated from `LEDGER_TABLES`.
  - `PRAGMA user_version` holds `LEDGER_SCHEMA_VERSION`, and a newer database is refused.
  - `sqlite3` stays inside `adapters/storage_sqlite`, so the existing port-completeness guard
    is unchanged.
- One conformance kit runs against both adapters. A golden file
  (`tests/contract/golden/ledger_schema_v1.json`) pins the schema.
- The tables follow arch §13.3:
  - `runs`, `agent_pairings`, `phase_trajectories`, `evaluations`, `rsi_priors`, `rsi_lessons`;
  - plus `competence`, `rsi_adoptions` and `rsi_promotions`;
  - plus a few columns the illustrative schema lacked: `selected_candidate_id`, `verified`,
    `seed`, `base_commit`, `context_condition` and `verified_eval_ids`.
- The ledger is never run state:
  - Every row is a pure function of a run's `events.jsonl` (the run registry), or of other rows
    (the distiller).
  - `ledger.rebuild` re-derives everything from the event store.
  - `swarmd` ingests a run strictly after `run.terminated` is committed. A ledger error is
    recorded in `LearningService.last_error` and never reaches the bus.
  - A new architecture guard (`test_learning_never_writes_run_state`) forbids `core.learning`
    from calling any event-store or bus write. It denies by default: every `StoragePort` and
    `CommandBus` method is forbidden unless it is listed as read-only (M10-check N4).
- Exports go through `TableWriterPort` adapters (`adapters/export_tabular`):
  - CSV uses the standard library.
  - Parquet uses `pyarrow==22.0.0`. It is an optional runtime extra (`swarm-harness[analytics]`)
    and is pinned in the dev group, so `task check` always tests it.
  - Both writers take column order and types from `LEDGER_TABLES`.

### 2. What counts as evidence (the RSI firewall)

- **Scores.** Only a non-stale `evaluation.completed` creates a score. The registry also ignores
  an evaluation for a candidate written by the evaluator itself (the evaluation gateway
  already refuses this, arch §1.2 #4; this is a second check).
- **Verified candidate score.** A candidate's latest composite, counted only when its
  constraints were met and no protected path was violated.
- **Deliverable score.** This is the run's quality at a point in time:
  - After a decision accepted a candidate: the selection's verified score. It is 0.0 if the
    selection failed its constraints, and `None` if the selection was never evaluated. A
    never-evaluated selection is "unknown", not "failed": `verified=False`,
    `constraints_ok=None`, the run does not pass, and its phase has no delta (M10-check N2).
  - Before that: the best verified candidate score.
  - Why the selection: scoring only the best candidate would make a fooled majority vote look
    as good as `truth_wins`. RSI could then never learn that decision protocols differ.
- **Phase evidence.**
  - A phase has a `score_delta` only if it has its own evidence (`verified_eval_ids`): the
    evaluations completed in it, plus the evaluation that scored a selection accepted in it.
  - The delta is measured against the deliverable score at phase start (0.0 if none).
  - The distiller re-checks every phase before using it (defense in depth against a tampered or
    desynchronised `ledger.db`, M10-check N1). The cited ids must be evaluation rows of the same
    run, from that phase or an earlier one. `score_delta` must equal `score_after −
    score_before`. `score_after` must be reproducible from what those rows recorded: one
    candidate's composite, 0.0 for a constraint-failing one, or unchanged from
    `score_before`. Rows that fail are counted in `rejected_phases` and never used.
  - Negative deltas are evidence too: they feed priors, never lessons.
- **Lesson text.** Lessons are built from numbers and ids only. No agent-written text
  (summaries, posts, rationales, aims) is ever copied into a lesson.
- **Competence wins.** A pairing scores a win only for a verified pass: it contributed to the
  selection (including through synthesis lineage), and the selected artifact was independently
  verified to meet its constraints.

### 3. Priors, lessons and competence are a full recompute per category

- `TrajectoryDistiller.distill(category)` recomputes all derived rows from that category's
  finished runs and replaces them in one transaction. The result is idempotent and does not
  depend on input order.
- **Priors**, keyed by `(category, context_condition, transition)`:
  - The prior id is a hash of that key, so the same evidence has the same id in every ledger.
  - A prior needs `min_support` distinct runs (default 2). Each run counts once; a run that
    repeated a transition is averaged first.
  - Each prior stores the mean delta, the mean cost, a 95% half-width (`z·s/√n`) and the score
    per dollar.
- **Lessons**: phases with a verified delta ≥ 0.05, capped at 20 per category.
  `empirical_lift` is the mean verified score of runs that adopted the lesson, minus that of
  runs that adopted nothing.
- `times_retrieved` survives a recompute, and `promoted` is always derived from
  `rsi_promotions`.

### 4. Intake advice is recorded, never applied

- `ObjectiveManager` takes an optional `IntakeAdvisorPort` (the daemon passes the learning
  layer's `PriorRetriever`). The control plane still imports only kernel and domain.
- `start_intake` records `rsi.advice.recorded`, a new allowed plugin event, issued by the
  service principal `rsi_advisor`. The advice is folded into `ControlProjection.rsi_advice`
  and replays identically.
- A run created with `metadata.rsi = false` is a cold start and gets no advice. If the advisor
  fails, an `error` field is recorded instead, and intake continues.
- Ranking:
  - Priors offered at intake are the category's `start`-context priors, ranked by lower
    confidence bound, then score per dollar.
  - Lessons are ranked promoted first, then by lift, then by delta.
- Modes: promoted items are offered as `default`; everything else is a `proposal`.
- Exploration floor:
  - Each run gets one seeded draw, `Random(f"{seed}:{run_id}")`.
  - If the draw is below `exploration_rate` (default 0.1), the suggestion is the least-sampled
    candidate transition instead of the top prior. Candidates are the `metadata.rsi_options`
    plus any known transition below `min_support`.
  - The draw is recorded, so the choice is reproducible and auditable.
- Adoption is explicit: `config.propose(rsi_adoptions=[{kind, ref_id, as}])`, a new optional
  param and event field.
  - The handler rejects (`invalid_rsi_adoption`) an item the advisor did not offer to this run,
    and `as: default` on an item that was only a proposal.
  - Adoptions become `rsi_adoptions` rows, so runs with and without reuse can be compared.

### 5. `swarm bench` drives full runs through the bus on fakes

- **The pure model** (`core/learning/bench.py`): suite, trial plan, deterministic task
  simulation, comparable `BenchRecord`s, comparison, and the promotion rule.
- **The runner** (`core/daemon/bench.py`, composition root):
  - It builds one `SwarmDaemon` over fakes and drives every trial primitive by primitive:
    intake (+ advice), `config.propose` (the arm's policy, or the advice it adopted), usage,
    candidates, peer approvals, `evaluation.request`, `decision.request`, `run.terminate`.
  - Candidate quality is the suite's ground truth: `f(seed, task, agent, pairing)`. Arms that
    field the same pairing on the same seed get the same candidates, so the comparison is
    paired.
  - What changes between arms is what a policy controls: the roster, and how the decision
    protocol turns candidates, approvals and independent evaluations into a selection.
  - Peers vote for the candidate that looks best, without knowing its constraints. That is
    exactly the failure truth-gating exists to prevent.
- **Order and reproducibility:**
  - Trials run seed-major, so RSI arms learn only from earlier seeds.
  - The bench uses its own fresh ledger. A non-empty output directory is refused.
  - `bench_id` is a hash of the suite content. Records contain no wall-clock data.
  - The same suite and seeds produce byte-identical `bench.json` and `records.csv`.
- **Promotion** (arch §13.5, "only when verified pass-rate or score-per-dollar improves"):
  - The treatment arm must beat the baseline on verified pass rate, or match the pass rate and
    beat score per dollar by more than `min_improvement`.
  - Only priors and lessons adopted in treatment runs that passed are promoted.
  - Promotions go to the bench ledger and, with `--promote` / `--promote-into`, to swarmd's
    `ledger.db`. There, promoted items are offered in `default` mode.
- `swarm bench` runs as its own process through `clients/launcher.py` and needs no swarmd.
  `swarm ledger …` uses new wire methods on swarmd:
  - `ledger.status`, `ledger.query`, `ledger.advise` are open to user and operator;
  - `ledger.export`, `ledger.rebuild`, `ledger.distill` are user-only.
  - They are added through `ControlGateway(extensions=…)`, so the API package still imports
    only kernel and domain.

## Consequences

- **What RSI can learn.** It learns `(topology, interaction, decision)` transitions per task
  category, and pairing competence. It cannot learn things that are not in events. Agent
  reasoning, for example, lives only in transcripts.
- **Category inference.** It is a keyword table (`core/learning/taxonomy.py`). An explicit
  `metadata.task_category` always wins. A learned classifier would be a later, compatible
  change.
- **Bench realism.** On fakes, the bench tests orchestration, decision quality and accounting.
  It does not test agent skill: candidate quality is scripted. The same runner works for real
  harnesses once agents act on their own (e2e/nightly). Only the scripted actions would be
  replaced.
- **Schema changes.** Adding a nullable ledger column is compatible. Anything else bumps
  `LEDGER_SCHEMA_VERSION` and the golden file. The event changes (`rsi.advice.recorded`, and
  `config.proposed.rsi_adoptions`) are additive, so the v1 event golden was extended, not
  bumped.
- **Deferred:** sub-swarm as an `EvaluatorPort`, which ADR 0019 §5 earmarked for M10. It is not
  needed by RSI or the bench, and it stays deferred. Promotion across ledgers (from a bench to
  another swarmd) is a manual `--promote-into` for now.
