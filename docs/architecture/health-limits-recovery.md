# Health, limits and recovery (M6)

How the code implements arch_summary.md §10.2 (health), §11.1.1 (limits) and §8.5/§11.4
(durability). Decisions: ADR 0010 (preflight), ADR 0011 (runtime staleness and recovery ladder), ADR 0012 (provider limits, fallback ladder, budget governor) and ADR 0013 (crash recovery).

## Preflight `health.check` (M6-T2)

| Piece | Module | Role |
| --- | --- | --- |
| Verdict model | `core/domain/health.py` | `HealthVerdict`, `HealthCheckItem`, `ProbeOutcome`, `PreflightReport`, `classify_preflight`, `preflight_cache_key`, `pairing_key` |
| Port | `core/domain/ports.py::HealthCheckerPort` | `harness_id`, `cache_identity(request)`, `preflight(request) -> PreflightReport` |
| Monitor | `core/planes/execution/health_monitor.py::HealthMonitor` | `health.check` → `health.check.requested`; post-commit check (cached or fresh); internal `health.checked` (principal `health_monitor`); `health.status` |
| Gate | `core/planes/control/objective_manager.py` | config apply → one check per agent → `fallbacks` on `unhealthy` → spawn all + interaction switch, or `escalate(critical)` + `run.pause` |
| Spawn guard | `core/planes/execution/agent_manager.py` | `unhealthy_pairing` / `preflight_required` rejects; `agent.spawned.health_{check_id,verdict}` |
| Projection | `HealthProjection` (`health`) | requests, results, `latest_by_pairing`, runtime `agents` (T3) |
| Budget | `BudgetProjection.health_probes`, `used_cost_usd` | fresh probes and their cost; cached verdicts cost 0 |
| Adapters | `adapters/health_fake`, `adapters/health_local` | scriptable fixtures; real static checks (PATH binary, model, dir writable, credentials env, capability gaps) + nonce probe through `SessionPort` |

Verdict rules: any `fail` or an unanswered probe → `unhealthy`; any `warn` or missing capability
→ `degraded` (proceeds, limitation recorded); otherwise `healthy`. A harness without a checker is
`degraded` (`no_health_checker`). A crashing checker is `unhealthy` (`checker_error`) and is not
cached.

Cache: in `HealthMonitor`, keyed by harness, checker identity (harness version + directory
fingerprint), model, effort and options; TTL 3600 s on the bus clock. Each run still records a
`health.checked` with `cached: true`.

Enabling: `SwarmDaemon(health_checkers={...})` turns preflight on; `require_preflight=True|False`
overrides. Agent specs may declare `fallbacks: [{harness, model, effort?}]`.

## Runtime staleness and the recovery ladder (M6-T3)

The watchdog reports. The control policy decides what to do (ADR 0011).

| Piece | Module | Role |
| --- | --- | --- |
| Thresholds | `core/domain/health.py` | `StalenessThresholds`: watch interval, idle/working no-progress windows, no-liveness window, token burn, repeated markers, phase grace; `by_protocol` overrides |
| Monitor | `core/planes/execution/staleness_monitor.py` | `StalenessMonitor`: reads committed events and runs detectors on the periodic `health_watch` kernel timer. Submits `agent.health.changed {new_state, reason, detector, evidence}` as `health_monitor`. `record_heartbeat` records `agent.heartbeat` |
| Nudge | `AgentManager` `agent.nudge` | Optionally queues `session.interrupt`, then `session.send` with the nudge prompt; records `agent.nudged` |
| Projection | `health.agents[agent_id]` | Latest state, detector, evidence and `alerts` (consecutive non-healthy alerts; reset by `healthy`) |
| Ladder | `plugins/policy/recovery.py` | `RecoveryLadder`, used by `static` and `rule_table`/`hybrid` under `control_policy_config.recovery` |
| Daemon | `SwarmDaemon(staleness=..., monitor_staleness=True)` | The monitor is on by default with `StalenessThresholds()` defaults; `staleness` overrides the thresholds, and `monitor_staleness=False` turns it off. It used to be off unless thresholds were passed, so exit and lost-session handling silently depended on the caller (M6 checker finding 1) |

