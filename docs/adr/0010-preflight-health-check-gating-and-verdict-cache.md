# ADR 0010 — Preflight `health.check`: post-commit execution, spawn gating, fallback, verdict cache

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T2 (arch_summary.md §10.2.1, §8.5)

## Context

A pairing must be proven healthy before it is spawned (initial or replacement), and a real phase
must never start on an unhealthy pairing. A preflight check does I/O (binary lookup, directory
checks, a throwaway probe session), but §8.5 forbids external work inside a command transaction.
The kernel scheduler dispatches committed events FIFO and non-reentrantly, so a control-plane
listener cannot block waiting for a verdict. Open questions: where the verdict cache lives, its
TTL and key, and who owns fallback/escalation.

## Decision

1. **Request/result split, like evaluation (ADR 0007).** `health.check` (user/operator/policy)
   only validates and commits `health.check.requested {check_id, harness, model, …}`. The
   Execution-plane `HealthMonitor` reacts post-commit, runs the harness's `HealthCheckerPort`, and
   submits the internal primitive `health.checked` (service principal `health_monitor`), which
   commits the verdict. `health.status` is read-only.
2. **Port + adapters, pure verdict.** `HealthCheckerPort.preflight(PreflightRequest) ->
   PreflightReport` returns static-check items (`pass`/`warn`/`fail`), an optional probe outcome,
   and missing capabilities. The verdict is computed in the domain (`classify_preflight`): any
   `fail` or an unanswered probe → `unhealthy`; any `warn` or missing capability → `degraded`;
   else `healthy`. Adapters: `health_fake` (scriptable fixtures) and `health_local` (real static
   checks + probe through `SessionPort.send(wait_until_idle, timeout_s)`). A harness without a
   checker gets `degraded` with item `no_health_checker` — absence of evidence is not failure.
3. **Verdict cache.** In-memory in `HealthMonitor` (daemon lifetime), keyed by
   `sha256(harness, checker cache identity (harness version + directory fingerprint), model,
   effort, options)`, TTL default 3600 s on the bus clock. A version or directory change changes
   the key, which invalidates it. Every check still commits `health.checked` in the run with
   `cached: true|false`, so the run record is complete and replayable. Cross-restart persistence is
   deferred (re-probing after a restart is cheap and safe).
4. **Budget.** `health.checked` carries `cost_usd` (0 when cached). The budget projection adds it
   to `used_cost_usd` and counts `health_probes`.
5. **Gating is event-driven in the Control plane.** With preflight enabled (daemon has health
   checkers, or `require_preflight=True`), `ObjectiveManager.apply_approved_config` configures
   topology/evaluators/decision, then dispatches one `health.check` per agent spec instead of
   spawning. On each `health.checked` it advances that agent: `unhealthy` → next entry of the
   spec's optional `fallbacks: [{harness, model, effort?}]`, re-checked. When every agent has a
   decision: all resolved → spawn the chosen pairings and switch interaction; any agent with no
   healthy/degraded candidate → `escalate(severity=critical)` + `run.pause`, and no spawn or
   interaction switch happens.
6. **Defense in depth.** `agent.spawn` rejects with `unhealthy_pairing` if the run's latest
   verdict for that `(harness, model, working_dir)` is `unhealthy`. With `require_preflight` it
   rejects `preflight_required` when no verdict exists. `agent.spawned` records
   `health_check_id`/`health_verdict` next to the resolved launch settings.
7. **Projection.** A new rebuildable `health` projection holds preflight requests/results, the
   latest check per pairing, and (M6-T3) runtime agent health.

## Consequences

- Default runs without health checkers behave exactly as before; preflight is opt-in per daemon.
- The gate state in `ObjectiveManager` is in-memory: crash recovery (M6-T5) must rebuild it from
  `health.check.requested` / `health.checked` events or re-issue pending checks.
- Replacement spawns (`pairing.replace`, M6-T4) reuse the same checks and fallback order.
