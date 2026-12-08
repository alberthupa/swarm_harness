# ADR 0018 — Counterfactual fork and agentic decision sub-runs

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M9-T3, M9-T5 (arch_summary.md §10.4, §13.4)

## Context

Arch §13.4 (2) asks for `swarm fork <run> --at-seq N --apply '<primitive>'`. It restores every
git tree and the blackboard as of `N` from `repo.bundle`, links `parent_run_id`, and runs an
alternative sequence, so A/B tests start from identical mid-run states. §10.4 asks for an
"agentic sub-run" decision: a scoped child swarm, with its own protocol and budget slice,
decides for the parent.

The constraints: the event log is the only source of truth; the bus is the only write path;
plugins are pure; recovery must survive a crash at any point.

## Decision

1. **Two events, two runs.**
   - `run.fork` (structural, `FORK`) records `run.forked` on the parent. The record holds the
     child id (default `<run>-fork-<n>`), `at_seq`, purpose, budget slice, config overrides,
     the `apply` list and, for decision sub-runs, the candidate ids.
   - The `ForkService` (control plane) then materializes the child with
     `CommandBus.seed_forked_run`, an atomic append at `expected_last_seq = 0`:
     - parent events `1..N`, copied with their type, payload, actor, timestamp and phase;
     - event ids and causes re-keyed `ev_<parent>_` → `ev_<child>_`;
     - then `run.fork.seeded`.

   The child's projections at `N` are the parent's at `N` by construction. Replay needs nothing
   new.
2. **The child owns no live session.** `run.fork.seeded` sets every agent to `lost` with no
   session, applies the budget slice as the child's limits, and records `lineage`. The parent
   lists its children; the child names its parent and `forked_at_seq`. Agents re-enter through
   the normal recovery and expansion paths. A fork never shares a running harness with its
   parent.
3. **Forest from the bundle.**
   - If the parent has a workspace at `N`, the handler needs a `repo.bundle` captured after the
     last `tree.*` / `workspace.initialized` event at or before `N`. Without one it rejects with
     `no_bundle_covering_seq`, so a fork never silently uses a newer forest.
   - The workspace manager restores the forest from that bundle into the child's run directory
     (`restore_forest(..., target_run_id=child)`).
   - The seed event rewrites the tree paths.
4. **Divergence is ordinary primitives.**
   - After seeding, the daemon re-activates the child's interaction, decision, policy and
     diagnostic engines, as it does after a crash.
   - The service then dispatches the `config_overrides` (topology / interaction / decision
     switches) and the `apply` list as the forking actor, against the child.
   - Every applied primitive passes the child's authority guard, locks and approval mode, like
     any other command.
   - Command ids come from `kernel.ids.fork_command_ids` (fact-keyed, epoch-independent), so a
     replayed materialization is idempotent.
5. **Crash safety.**
   - Each step is idempotent: seeding returns the existing events; restore is a no-op when
     present; applied commands dedupe on their ids.
   - `startup_reconcile` re-materializes any `run.forked` whose child is missing or
     incomplete.
6. **Agentic sub-run = fork with `purpose: decision`.**
   - On `decision.requested`, the `agentic_subrun` decision plugin proposes `run.fork` with an
     inner decision protocol (default `argument_based`), optional interaction, budget slice,
     candidate ids, and `apply = [decision.request]`.
   - When the child's first `decision.completed` lands, the service dispatches the internal
     `subrun.report` (only the `fork_service` principal may) on the parent. That records
     `subrun.reported`; the plugin turns it into the parent's `DecisionResult`.
   - The adopted result is **not** truth-gated in the parent. Like argument-based and delegated
     decisions, an agentic sub-run is a non-truth decision class (arch §9, §11.2), so
     `TRUTH_BASED_DECISION_PROTOCOLS` stays `{truth_wins, satisficing}`. A parent that needs a
     verified winner sets the sub-run's inner protocol to `truth_wins` or `satisficing`. The
     child's decision engine then enforces the invariant before anything is reported. The
     checker's repro `tests/checker/m9/test_m9_subrun_truth_claim.py` pins this behaviour.
7. **Client surface.**
   - `swarm fork RUN --at-seq N --apply '<primitive k=v ...>'` is `run.fork` with the apply list
     parsed in palette syntax.
   - `swarm replay` and the cockpit scrubber (`run.replay` / `run.timeline`) are read-only folds
     of the log (`kernel.ReplayScrubber`).

## Consequences

- The child's log is self-contained: it replays, exports and diffs with no reference to the
  parent beyond `lineage`. The cost is that the prefix is stored twice, which is acceptable for
  A/B runs.
- A fork mid-way through tool calls cannot resume an agent's reasoning, which is never
  derivable from events (§13.4 (1)). Forks restart agents from state, which is what a
  counterfactual needs.
- `subrun.report` is a new internal primitive (MCP excludes it). `run.forked`,
  `run.fork.seeded` and `subrun.reported` are additive schemas.
- Not done: merging a child's trees back into the parent automatically. The parent adopts a
  sub-run's *decision* only; moving artifacts across runs is an explicit later operation.