**Signals.** Progress means an event authored by the agent itself: `blackboard.*`,
`candidate.*`, `hypothesis.*`, `message.sent`, or a new heartbeat `progress_marker`. Liveness
means substrate status changes (`agent.state.changed`) and heartbeats. Burn is the agent's
`agent.usage` tokens since its last progress.

**Detectors.**

| Detector | New state | Fires when |
| --- | --- | --- |
| `blocked` | `blocked` | The session reports `blocked`. Fires immediately and is never re-alerted. Unblocking emits `healthy` |
| `session_exited` / `session_lost` | `unresponsive` | The session reaches `exited`, `failed` or `lost` without an `agent.kill` command. Fires immediately |
| `no_liveness` | `unresponsive` | No liveness signal for `no_liveness_s` |
| `repeated_output` | `stalled` | `repeated_output_count` identical heartbeat markers in a row |
| `token_burn_no_progress` | `stalled` | Tokens burned since the last progress reach `token_burn_without_progress` |
| `working_no_progress` / `idle_no_progress` | `stalled` | No progress for the window that matches the session's state |

No detector fires within `phase_grace_s` of `phase.started`. A state that persists is re-alerted
once per window (reason `still_<state>`), and each alert moves the ladder up one rung.

**Ladder.** The defaults are below. Each rung maps to a primitive, and normal authority applies:
`agent.restart`, `pairing.replace` and `agents.reduce` are `by_mode`.

| Health state | Default rungs, in order |
| --- | --- |
| `stalled` | `nudge`, `interrupt`, `restart`, `replace`, `reduce`, `escalate` |
| `unresponsive` | `restart`, `replace`, `reduce`, `escalate` |
| `blocked` | `escalate` |

- A rung that doesn't apply is skipped: `replace` needs `recovery.replacements[agent]`, and
  `reduce` needs more active agents than `min_agents`.
- Once the ladder runs out there is a single critical escalation.
- Two extra rungs end the run: `abort` and `abort_if_unapproved`. Both use
  `run.terminate{aborted}`. `abort_if_unapproved` aborts only if the agent has not approved every
  candidate's current revision.
  An agent that left while its approvals were still current is remembered as *departed*. The
  first later `candidate.published` it has not approved aborts the run. This mirrors the
  script's per-tick `approval != current` check (M6 checker finding 1).

The `swarm_debate` preset uses
`unresponsive: [abort_if_unapproved]`, `stalled: [nudge, escalate]`, `blocked: [escalate]`.
That copies the script: a peer that exits before signing off aborts the debate.

## Provider limits and the fallback ladder (M6-T4)

| Piece | Module | Role |
| --- | --- | --- |
| Classification | `AgentManager.ingest_session_event` | Turns a `SessionEventKind.LIMIT` (the driver's or adapter's `LimitKind` plus retry hint) into `limit.detected`, submitted as `limit_watcher` |
| Watcher | `core/planes/execution/limit_watcher.py` | `LimitWatcher` handles `limit.detected` and adds the pairing and its per-run `occurrence`. It arms a `limit_retry:<agent>` timer on `agent.restart.scheduled` and cancels it on restart, replace, kill or run end |
| Projection | `health.limits[pairing][kind]` | Count of repeated limits per (harness, model, worktree), kept for RSI |
| Ladder | `plugins/policy/limits.py` | `LimitLadder` under `control_policy_config.limits`, used by `static` and `rule_table`/`hybrid` |
| Governor | `core/kernel/governor.py` | `ResourceGovernor` (`BudgetHook`) on the daemon's bus. It refuses provider dispatches once hard budgets plus reserve are reached (`budget_exceeded`) |

**Default ladders.** Each `limit.detected` for an agent and kind moves that agent's ladder up one
rung. Progress by the agent resets it.

| Limit kind | Default rungs, in order |
| --- | --- |
| `transient_error` | `retry`, `retry`, `reroute`, `escalate` |
| `rate_limit` | `retry`, `reroute`, `reduce`, `escalate` |
| `quota_exhausted` | `reroute`, `reduce`, `escalate` |
| `context_window_exceeded` | `compact`, `reroute`, `escalate` |
| `model_unavailable` | `reroute`, `escalate` |

**Rungs.**

