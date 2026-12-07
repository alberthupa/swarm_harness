# ADR 0011 — Runtime staleness monitor and policy-owned recovery ladder

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T3 (arch_summary.md §10.2.2, §11.4)

## Context

Live agents can be alive but not progressing (stale), blocked on a human, or gone. Arch §10.2.2
requires a deterministic, cheap watchdog that separates liveness from progress, records
`agent.heartbeat` / `agent.health.changed` with cause and evidence, and leaves the *choice* of
recovery (nudge, interrupt, restart, replace, reduce, escalate) to the control policy. The M6-T1
follow-up adds: an agent whose session exits before approving the current revision must be handled
like `swarm-debate.sh` (abort).

## Decision

1. **`StalenessMonitor` (Execution plane)** consumes committed events only, never screen output:
   - *liveness*: `agent.spawned`, `agent.state.changed` (session substrate status),
     `agent.heartbeat` signals;
   - *progress*: events authored by the agent (`blackboard.posted`, `candidate.*`,
     `hypothesis.*`, `message.sent`) and heartbeat `progress_marker` changes;
   - *burn*: `agent.usage` tokens since the agent's last progress.
   It runs detectors on a periodic kernel timer (`health_watch`) driven by the bus clock.
2. **Detectors** (thresholds in `StalenessThresholds`; per-interaction-protocol overrides; a
   phase-start grace window):
   `blocked` (immediate on substrate `blocked`, never auto-escalated past a human),
   `session_exited` / `session_lost` → `unresponsive` (immediate, unless the exit was a
   commanded `agent.kill`), `idle_no_progress`, `working_no_progress`, `token_burn_no_progress`,
   `repeated_output` (N identical heartbeat markers) → `stalled`, `no_liveness` → `unresponsive`.
   A progress or liveness recovery emits `healthy`. A non-healthy state that persists for another
   full window is re-alerted (`still_<state>`); `blocked` is never re-alerted.
3. **Events.** The monitor submits `agent.health.changed {previous_state, new_state, reason,
   detector, evidence}` as service principal `health_monitor`; `agent.heartbeat` is recorded via
   `StalenessMonitor.record_heartbeat` (agent-side tool path). The `health` projection keeps per
   agent state, detector, evidence and the consecutive alert count.
4. **Recovery ladder is policy-owned and pure** (`plugins/policy/recovery.py`), shared by `static`
   and `rule_table` (hence `hybrid`). Each alert for an agent advances one rung; `healthy` resets.
   Defaults: `stalled: [nudge, interrupt, restart, replace, reduce, escalate]`,
   `unresponsive: [restart, replace, reduce, escalate]`, `blocked: [escalate]`. Rungs map to
   primitives: `agent.nudge`, `agent.nudge{interrupt}`, `agent.restart`, `pairing.replace`
   (skipped without a configured replacement), `agents.reduce` (skipped at `min_agents`),
   `escalate`, `abort` / `abort_if_unapproved` (`run.terminate{aborted}`; the latter only if the
   agent has not approved every candidate's current revision). Configured under
   `control_policy_config.recovery`. Authority still applies: structural rungs are `by_mode`.
5. **`agent.nudge`** is implemented by `AgentManager`: optional `interrupt` first queues a
   `session.interrupt` effect, then a `session.send` with the nudge prompt; records `agent.nudged`.
6. The `swarm_debate` preset sets `recovery.ladders.unresponsive = [abort_if_unapproved]`.
7. **Amendment (M6 checker finding 1).** The monitor is on by default in `SwarmDaemon`
   (`monitor_staleness=False` opts out). `abort_if_unapproved` also covers an agent that left
   *after* approving, while its approval was still current. The ladder records it as departed,
   and the first later `candidate.published` revision it has not approved aborts the run, as
   `swarm-debate.sh:270-278` does on every tick.

## Consequences

- Monitor tracking state is in-memory; it is reconstructible from the event log (all inputs are
  events), which M6-T5 uses on restart. Ladder rung state lives in the policy plugin.
- Disabled unless the daemon is given `staleness=StalenessThresholds(...)`; existing runs unchanged.
- An LLM judge may later disambiguate; the watchdog itself stays deterministic.
