# Health, limits and recovery (M6)

How the code implements arch_summary.md §10.2 (health), §11.1.1 (limits) and §8.5/§11.4
(durability). Decisions: ADR 0010 (preflight), and later M6 ADRs.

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