| Rung | Primitive | Behaviour |
| --- | --- | --- |
| `retry` | `agent.restart{delay_seconds}` | Waits for the provider's hint, otherwise `backoff_base_seconds · 2^n` (capped). The restart handler records `agent.restart.scheduled`, then the `limit_retry` timer fires and the ladder proposes the restart |
| `compact` | `agent.restart{continuation}` | Same pairing. The new session receives a continuation brief built from projected candidates and the agent's own open objections |
| `reroute` | `pairing.replace` | Moves to the next unused alternate in `limits.alternates[agent]`, skipping the current pairing and any pairing whose latest preflight verdict is unhealthy |
| `reduce` | `agents.reduce` | Only while more than `min_agents` are active |
| `degrade` | `interaction.switch` | Switches to `limits.degrade_interaction` |
| `escalate` | `escalate{critical}` + `run.pause` | Also the single fallback once the ladder runs out |

`retry` needs the `retry` capability in the pairing's descriptor and `compact` needs
`compact_context` (`limits.fallbacks`). Any rung that needs a provider (`retry`, `compact`,
`reroute`) is skipped once the run budget is exhausted, and the escalation then says so.

**Continuity.** `pairing.replace` keeps `agent_id`, so authorship, approvals and blackboard history
carry over. It inherits `options` (worktree `cwd`) and `effort` unless overridden. It sends the
continuation after spawn and refuses a pairing whose latest preflight verdict is unhealthy.

**Budget.** Usage is keyed by `agent_id` and is never reset by a restart or reroute. Retries are
charged to the same run, and the governor applies the same rule to every actor.

**Staleness.** A `limit.detected` hands the agent to the limit ladder. The `StalenessMonitor` stops
alerting for that agent until it is restarted or replaced, so the two ladders never both act.

## Crash recovery (M6-T5)

`SwarmDaemon.startup_reconcile` recovers every active run that has events. `RunRecovery`
(`core/daemon/recovery.py`) does it in three phases (ADR 0013).

**Phase 0: rebind.** `RunRecovery.rebind_sessions` hydrates the run and rebinds surviving
sessions by their `swarm_run`/`swarm_agent` labels. This runs *before*
`RestartReconciler.reconcile()`, so a reconciled `session.send` or `session.stop` reaches the
right session.

**Phase 1: silent restore.** No commands are dispatched, and any effects are discarded.

| Component | `restore(run_id)` brings back |
| --- | --- |
| `InteractionProtocolEngine` | The plugin from the last `interaction.switched`, warm-replayed, and the `interaction_clock` |
| `DecisionEngine` | The plugin from the last `decision.switched`, plus any `decision.requested` without a `decision.completed` |
| `ControlPolicyEngine` | The policy from the projection config, warm-replayed from the first `phase.started`, including ladder rungs |
| `StalenessMonitor` | Tracks for active agents with a fresh grace window, their last health, and the `health_watch` timer |
| `LimitWatcher` | `limit_retry` timers with their remaining wall-clock delay |
| `ObjectiveManager` | An unfinished preflight gate, rebuilt from the recorded `health.checked` verdicts |

**Phase 2: commit and resume.** `RunRecovery` dispatches `run.recovered` as `recovery_service`.
That bumps `run_state.recoveries`, and internal command ids become `{run}_r{epoch}_…`
(`kernel/ids.py`), so they cannot collide with stored pre-crash outcomes. Then it:

1. syncs sessions whose state changed while the daemon was down;
2. with `abandon_orphaned_runs=True` (set by `swarmd`, off for a bare `SwarmDaemon`): a run that
   has a roster but not one live session left is terminated with the internal `run.abandon`
   primitive (outcome `aborted`, reason "no agent session survived the swarmd restart") and
   recovery of that run stops here. Without this the run stayed `running` forever in supervised
   mode, and in autonomous mode the ladder re-spawned its whole roster on every restart. A run
   with no agents yet, or one waiting for approval of its own `run.terminate`, is left alone;
3. reports active agents with no session as `lost`, which the staleness ladder then handles;
4. executes unanswered `health.check.requested` events;
5. resumes the gate;
6. re-runs a lost decision.

`StartupReconciliationReport.recovered_runs[run_id]` gives `epoch`, `rebound_sessions`,
`lost_agents`, `orphan_sessions` (reported, not stopped), `rearmed_timers`, `restored_plugins`,
`resumed` and `abandoned`. Pass `recover_runs=False` to turn recovery off.
