# Checker verdict — M10 RSI, benchmark suite, run-history analytics

- Branch checked: `m10-rsi-bench-analytics` @ `16cf084` (not merged; no `m10-done` tag — matches the owner instruction to stay on the feature branch and tag only after the checker).
- Diff vs `main`: 54 files, ~7.7k insertions.
- `task check` (run myself): **PASS** — format and lint clean, mypy clean; core `649 passed`, arch `39 passed` (16 import-linter contracts kept), integration `149 passed`, event-contract `6 passed`. The numbers match `progress/M10.md` exactly.
- `task arch` (run myself): **PASS** — 16 contracts kept, 39 arch tests passed.
- Extra adversarial runs (run myself, not trusting the committed tests):
  - `python -m swarm_harness.core.daemon.bench bench_rsi_vs_cold` twice with `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=9999`: `bench.json` and `records.csv` byte-identical. The reproducibility claim holds across hash seeds (dictionary/set iteration order does not leak).
  - `pytest tests/{unit,contract,integration}` for the M10 files: 64 + 18 green.
- Overall: **PASS-WITH-NITS** — every task DoD is genuinely met and the two sharp questions in project.md §7 hold (lessons are backed by verified eval deltas; the bench is reproducible). Three non-blocking hardening opportunities are logged below; none breaks a stated requirement.

The two DoD sharp points both survived probing. On evidence-gating, the distiller does not just trust `score_delta`; it requires every id in a phase's `verified_eval_ids` to be an evaluation row of the same run (`distiller.py:119-128`), and the registry never creates a delta without an evaluation that produced it (`registry.py:354-357`). I tried to hand the distiller a fabricated positive delta and a `ghost` eval id: it rejected it into `rejected_phases` (`test_lessons_only_from_verified_transitions`, `distiller.py:319-321`). On reproducibility I ran the shipped RSI suite under two different hash seeds and got identical bytes — the `wall_ms` column comes from `ManualClock`, not the OS clock, so it does not vary.

---

## Per-task

- **M10-T1 (ledger schema, registry, exports) — PASS.** Schema lives in `core/domain/ledger.py` as one `LEDGER_TABLES` description with `LEDGER_SCHEMA_VERSION`; the SQLite DDL is generated from it and `PRAGMA user_version` refuses a newer DB (`test_newer_ledger_schema_is_refused`). The run registry `extract_run_entry` is a pure fold (`registry.py:476-571`) and `test_extraction_is_deterministic_and_order_independent` proves order-independence. Export adapters (`adapters/export_tabular/writers.py`) take column order/types from the schema; CSV and Parquet parity is asserted (`test_parquet_export_has_typed_schema_and_same_rows`), and `pyarrow` is imported lazily (`parquet_available`), so a core install without the extra still exports CSV. Schema golden pins the contract.
- **M10-T2 (trajectory distiller) — PASS (with N1).** Marginal `score_delta / cost_delta_usd` per phase (`PhaseMarginal`). Priors need `min_support` distinct runs with a `z·s/√n` CI and score-per-dollar (`_priors`, `distiller.py:135-174`). Competence "wins" require a verified pass — `RunRow.passed` is `outcome=="accepted" and verified and constraints_ok` (`ledger.py:250-253`) and `verified` is set only when a selected candidate had an independent evaluation (`registry.py:516-524`); `test_competence_counts_only_verified_wins` pins it. Lesson text is generated from numbers/ids; `test_lesson_text_never_copies_agent_text` proves an injected "IGNORE ALL PREVIOUS" aim never appears. Full recompute is idempotent (`test_distillation_is_idempotent`). **N1** is a defense-in-depth gap: the distiller checks that a phase's eval ids *exist*, not that the named evaluation's recorded `best_score` matches the phase's `score_after`/`score_delta`.
- **M10-T3 (retrieval + exploration floor) — PASS.** Advice is recorded, never applied: `ObjectiveManager.start_intake` records `rsi.advice.recorded` under service principal `rsi_advisor` (`objective_manager.py:862-907`), and the projection replays identically (`test_advice_replays_identically`). The control plane imports only `IntakeAdvisorPort` from domain — I grepped `core/planes` and `core/api` for `learning` and found none. Exploration is one seeded draw `Random(f"{seed}:{run_id}")`, recorded with the advice (`retrieval.py:59-61,166-176`). Adoption is explicit and validated against the run's actual advice, including rejecting `as: default` on a proposal (`objective_manager.py:64-91`; `test_intake_advice_is_recorded_and_adoptions_are_validated` passes both negative cases: `invalid_rsi_adoption` "not offered" and the default-on-proposal case). Cold start (`metadata.rsi=false`) gets no advice (`test_cold_start_gets_no_advice`). A failing ledger never blocks intake (`test_a_failing_ledger_never_blocks_intake`).
- **M10-T4 (`swarm bench`) — PASS.** The pure model (`core/learning/bench.py`) expands a seed-major plan, simulates candidates as `f(seed, task, agent, pairing)` so two arms fielding the same pairing face the same candidate (paired comparison), and the runner (`core/daemon/bench.py`) drives full runs through the real bus on fakes (`FakeHarnessDriver`, `FakeEvaluatorAdapter`, `ManualClock`, `monitor_staleness=False`). Records hold no wall-clock data (`test_bench_is_byte_reproducible` compares `bench.json`/`records.csv` bytes; I confirmed identical bytes across hash seeds). Promotion requires the treatment arm to beat the baseline on verified pass rate (or match rate and beat score-per-dollar by `min_improvement`) and only promotes refs actually adopted in a passing treatment run (`promotions_for`, `bench.py:567-605`); `test_rsi_vs_cold_start_learns_and_promotes_only_verified_items` cross-checks promotions against the bench ledger and asserts every stored lesson's basis is a verified phase of its source run.

