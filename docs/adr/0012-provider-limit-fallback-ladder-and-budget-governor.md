# ADR 0012 — Provider-limit classification, fallback ladder, continuity and budget governor

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T4 (arch_summary.md §11.1.1, §8.4)

## Context

A pairing that passed preflight can still hit `rate_limit`, `quota_exhausted`,
`context_window_exceeded`, `model_unavailable` or `transient_error` mid-run. Arch §11.1.1 asks for
typed `limit.*` events, a configurable fallback ladder chosen by policy, continuity across reroutes
(`pairing.replaced {reason: limit.*}`) and budget accounting that a flaky provider cannot drain.
`primitives.yaml` declared `limit.detected` with an enum (`context_window`, `auth_error`) that
disagreed with the domain `LimitKind`.

## Decision

1. **Classification.** Drivers and session adapters already emit `SessionEventKind.LIMIT` with a
   `LimitKind` and retry hint. `AgentManager.ingest_session_event` turns it into `limit.detected`
   submitted by service principal `limit_watcher`. The registry enum now equals `LimitKind`.
   `retry_after_seconds` is a number. The new `LimitWatcher` (execution plane) handles the
   primitive and emits `limit.detected {agent_id, limit_kind, detail, retry_after_seconds?,
   session_id?, harness, model, pairing, occurrence}`. `occurrence` is the count of that kind on
   that pairing in the run.
   The `health` projection keeps `limits[pairing][kind]` counts, so repeated limits per
   (harness, model) are on record for later RSI.
2. **Ladder (policy-owned, pure).** `plugins/policy/limits.py` `LimitLadder`, configured under
   `control_policy_config.limits`, is used by `static` and `rule_table`/`hybrid`. Each
   `limit.detected` for an agent advances that agent's rung for that kind. Progress by the agent
   (`candidate.*`, `blackboard.*`, `message.sent`) resets its rungs.
   Defaults:
   `transient_error: [retry, retry, reroute, escalate]`, `rate_limit: [retry, reroute, reduce,
   escalate]`, `quota_exhausted: [reroute, reduce, escalate]`, `context_window_exceeded: [compact,
   reroute, escalate]`, `model_unavailable: [reroute, escalate]`.
   Rungs:
   - `retry` → `agent.restart {delay_seconds}`. The delay is the provider hint, otherwise
     `backoff_base_seconds * 2^n` capped at `backoff_max_seconds`. The restart handler records
     `agent.restart.scheduled` without effects. `LimitWatcher` arms a `limit_retry` kernel timer,
     and on `deadline.reached` the ladder proposes the actual restart. Timing is under the bus clock
     and the decision stays with the policy.
   - `compact` → `agent.restart {continuation}`. The continuation prompt is built from projected
     state (current candidate, revision, summary, the agent's open objections) and sent to the new
     session right after spawn. Work is not discarded. LLM transcript summarisation can be added
     later behind the same rung.
   - `reroute` → `pairing.replace` to the next declared alternate in `limits.alternates[agent]`.
     Alternates already used, or with an `unhealthy` preflight verdict, are skipped.
   - `reduce` → `agents.reduce` while more than `min_agents` are active.
   - `degrade` → `interaction.switch` to `limits.degrade_interaction`.
   - `escalate` → `escalate {critical}` + `run.pause`.
   Rungs that the agent's capability descriptor rules out are skipped (`limits.fallbacks`: `retry`
   for retry, `compact_context` for compact). So are rungs the budget rules out (see 4).
3. **Continuity.** `pairing.replace` keeps `agent_id`, so candidates, approvals and blackboard
   authorship carry over. It now inherits the agent's `options` (worktree `cwd`) and `effort`
   unless overridden, accepts an optional `continuation` sent after spawn, and is refused
   (`unhealthy_pairing`) if the latest preflight verdict for the target pairing is unhealthy.
   Pending deliveries to the old session are fenced by the existing stop-then-spawn effect order.
4. **Budget.** A concrete `ResourceGovernor` (`BudgetHook`) is installed on the daemon's bus. Before
   any dispatch to a provider (`agent.spawn`, `agents.expand`, `agent.restart`, `pairing.replace`,
   `agent.send`, `agent.nudge`) it reserves headroom: it rejects (`budget_exceeded`) when
   `used + reserve` would pass a hard `max_tokens` / `max_cost_usd` / `max_turns`. Retries and
   reroutes are charged to the same run and agent, because usage is keyed by `agent_id`, and
   nothing resets it. Observed `agent.usage` reconciles. The ladder reads the same budget from its
   state view. Once exhausted, it skips every redispatch rung and goes straight to escalate.

## Consequences

- Budgets were declared but never enforced; with the governor installed, a run without
  `budget.set` is unaffected.
- Retry timers are in-memory. M6-T5 must re-arm them from `agent.restart.scheduled` events
  without a matching restart.
- The ladder is deterministic; adaptive (LLM) policies may pick rungs differently later through
  the same primitives.
