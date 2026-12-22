# ADR 0024 — Global XDG Learning Home, Ledger v2 (5D Schema), and Switchable Zero-Dep Neon Telemetry

- **Status:** Accepted
- **Date:** 2026-12-22
- **Scope:** Milestone M12 (`sdk/paths`, `core/domain/{user_config,environment,telemetry,ledger}`, `adapters/{user_config,storage_sqlite,storage_memory,telemetry_neon,harness_*}`, `core/api/{gateway,mcp}`, `core/learning/{registry,distiller}`, `core/daemon/{serve,telemetry}`, `clients/cli`)

## Context

In `v0.1.0` (M10, ADR 0020), `swarmhd` stored `ledger.db` inside the project-local `--state-dir` (`./.swarmh/ledger.db`). That tied cross-run learning to a single repository: priors, lessons, competence tables, and bench promotions earned in Repo A were invisible to Repo B.

Furthermore, preparing for closed-loop multi-objective Recursive Self-Improvement (M13–M18) requires:

1. **Global cross-repo learning state** separated from project-local run state (`swarmhd.sock`, tokens, `store/`, git worktrees).
2. **A 5D analytical ledger schema (v2)** capturing efficiency (including MCP tool calls), stability (stalls and escalations), safety invariants (protected-path violations, authority breaches, budget breaches), role/effort-stratified competence, environment fingerprints, and durable tables for RSI genomes, proposals, meta-verdicts, stage transitions, and telemetry sync cursors—with **lossless automatic migration** from v1 ledgers.
3. **Optional, switchable cloud telemetry replication** to Neon Serverless Postgres so operators can aggregate traces and RSI verdicts across machines without adding any third-party database driver or HTTP client to `pyproject.toml`, and with a hard **zero-network guarantee** when disabled.

## Decision

### 1. Project-local state vs. global XDG learning and config homes

- `swarmh.sdk.paths` (pure stdlib, zero internal imports) resolves three distinct locations:
  - **Local state (`--state-dir` → `$SWARMH_STATE_DIR` → `./.swarmh`):** `swarmhd.sock`, `web.json`, `tokens/`, `store/` (`events.jsonl` + local SQLite), `workspaces/`, and per-agent surfaces.
  - **Global learning home (`--learning-home` → `$SWARMH_LEARNING_HOME` → `$XDG_DATA_HOME/swarmh` → `~/.local/share/swarmh`):** `ledger.db`, `genomes/`, `bundles/`, and `suites/{anchors,holdouts}/`.
  - **User config (`$SWARMH_CONFIG_PATH` → `$SWARMH_CONFIG_HOME/config.json` → `$XDG_CONFIG_HOME/swarmh/config.json` → `~/.config/swarmh/config.json`):** non-secret user preferences (`UserConfig`, `NeonConfig`).
- `LocalSwarmd` opens `SqliteLedgerAdapter(paths.ledger)` in the global learning home while keeping run logs and git worktrees inside `state_dir`.
- `swarmh bench --promote` defaults to promoting into `<learning_home>/ledger.db`.
- All user-config file writes live in the independent leaf adapter `swarmh.adapters.user_config` (`JsonUserConfigAdapter`, mode `0600`, atomic temp-file + `os.replace`) behind domain port `UserConfigPort`.

### 2. Ledger v2 (5D schema) and lossless `v1 -> v2` migration

- `LEDGER_SCHEMA_VERSION` is bumped from `1` to `2`, pinned by `tests/contract/golden/ledger_schema_v2.json` while retaining `ledger_schema_v1.json` as the migration fixture.
- **Extended existing tables:**
  - `runs` adds `working_dir`, `genome_id`, `environment_fingerprint`, `total_tool_calls`, `stall_count`, `escalation_count`, `protected_path_violations`, `authority_breaches`, and `budget_breaches`.
  - `agent_pairings` adds `role` and `tool_calls`.
  - `competence` adds `effort_tier` and expands its primary key to `(task_category, harness_id, model_id, effort_tier)`.