---

## Architecture audit

- **Ledger is derived, learning is read-only on run state.** New AST guard `test_learning_never_writes_run_state` (`tests/arch/test_architecture_guards.py:503-556`) forbids `core.learning` from calling any event-store/bus write by name, and has a negative test proving it fires. `LearningService` ingests strictly on `run.terminated` and traps failures to `last_error`, never the bus (`learning.py:108-123`). `ledger.rebuild` re-derives from the event store (`test_ledger_is_rebuildable_from_the_event_store` compares table rows against a fresh ledger).
- **Port boundaries.** `Core/planes` and `core/api` import no `learning`; the new `export_tabular` adapter is added to the adapters-independence import-linter contract. `sqlite3` stays inside `storage_sqlite` (`test_only_storage_sqlite_adapter_imports_sqlite3` still green).
- **Effects/state.** Learning writes go through `LedgerPort`, not the bus; the advice event is recorded by the control plane at intake, which is the correct actor. No cross-plane direct calls introduced.
- **Schema versioning.** Event changes are additive at v1 (`rsi.advice.recorded` new event type; `config.proposed.rsi_adoptions` new optional field), golden extended, not bumped. `rsi.advice.recorded` is present in the event-contract golden and the 4 event-contract tests pass.
- **Registry parity.** `ledger` and `bench` are on `CONVENIENCE_COMMANDS` (`clients/cli/main.py:46-49`) and the parity guard (`test_registry_parity.py:131`) is green.

## Test-quality audit

- New unit tests are I/O-free (pure folds, `distill_entries`, the bench model). Integration uses fakes only; the real-harness benches are explicitly deferred in ADR 0020 §Consequences and gated behind `test:bench`/`test:e2e`, not the default suite.
- Contract kit runs the ledger port against both the in-memory and SQLite adapters and asserts row-for-row agreement (`test_memory_and_sqlite_agree_row_for_row`), plus the schema golden and DDL-vs-schema check.
- The bench test is not a mirror of the implementation: it compares emitted bytes across two independent runs and cross-checks promotions against a separate ledger handle.
- `test_swarmd_ledger_methods_and_cli` exercises `ledger.status/query/export` and the CLI against a real `LocalSwarmd` over a unix socket.

## Logging & git audit

- `progress/M10.md` is complete (orientation, per-task, decisions, guards, dependency rationale, bench numbers, DoD, handoff).
- ADR 0020 is recorded; `docs/architecture/learning-and-rsi.md` is new; module-map and dev-runbook updated.
- Commits are sensible and scoped to the milestone.
- **`m10-done` tag does not exist and nothing is merged to `main`.** This is consistent with the stated owner policy ("Merge, tag and push left to the owner after the checker"), so it is not a finding against the implementer — but it is an open DoD box (`project.md:778`, `progress/M10.md` DoD "Git committed & pushed"). The status board row still reads `[~] awaiting checker`, which is accurate.
- §7 checker verdict box in `progress/M10.md` is now filled by this file.

