# Checker verdict — M9 Full dimension matrix, diagnostics, replay/fork

- Branch checked: `m09-dimension-matrix-diagnostics-fork` @ `2a06054` (not merged; no `m9-done` tag — matches the owner instruction to stay on the feature branch).
- Diff vs `main`: 73 files, ~6.6k insertions.
- `task check` (run myself, twice): **PASS** — core `581 passed`, arch `37 passed`, integration `135 passed`, event-contract `4 passed`. (Plus my formatted checker repro is present under `tests/checker/m9/`, which `task check` does not collect.)
- `task arch` (run myself): **PASS** — 16 import-linter contracts kept, 37 arch tests passed.
- Overall: **PASS-WITH-NITS** — every task's DoD is genuinely met and survives adversarial probing; one documentation/DoD-claim is inaccurate (the "sub-run truth gate") though the code itself is faithful to arch §9/§11.2.

This is the strongest milestone so far in terms of *test quality*. The M9 tests are not mirrors of the implementation: the topology matrix dispatches through the real bus and router, the scrubber asserts byte-equality against live projections captured at every batch boundary, the counterfactual fork runs on a real git forest and proves later parent work does not leak into the child, and the diagnostics restart test genuinely fails when restore is removed (I verified the mutation myself — see N1). I probed each of the five tasks adversarially and the core claims hold.

---

## Per-task

- **M9-T1 (topologies) — PASS.** `normalize_topology_spec` / `topology_config_from_spec` record a declarative spec in `topology.reconfigured`, and `TopologyService` rebuilds the graph from the spec, not derived edges (`core/planes/execution/topology.py:131-142`). `TopologyGraph.evaluate` implements hierarchy/linear/sparse/hybrid for every operation (`core/domain/topology.py:205-645`). The matrix test (`tests/module/test_topology_matrix_full.py`) drives `topology.reconfigure` on the bus then `message.send` on the bus and `router.check_access`, and asserts both delivery effects and that denied messages reach no session. Replay, acyclicity, and invalid-config rejection are covered. A hierarchy-parents / hybrid-subgraph loss on replay (a real risk) is fixed and tested.
- **M9-T2 (interactions) — PASS.** All ten arch §10.4 protocols are registered via `create_builtin_interaction_plugins` and asserted equal to the exact expected id set (`test_interaction_protocols_m9.py:130-132`). The six new protocols pass `assert_plugin_conforms` and each has positive + negative completion tests matching §10.4 (delegation task→claim→result, negotiation quorum, synthesis ≥2 authors, adversarial survivor rebuttal, competition K runnable, blackboard collaboration smoke-gated). Exit-on-deadline is exactly-once.
- **M9-T3 (decisions) — PASS (with N2).** Eleven decision protocols via `create_all_decision_plugins` (`5 v1 + 6 M9`); the six new ones pass `assert_plugin_conforms` (`test_decision_protocols_m9.py:117-119`). Satisficing is truth-gated both in the plugin and at `DecisionEngine._handle_result` and `run.terminate` (`core/planes/control/decision_engine.py:226-248`, `lifecycle_manager.py:239-264`); the test at `test_dimension_matrix_m9.py:173-184` proves peer applause is not evidence and a forced `decision.result` is rejected. `subrun.report` is declared internal/service-only in `primitives.yaml:1736-1746` and I confirmed the authority guard rejects USER (`internal_principal_required`) and a wrong service (`.rejected service_principal_not_allowed`) **before** the handler. The agentic sub-run round-trip is genuine (child decides by `argument_based` under its budget slice, `subrun.reported` → parent adopts). **See N2 for the doc-claim gap on adopted sub-run results.**
- **M9-T4 (diagnostics) — PASS.** Four arch §12.3 diagnostics, each with a firing fixture and a healthy twin with explicit `expect` sets (`tests/integration/fixtures/diagnostics/`, 11 files); the test asserts the exact raised `(diagnostic, kind, subject)` set per fixture. Diagnostics are recorded out-of-band as `diagnostic:<id>` and **never act** (verified: the dismissed hypothesis stays dismissed; `test_process_diagnostics.py:141-142`). The restart test proves bookkeeping is rebuilt from the log and a logged finding is never re-raised; I disabled `runtime.py:563` restore and the test failed, then restored it cleanly — the mutation claim is real.
- **M9-T5 (replay/fork) — PASS.** `run.fork --at-seq N --apply` is tested on a real git forest (`test_counterfactual_fork.py`): the copied prefix folds to the parent's exact state at N (normalized projection equality), every tree is restored to its **seq-N head** from `repo.bundle`, and I confirmed the restore derives heads from `forest_at(run, at_seq)` (log-derived) rather than bundle tips (`workspace_manager.py:824-846`), so a later-captured covering bundle still restores at N. Divergence is real (child unanimity vs parent majority), later parent commits do not leak, lineage/no-session are asserted, and an interrupted fork is finished idempotently on restart. `seed_forked_run` is atomic (one `CommitBatch` at `expected_last_seq=0`), deep-copies payloads, and re-keys only event ids/causes (not paths) (`core/kernel/bus.py:523-622`). The scrubber asserts byte-equality with live projections at every batch boundary in both directions across a checkpoint (`test_replay_scrubber.py:84-96`). CLI `swarm replay`/`swarm fork` and cockpit scrubbing are exercised against a real `LocalSwarmd` over a unix socket (`test_replay_and_fork_cli.py`).

