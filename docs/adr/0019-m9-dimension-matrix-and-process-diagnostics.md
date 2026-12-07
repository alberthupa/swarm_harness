# ADR 0019 — Full dimension matrix, process diagnostics, and the §17.1 "Later" disposition

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M9-T1..T4, M9 DoD (arch_summary.md §9, §10.2–§10.4, §12.3, §17.1)

## Context

M9 completes the coordination dimensions that v1 left as "Later" and adds out-of-band process
diagnostics. Its DoD asks that every §17.1 "Later" item be implemented or deferred by an ADR.

## Decision

1. **Topologies are a declarative spec.**
   - `topology.reconfigure` takes `graph` plus kind-specific parameters:
     - `hub`;
     - `parents` (hierarchy);
     - `stages` (linear);
     - `edges` as `{from, to}` (sparse);
     - `subgraphs` (hybrid: named member groups with their own kind and spec);
     - `blackboard_slices`;
     - `allow_peer_candidate_read`.
   - The normalized spec is recorded in `topology.reconfigured` and kept in the projection.
     The router and the access rules rebuild the graph from the spec, never from derived edges,
     so hierarchy parents and hybrid subgraphs replay exactly.
   - `tests/module/test_topology_matrix_full.py` checks the message and access matrix of all
     nine kinds, plus replay and invalid configurations.
2. **Interactions.** Ten protocols on one pure base (`InteractionProtocolBase`). Six are new:
   - delegation (claim → result);
   - negotiation (latest stance per agent, quorum);
   - synthesis (≥ N parents from ≥ 2 authors via the new `candidate.publish.parent_candidate_ids`);
   - emergent (agents self-trigger evaluation/decision after `min_claims`);
   - adversarial reasoning (survivors need a rebuttal after the last attack);
   - blackboard collaboration (every claimer merged, then a passing smoke evaluation).

   Competition is rewritten as runnable-candidate based.
3. **Decisions.** Eleven protocols. New:
   - weighted;
   - Pareto (non-dominated front over evaluator score vectors);
   - satisficing (first verified candidate meeting thresholds; truth-gated by the engine);
   - argument-based (grounded extension over blackboard argument/attack posts);
   - agentic sub-run (ADR 0018).
4. **Process diagnostics run out-of-band.**
   - The evaluation-plane `DiagnosticEngine` feeds every committed event to the `DIAGNOSTIC`
     plugins under a read-only context. It records only `diagnostic.raised{diagnostic, kind,
     severity, subject, evidence, suggested_primitive}`, as `service:diagnostic:<id>`.
   - Diagnostics never act.
   - There are four:
     - premature convergence (unanimous early sign-off with zero objections; near-identical
       proposals by different authors);
     - minority neglect (supported hypothesis dismissed without falsification);
     - stagnation (flat best score over K evaluations; unchanged republications);
     - excessive communication (message tokens per artifact/verification event).
   - Each raises once per subject. Logged findings re-mark their subjects when the engine
     replays the log after a restart.
   - The §12.3 adaptive triggers are the `suggested_primitive` of each finding. They are adopted
     only by opt-in `DIAGNOSTIC_ADAPTIVE_RULES` in the rule table (`$suggested_primitive`
     action), so the authority guard and approval mode still decide.
   - Fixture traces: `tests/integration/fixtures/diagnostics/*.json`. Each pathology has a
     healthy twin that must stay silent.
5. **§17.1 "Later" disposition.**

| §17.1 row | "Later" item | Disposition |
| --- | --- | --- |
| Topologies | hierarchy, sparse, linear, hybrid | **Implemented** (M9-T1) |
| Interactions | delegation, negotiation, synthesis, emergent | **Implemented** (M9-T2), plus adversarial reasoning and blackboard collaboration |
| Decisions | weighted, Pareto, argument-based, agentic sub-run | **Implemented** (M9-T3), plus satisficing |
| Evaluation | more diagnostics | **Implemented**: four process diagnostics (M9-T4) |
| Evaluation | independent swarms | **Implemented as a decision sub-run** (`agentic_subrun`, ADR 0018); a sub-swarm as an `EvaluatorPort` is **deferred to M10** with the benchmark suite |
| Evaluation | human panels | **Deferred.** Today a human verdict goes through `escalate` + approval gates; a panel evaluator (several humans, aggregated) needs the M11 web client |
| Clients | rich panes, run browser UI, web | **Partly here**: replay scrubber in the cockpit and `swarm replay`. The rest is **M11** |
| Harness drivers | pi, non-`hc` session backends | **Deferred**, not a coordination dimension; tracked for M11 packaging |
| Health / Limits | full recovery ladder, adaptive thresholds, health-aware pairing, predictive quota, learned priors | **M10** (RSI and run analytics own learned priors and adaptive thresholds) |
| Git trees | shallow/partial clones, dependency-cache sharing, sparse trees | **Deferred**: an optimization, with no behavior change |
| Control | supervisor-agent, learned policies | Supervisor-agent: **deferred**; a swarm-agent `ProposedPrimitive` path plus approval gates covers it today. Learned policies: **M10** |
| Learning | automatic lesson extraction, policy optimization | **M10** |

## Consequences

- 37 built-in plugins, all covered by the purity guard and the conformance suite.
- `topology.reconfigure`, `candidate.publish` and `run.fork` gained optional params; the new
  event schemas (`run.forked`, `run.fork.seeded`, `subrun.reported`, `diagnostic.raised`) and
  fields are additive (golden file extended, nothing removed).
- Diagnostic thresholds are per-daemon config (`diagnostic_configs`), not yet per-run. Per-run
  tuning comes with M10's adaptive thresholds.
