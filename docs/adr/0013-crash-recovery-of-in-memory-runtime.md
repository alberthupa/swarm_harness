# ADR 0013 — Crash recovery of in-memory runtime state

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T5 (arch_summary.md §8.5, §11.4)

## Context

Durable state already survives a crash. Events and projections live in SQLite with a JSONL
mirror, and `RestartReconciler` (M2) reconciles pending effects with a probe: it never blindly
resends an effect that has no dedup. A restarted daemon still lost everything kept in memory:

- session bindings;
- active interaction, decision and policy plugins, with their bookkeeping (peer-review exits,
  phase-script progress, recovery and limit ladder rungs);
- kernel timers (`interaction_clock`, `health_watch`, `limit_retry`);
- the preflight gate;
- staleness tracking.

There was also a latent hazard. Every service numbers its internal commands from a per-run
in-memory counter, so after a restart a new command could reuse a pre-crash `command_id`. The bus
would then return the stored outcome instead of running the command.

## Decision

1. **Recovery epoch.** The internal primitive `run.recovered` (principal `recovery_service`) bumps
   `run_state.recoveries`. `kernel.ids.internal_command_ids` builds every service's ids as
   `{run}_r{epoch}_{prefix}_{seq}` once epoch > 0. Ids for fresh runs are unchanged.
2. **`RunRecovery` (daemon composition root)** runs in `SwarmDaemon.startup_reconcile` for every
   active run with events, in three phases:
   - **Phase 0, before effect reconciliation.** Hydrate the run and rebind surviving sessions by
     their `swarm_run`/`swarm_agent` labels. A reconciled send or stop then reaches the right
     session.
   - **Phase 1, silent restore, no commands.** Each engine's `restore(run_id)` re-activates its
     plugin from the log: interaction since the last `interaction.switched`, decision from the
     last `decision.switched`, and the policy from the first `phase.started`. Each then
     warm-replays its inputs through `on_event` and **discards the effects**, because they were
     applied before the crash. The steps that follow restore the rest:
     - `StalenessMonitor.restore` gives active agents a fresh grace window and keeps their last
       health; agents still owned by the limit ladder stay excluded.
     - `LimitWatcher.restore` re-arms `limit_retry` timers for the remaining wall-clock delay of
       every `agent.restart.scheduled` without a later restart, replace or kill.
     - The interaction clock is re-armed.
     - `ObjectiveManager.restore` rebuilds an unfinished preflight gate by folding the recorded
       verdicts.
   - **Phase 2, commit then resume.** Dispatch `run.recovered` with the session, timer, plugin and
     pending-effect summary; this bumps the epoch. Then resume the pending jobs:
     - sync sessions whose state changed while the daemon was down;
     - report active agents with no session as `lost` (the T3 recovery ladder takes over);
     - execute `health.check.requested` events that have no verdict;
     - continue the gate, requesting only checks that were never requested;
     - re-run a `decision.requested` that has no `decision.completed`.
3. `SwarmDaemon(recover_runs=False)` turns this off. A daemon without storage has nothing to
   recover.

## Consequences

- No side effect repeats. Sessions are not respawned, directives and messages are not re-sent,
  and health checks are not re-requested. The only work that runs again is work whose result
  was never recorded.
- Warm replay hands plugins the *current* state view rather than the historical one. That is
  enough for the deterministic built-ins. A future plugin that depends on historical state during
  replay would need explicit snapshots.
- Orphan sessions (labelled for the run but not owned by an active agent) are reported, not
  stopped. Deciding to stop them is an operator action.
- The `HealthMonitor` verdict cache is not restored. A later check re-probes, which is acceptable
  for a read-only probe.

## Amendment (2026-12-09): runs with no surviving session are ended

Phase 2 gained one step between the session sync and the `lost` reports. When
`SwarmDaemon(abandon_orphaned_runs=True)` — `LocalSwarmd`, i.e. the real `swarmd`, sets it; a bare
`SwarmDaemon` keeps the behaviour above — and a run has a roster but no rebound session and no
active agent with a bound session, `RunRecovery` dispatches the internal `run.abandon`
(principal `recovery_service`; handled as `run.terminate` with outcome `aborted`) and stops
recovering that run. The report lists it under `abandoned`.

Why: reporting every agent as `lost` handed the run to the recovery ladder. In supervised mode
that left restart proposals nobody was watching and a run shown as `running` forever; in
autonomous mode it re-spawned the whole roster on every daemon start, long after the user had
moved on. Runs left alone: no agents yet (drafts, unfinished preflight), already terminated, or
with a pending approval of their own `run.terminate`.

This narrows "Sessions are not respawned" above from a property of recovery to a property of the
whole restart for such runs: nothing is respawned by the ladder either.