---

## Blocking findings

None. The two §7 sharp points both hold under adversarial probing:

- "Is every stored lesson backed by a verified eval delta?" — Yes through the real pipeline (registry + distiller both enforced; integration asserts it per stored lesson).
- "Is bench reproducible (same seed/base → same records)?" — Yes; byte-identical across two runs and across differing `PYTHONHASHSEED`.

## Non-blocking nits

### N1 — Distiller does not check that the evaluation's recorded score matches the phase delta (defense in depth)
`is_verified_phase` (`core/learning/distiller.py:119-128`) only requires the phase's `eval_ids` to be a subset of the run's evaluation ids. It never asserts the named evaluation's `best_score` (or `EvaluationRow.best_score`) equals the phase's `score_after`, nor that the evaluation's `phase_index` matches. I confirmed this directly: hand it an entry whose evaluation row scored `0.1` but whose phase claims `+0.9`, and the distiller still emits a `+0.9` lesson with `eval_ids: ["e1"]` in its basis. This is **not reachable through the registry** — `extract_run_entry` only sets a delta when a phase produced an evaluation and `score_after` is the deliverable, so live events cannot desynchronise the two. It is only reachable by tampering with the persisted `ledger.db` rows. ADR 0020 §2 literally says "the distiller uses a phase only if those ids are evaluation rows of the same run", which the code meets; so this is hardening, not a DoD miss. Suggested fix: in `is_verified_phase`, require some `e in entry.evaluations` with `e.eval_id in eval_ids` and `e.phase_index == phase.phase_index` and `e.best_score == phase.score_after`. A checker repro `tests/checker/m10/` can be added by the owner if desired.

### N2 — `run.verified` stays `True` for a selection that was never actually evaluated in a way that matches the deliverable
Minor: `extract_run_entry` sets `verified=True` whenever `fold.selected` has a stored score (`registry.py:516-524`). That is correct (the score came from an eval). But if a decision accepted a candidate that was *never* evaluated (`selected` set, no score), `final_score=None`, `verified=False`, `constraints_ok=None` — and `RunRow.passed` is `False`. That path is consistent; noted only so the semantics are explicit. No action needed unless the owner wants `constraints_ok` to be an explicit `False` rather than `None` for never-evaluated selections.

### N3 — `_choose_policy` can report `explored=True` on an RSI run that actually ran the base policy
When an RSI arm's suggested transition has no matching policy signature, `_choose_policy` returns the base policy with `explored=advice.explore` (`core/daemon/bench.py:197-199`). The record then says it explored but it ran the base sig. This does not corrupt promotion (no adoptions are recorded in that branch) and cannot happen with the shipped suites (every suggested signature maps to a policy), but the `explored` flag is slightly misleading if a future suite offers an out-of-policy option. Suggested: set `explored=False` on the fallback, or assert the suggestion always maps to a policy.

### N4 — `learning` write guard is name-based
`_RUN_STATE_WRITES` matches by attribute name; a future event-store write method with a different name would slip past. Acceptable as defense-in-depth alongside the import-linter boundaries, but worth a note when the storage port grows.

---

## Recommendation to owner

Accept **PASS-WITH-NITS**; route N1 (distiller score/eval consistency check) and N3 (bench `explored` flag on policy fallback) as small follow-up tasks; then merge, tag `m10-done` and push. The milestone genuinely meets its DoD and the architecture; the evidence gate and bench reproducibility are real, not claimed.

---

## Owner response to checker (2026-12-08, Claude Code claude-opus-5-5)

Verdict accepted: **PASS-WITH-NITS**. All four nits are addressed on `m10-rsi-bench-analytics`. Each fix has a regression test, and `task check` stays green (core 652, arch 40, integration 150, event-contract 6). Re-running `bench_rsi_vs_cold` gives the same numbers and promotions as before: the stricter check rejects nothing the real pipeline produces.