---

## Non-blocking findings

### N1 — Verified (positive): the diagnostics restart test is load-bearing
I commented out `self._diagnostics.restore(rid)` (`core/daemon/runtime.py:563`) and ran `test_restart_restores_diagnostic_bookkeeping_and_never_raises_twice`: it fails (`assert [] == ['repeated_revisions']`). The file was restored byte-for-byte (`git diff` empty). The progress-log claim "the restart test fails with restore disabled (verified)" is honest.

### N2 — Documentation/DoD claim overstates the truth gate for adopted sub-run results (`progress/M9.md:23`, `docs/adr/0018-...md` §6)
The progress log and ADR 0018 §6 state that "the truth-wins invariant still applies to satisficing **and adopted sub-run results**" and "the parent's truth-wins invariant still applies to the adopted result." It does not. `TRUTH_BASED_DECISION_PROTOCOLS = {truth_wins, satisficing}` (`core/domain/decision.py:11`) excludes `agentic_subrun`, so an adopted sub-run selection falls into the non-truth branch of `_handle_result` and is accepted even with **zero evaluations**. My repro (`tests/checker/m9/test_m9_subrun_truth_claim.py`) drives a real daemon, gets `cand-b` selected by `argument_based` (no evaluation) and adopted by the parent with `verified_by_eval_id=None` and `accepted=True`.

This is **not** a code defect against the architecture: arch §9 scopes the hard truth invariant to `truth_wins`/`satisficing` only, and §11.2 classifies agentic sub-run decisions (argument-based, synthesis, delegated authority, external arbitration) as a separate, non-truth-based class. So the implementation is correct; the *claim* is wrong. Fix the documentation (soften "still applies to adopted sub-run results"), or, if the owner actually wants adopted sub-run results to be truth-gated, that is a behavior change needing a test like my repro inverted. No code change is required for M9 to pass architecturally.

### N3 — `tests/contract/test_plugin_contract.py:33` still conformances only the v1 five decision plugins
It uses `create_builtin_decision_plugins()` (5), while the six M9 decision plugins are conformance'd in `test_decision_protocols_m9.py:117-119`. Coverage is complete across the two files (all 11 run `assert_plugin_conforms`), so this is only a readability nit: one factory (`create_all_decision_plugins()`) would make "all decisions conform" obvious in one place. Not a coverage gap.

### N4 — `ExcessiveCommunicationDiagnostic` does not count artifact-topic blackboard posts as work or tokens (`plugins/diagnostic/builtin.py:411-419`)
An artifact/candidate-topic blackboard post is neither a token nor a counted work event. Harmless for the §12.3 "message tokens vs artifact/verification events" signal (the work events are `candidate.published`/`evaluation.completed`/`tree.*`), and the fixtures cover the intended cases. Just noting the edge for future threshold tuning.

---

## Architecture & test-quality audit (hand-verified)

- **Bus is the only write path:** the M9 modules only *read* `state_store.projections` and mutate via `bus.dispatch` / `record_plugin_event` / `seed_forked_run`. `tests/arch/test_only_bus_mutates.py` green.
- **Plugin purity:** `test_plugin_purity.py` now asserts **37** built-ins (9 topology + 10 interaction + 11 decision + 3 policy + 4 diagnostic) return only pure effects under a frozen context — matches the ADR's "37 built-in plugins."
- **Registry/surface parity:** `topology.reconfigure` new params and the `subrun.report` primitive are in `primitives.yaml`, generated types, and `registry_surface.json`; `test_registry_parity.py` (6) green.
- **Schema versioning:** the golden event-schema file gained `run.forked`, `run.fork.seeded`, `subrun.reported`, `diagnostic.raised` and new fields with **0 removed lines** (purely additive); event-contract check green.
- **Test isolation:** no live model / real `hc` in the default suite; M9 integration uses fakes and a real git/shadow forest only under `tests/integration`.
- **§17.1 disposition (ADR 0019 §5):** honest. Each "Later" row is either implemented (hierarchy/sparse/linear/hybrid; delegation/negotiation/synthesis/emergent; weighted/Pareto/argument-based/agentic sub-run; 4 diagnostics) or explicitly deferred with a named consumer (human panels → M11; independent-swarm-as-`EvaluatorPort` → M10; pi/non-`hc` → M11; learned policies/prior → M10; shallow clones → deferred optimization). Matches arch §17.1.

---

## Recommendation to the owner
**PASS-WITH-NITS.** M9 is genuinely done to its DoD and the architecture. Before closing, correct N2 in `progress/M9.md` and ADR 0018 (the "adopted sub-run results" sentence) so the written invariant matches the actual, architecturally-correct behavior — or, if stronger sub-run gating is wanted, route it as a follow-up with a test. N3/N4 are optional polish. Then commit, tag `m9-done`, and merge.
