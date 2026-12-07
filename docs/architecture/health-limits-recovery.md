# Health, limits and recovery (M6)

How the code implements arch_summary.md §10.2 (health), §11.1.1 (limits) and §8.5/§11.4
(durability). Decisions: ADR 0010 (preflight), ADR 0011 (runtime staleness and recovery ladder), and later M6 ADRs.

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
| Daemon | `SwarmDaemon(staleness=...)` | Turns the monitor on. When omitted, runs behave as before |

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

The `swarm_debate` preset uses
`unresponsive: [abort_if_unapproved]`, `stalled: [nudge, escalate]`, `blocked: [escalate]`.
That copies the script: a peer that exits before signing off aborts the debate.