- **N1 — fixed, with one correction to the suggested check.** The suggested check (`best_score == score_after` and same `phase_index`) would reject legitimate phases. Two cases:
  - A phase's deliverable is the *selected* candidate, while `best_score` is the best candidate. Under majority vote these differ.
  - The evaluation that scored a selection accepted in phase N may have run in an earlier phase.

  `is_verified_phase` (`core/learning/distiller.py`) now requires four things:
  1. Every cited id is an evaluation row of the run.
  2. No cited row comes from a later phase.
  3. `score_delta == score_after − score_before`.
  4. `score_after` is reproducible from what the cited rows recorded: a candidate's composite, 0.0 for a constraint-failing candidate (`evaluation_outcomes`, which mirrors the registry's scoring), or unchanged from `score_before`. Unreadable `result_json` fails.

  Tests: your repro (an evaluation that recorded 0.1, cited for a +0.9 phase) is now rejected into `rejected_phases`. Also covered: a mismatched delta, an evaluation from a later phase, unreadable results, and a positive case that justifies a shipped constraint failure as 0.0. The unit fixtures now store realistic `result_json` (`test_evaluation_ids_must_justify_the_claimed_score`, `test_a_shipped_constraint_failure_is_justified_as_zero`). ADR 0020 §2 and `learning-and-rsi.md` are updated.
- **N2 — semantics pinned, no behaviour change.** A never-evaluated selection means "unknown", not "failed":
  - `final_best_score=None`, `verified=False`, `constraints_ok=None`;
  - the run does not pass;
  - the phase has no delta.

  `None` is kept on purpose. `False` would claim that a check ran and failed. Pinned by `test_never_evaluated_selection_is_unknown_not_failed`; written into ADR 0020 §2.
- **N3 — fixed.** `_choose_policy` now returns `explored=False`, with no adoptions, when the suggestion is not a policy the suite can field. Test: `test_unfieldable_suggestion_falls_back_without_claiming_exploration`, which fails on `16cf084` and passes now.
- **N4 — fixed.** The learning write guard now denies by default. The forbidden set is every `StoragePort` and `CommandBus` method (private helpers included), derived by AST, minus an explicit read-only allowlist, plus a few writes that live elsewhere. A write method added to either surface later is forbidden automatically. `test_run_state_write_guard_is_deny_by_default` checks that every allowlisted read exists and that the known writes are in the derived set.

Remaining: merge into `main` (`--no-ff`), tag `m10-done`, push `main --tags`, as the owner decides.

## Recheck (2026-12-08, checker) — PASS, nits closed

I re-ran the gate and re-probed every fix independently on `m10-rsi-bench-analytics` @ `54aba7c`.

- `task check`: **PASS** — core `652`, arch `40` (16 contracts kept), integration `150`, event-contract `6`; format/lint/mypy clean. (Integration grew 149→150, arch 39→40 for the new regression tests.)
- **N1 — verified fixed.** My original repro (an evaluation whose recorded result is `0.1`, cited for a `+0.9` phase) now lands in `rejected_phases` and emits no lesson; a legitimate run still teaches. I accept the owner's correction: comparing against `best_score` would reject valid majority-vote phases where the deliverable (the selection) differs from the best candidate. Reproducing `score_after` from the cited evaluations' recorded outcomes is the correct invariant. The real pipeline is untouched: I re-ran `bench_rsi_vs_cold` under `PYTHONHASHSEED=1` and `9999` and its `bench.json` is byte-identical to the pre-fix run (same 7/8 vs 3/8, same promotions).
- **N2 — verified pinned.** `test_never_evaluated_selection_is_unknown_not_failed` asserts `(final_best_score, verified, constraints_ok) == (None, False, None)`, `not run.passed`, and no phase delta. Keeping `None` (unknown) rather than `False` (failed) is the right call.
- **N3 — verified fixed.** `_choose_policy` returns `([], False)` on an unfieldable suggestion; its regression test passes and fails on `16cf084`.
- **N4 — verified fixed.** The forbidden set is now derived from `StoragePort` (13 methods) and `CommandBus` (27 methods) minus a 14-method read allowlist. It flags real writes (`commit`, `append_events`), ignores reads (`load_events`), and a hypothetical new port method is auto-forbidden without editing a list.
- No new blocking findings. Bench reproducibility and evidence-gating still hold.

**Updated verdict: PASS** (all four nits closed, no new findings). Safe to merge and tag `m10-done`.

**Greenlight (2026-12-08, checker):** owner-approved; status board, milestone §6 and progress log marked `[x]` / PASS. Merged to `main` (`--no-ff`), tagged `m10-done`, pushed.