- **Five new v2 tables:** `rsi_genomes`, `rsi_proposals`, `rsi_meta_verdicts`, `rsi_stage_transitions`, and `telemetry_sync_cursors`.
- Opening a `PRAGMA user_version = 1` SQLite database in `SqliteLedgerAdapter` executes a transactional lossless migration (`ALTER TABLE` for new columns with safe defaults, table rebuild for `competence` setting `effort_tier = 'default'`, creation of the 5 new tables and indexes, and `PRAGMA user_version = 2`).
- `InMemoryLedgerAdapter` implements all v2 tables and methods with 100% row-for-row parity verified by `tests/contract/test_ledger_contract.py`.

### 3. Real harness version probing, environment fingerprinting, and MCP tool-call metering

- `swarmh.core.domain.environment` provides pure `parse_version_output`, `major_minor_version`, `EnvironmentFingerprint`, and `compute_environment_fingerprint`.
- All five real harness drivers (`codex`, `claude`, `agy`, `opencode`, `pi`) parse `<binary> --version` through `parse_version_output` (3s timeout, warning-tolerant), so installed binaries record concrete versions and deterministic `env:<sha256[:16]>` fingerprints.
- `primitives.yaml` adds optional `tool_calls` and `turns` parameters to internal `agent.usage`.
- `ControlGateway` + `McpMapping` meter every non-replayed `SWARM_AGENT` MCP tool invocation (including `run_snapshot` and explicit `swarmh_brief` calls, excluding `initialize`) via internal `agent.usage` signals (`tool_calls=1, turns=0`), which fold into `BudgetProjection`, `PairingRow.tool_calls`, and `RunRow.total_tool_calls` without inflating `turns`.

### 4. Switchable zero-dependency Neon Serverless HTTPS `/sql` sync

- `swarmh.core.domain.telemetry` defines `TraceSinkPort`, `RunTelemetrySummary`, `TelemetryStatus`, `TelemetryFlushResult`, `TraceSinkError`, and pure regex-based `redact_database_url` / `redact_secrets`.
- `swarmh.adapters.telemetry_neon` is a standalone independent leaf adapter using **Python stdlib only** (`urllib.request`, `urllib.parse`, `urllib.error`, `ssl`, `json`) — `pyproject.toml` runtime dependencies remain strictly `["pyyaml==6.0.4"]`.
- `NeonTraceSinkAdapter` posts parameterized `$1..$N` queries and atomic `RepeatableRead` batches to `https://<host>/sql` with `Neon-Connection-String` (strictly refusing non-HTTPS unless `allow_insecure_local=True` on loopback for unit/integration tests) into `swarmh_instances`, `swarmh_runs`, `swarmh_events`, `swarmh_rsi_genomes`, and `swarmh_rsi_verdicts`.
- `TelemetrySyncService` (`core/daemon/telemetry.py`) runs strictly post-commit using durable `telemetry_sync_cursors` rows and exponential backoff:
  - **Disabled by default** (`neon.enabled = false`). When off, no worker runs, no sink is constructed, and zero outbound network calls are attempted.
  - Controlled via `swarmh telemetry status | enable | disable | flush`, `swarmhd --neon-sync on|off`, `$SWARMH_NEON_SYNC`, and `telemetry.{status,configure,flush}` gateway extensions (`configure` and `flush` are `user_only=True`).
  - `SWARMH_NEON_DATABASE_URL` is read strictly from process environment, never persisted to `config.json` or `ledger.db`, and redacted from all error strings and status payloads.

## Consequences

- Cross-repo runs immediately share a single global learning home while keeping per-project sockets, tokens, event stores, and git worktrees completely isolated.
- Existing v1 ledgers upgrade seamlessly in place with zero data loss.
- Operators gain full 5D run telemetry and optional zero-dependency Neon cloud sync with zero impact on offline/local execution when toggled off.
- All hexagonal leaf-independence contracts (`.importlinter`), AST filesystem-write guards, and zero-bloat dependency guards remain enforced automatically.
