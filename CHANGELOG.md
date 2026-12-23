# Changelog

All notable changes to Swarm Harness. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/) (0.x: the wire protocol and primitive registry
are versioned separately and may still change between minor versions).

## [0.1.0] — unreleased

First public release. Full notes: [docs/releases/v0.1.0.md](docs/releases/v0.1.0.md).

### Added
- Hexagonal, event-sourced core (`swarmhd`) with a single command bus, primitive registry,
  authority model, and approval gates.
- `hc` framed JSON-RPC session adapter with turn-gated send coalescing, nested `status`
  event decoding, real harness drivers (`claude`, `codex`, `opencode`, `pi`, `agy`), and a
  deterministic fake adapter.
- Unified agent MCP surface: authority-projected `swarmh-mcp` stdio bridge with automatic
  reconnection and idempotent retries, pulled `swarmh_brief` / `agent.brief`, data-driven
  tool packs (`pack.yaml` / `swarmh pack`), 3-slot `SurfaceRenderer`, and
  `swarmh doctor --surface`.
- Execution, control, and evaluation planes: 9 topologies, workspace-aware interaction
  protocols, decision protocols with a truth-wins firewall, adaptive `rule_table` / `static`
  / `hybrid` control policies, and out-of-band process diagnostics.
- Standalone deterministic verifier (`eval:deterministic`): pure I/O-free check engine
  (`file`, `json`, `csv`, `markdown`, `text`, `script.run`), snapshot-pinned clean-room
  execution, mid-run checkpoints with progress/delta scoreboards, and authoritative decision
  gating.
- Health preflight, runtime staleness monitor, provider-limit fallback ladder, and crash
  recovery.
- Git multi-tree workspace model (`workspace.*` / `tree.*`) and counterfactual run forks.
- Three sibling clients over one JSON-RPC API: `swarmh` CLI, cockpit TUI (`swarmh tui`),
  and loopback web cockpit (`swarmh web`) with run tabs, launch form, verifier presets,
  replay scrubber, and resilient auto-reconnect.
- Run ledger, evidence-gated RSI, and reproducible benchmarking (`swarmh bench`).
- Global XDG learning home (`sdk/paths.py`, `--learning-home` / `$SWARMH_LEARNING_HOME` /
  `$XDG_DATA_HOME/swarmh`) and atomic user config (`adapters/user_config`,
  `~/.config/swarmh/config.json`) keeping cross-repo `ledger.db` separate from project-local
  `.swarmh/` run state (M12, ADR 0024).
- Ledger v2 5D schema (`LEDGER_SCHEMA_VERSION = 2`) with automatic lossless `v1 -> v2`
  SQLite migration, effort-stratified competence, 5D safety/stall/escalation/tool-call
  counters, real harness version probing + `EnvironmentFingerprint`, MCP tool-call metering
  via `agent.usage`, and tables for RSI genomes, proposals, meta-verdicts, stage transitions,
  and telemetry sync cursors (M12).
- Switchable zero-dependency Neon Serverless HTTPS `/sql` trace/ledger sync
  (`adapters/telemetry_neon`, `core/daemon/telemetry.py`, `telemetry.{status,configure,flush}`,
  `swarmh telemetry status|enable|disable|flush`, `swarmhd --neon-sync on|off`) with durable
  outbox cursor replay, password redaction, and a hard zero-network guarantee when disabled
  (M12, ADR 0024).
- Live dual-mode RSI intake (`--intake fast|agent|off`, default `fast`): automatic
  `rsi.advice.recorded` on `run.create` (unless `metadata.rsi=false`), read-only
  `intake.advise`, Mode-A promoted-default adoption strictly on unset fields with per-field
  source attribution (`[user]`, `[rsi:default]`, `[rsi:canary]`, `[fallback]`) in `swarmh start`
  and the Web Cockpit *New Run* preview (M13, ADR 0025).
- `hc`-hosted Front Agent (`core/daemon/front.py`, `front.{ensure,status,send,read,stop}`,
  `swarmh front`, Web Cockpit slide-over **Front Agent** chat drawer) running `agy` Neon
  Medium by default with automatic fallback to `opencode`
  `openrouter/~deepseek/deepseek-flash-latest` on preflight/spawn failure or provider limits,
  using the bundled `front_concierge` pack and `swarmh-front-mcp` operator stdio MCP server
  (M13, ADR 0025).
- Content-addressed 6-layer `SwarmGenome` domain contract (`core/domain/genome.py`,
  `genome:builtin_default_v1`) with full runtime materialization across all 6 layers: Layer 1
  context-conditioned transitions (`compile_genome_transition_rules`), Layer 2
  `workspace_mode: "isolated_forest"` auto-init/isolate + multi-slot roster, Layer 3 per-run
  `run_id`-isolated `diagnostic_configs` in `DiagnosticEngine`, Layer 4 `brief_overrides`,
  `nudge_template`, `pack_ids`, and strictly subtractive `tool_denylist` in `McpMapping`,
  Layer 5 multi-signal deterministic taxonomy scoring (`score_task_categories`), and Layer 6
  pure `EarlyPruningPolicy` (`plugins/policy/pruning.py`) (M14, ADR 0026).
- Option-B sandboxed pure Python plugin overlays (`core/domain/genome_ast.py`,
  `core/learning/genome_ast.py`, leaf adapter `adapters/genome_store/`): static AST whitelist
  (forbidding non-whitelisted imports, dunder attribute escapes, unsafe builtins, AST bombs,
  and `PluginKind.EVALUATOR`), SHA-256 tamper detection, and isolated networkless `RLIMIT`
  subprocess certification running 2-pass `PluginConformanceKit` + `assert_plugin_effects_pure`
  before loading certified overlays into `PluginRegistry` (M14, ADR 0026).
- Landmark deduplicated git auto-snapshots (`WorkspaceManager` on `phase.ended`,
  `diagnostic.raised`, `decision.completed(accepted=false)`, `escalation.raised`,
  `run.terminated`) with 0 ms HEAD-digest dedup and XDG bundle archiving
  (`adapters/workspace_git/archive.py` -> `$SWARMH_LEARNING_HOME/bundles/<run_id>/`) plus
  transparent XDG bundle fallback during `ForkService` restoration (M15).
- 3-tier Frozen Meta-Verifier (`core/learning/meta_bench.py`, `core/daemon/bench.py`): Tier 1
  historical forks (`run_fork_bench`), Tier 2 shipped `anchors_core_v1` (5 self-contained git
  tasks with SHA-256-pinned `eval/` scripts under `protected_paths`), Tier 3 quarantined holdouts
  with strict wire-level redaction for `swarm_agent` and `operator` actors (`rsi.portfolio`,
  `ledger.query`, `runs.*`/`events.*`), and `swarmh bench --session fake|hc` real execution (M15).
- 5D Pareto comparator and deterministic paired bootstrap gate (`core/learning/pareto.py`):
  strict-order safety zero-violation veto (`REJECTED_SAFETY`), per-category non-regression floor
  (`REJECTED_CATEGORY_REGRESSION`), tail-stability floor (`REJECTED_TAIL_STABILITY`), and
  seeded 2,000-resample paired bootstrap CI (`alpha = 0.05`) supporting quality-push
  (`ACCEPTED_QUALITY`) and efficiency/latency-push (`ACCEPTED_EFFICIENCY`) wins (M16, ADR 0026).
- 4-stage genome promotion state machine, negative memory, and canary routing
  (`core/learning/lifecycle.py`, `core/learning/retrieval.py`): strict
  `hypothesis -> fork_anchor_verified -> canary -> promoted_default` transitions with automatic
  superseding/rollback, `rsi_meta_verdicts` negative memory recording failing tiers/dimensions,
  and deterministic `canary_rate` / `exploration_rate` / `promoted_default` routing via
  `PriorRetriever.route_genome` (M16, ADR 0026).
- Automatic environment version and live performance drift expiration (`core/learning/drift.py`,
  `core/daemon/{learning,serve}.py`): `LocalSwarmd` auto-demotes `promoted_default -> canary`
  on harness `major.minor` or model drift at boot and `run.plan`, and `LearningService.ingest`
  auto-rolls back `promoted_default -> rolled_back` (restoring the previous clean `superseded`
  default) on rolling-window live safety violations, pass-rate drops, stall spikes, or cost
  blowouts (M16, ADR 0026).
- Read-only `rsi_proposer` MCP pack (`assets/packs/rsi_proposer/`,
  `clients/agent_tool/rsi_mcp.py`, `swarmh-mcp --rsi-proposer`,
  `core/learning/proposer_analysis.py`): exposes `rsi_failure_clusters`, `rsi_memory_lookup`,
  and `rsi_validate_genome` with strict server-side holdout quarantine redaction and zero
  stage-promotion authority (M17).
- Meta-Swarm Proposer ("Step 2"), independent Frozen `MetaVerifier`, and closed-loop
  `swarmh rsi` CLI (`core/daemon/proposer.py`, `core/daemon/meta_verifier.py`,
  `swarmh rsi propose|verify|cycle|status|genomes|verdicts|rollback`): runs bounded
  `rsi_proposer` meta-runs with hash deduplication and AST/subprocess certification (strictly
  Producer ≠ Evaluator, registering only at `stage="hypothesis"`), verifies across Tiers 1–3
  with 5D Pareto gating and live canary promotion, and replicates verdicts to Neon when enabled
  (M17, ADR 0026).
- Web Cockpit **RSI Frontier & Genomes** view (`clients/web/static/{index.html,app.js}`,
  `rsi.{status,genomes,verdicts,frontier,rollback}`): CSP-clean view displaying active
  `Promoted Default` / `Canary` genomes per category with environment stamps and rollback
  action, 5D Pareto frontier table, registered genomes, and negative-memory verdict history
  (M17).
- Interactive Architecture Explorer RSI parity (`docs/guides/swarm-explorer.html#architecture`)
  with `RSI-evolvable` / `Frozen` / `Outside RSI` badges and up-to-date M12–M18 module & test
  maps, enforced by executable documentation drift guard
  `tests/arch/test_explorer_doc_paths_exist.py`, plus expanded fresh-venv wheel smoke testing
  across `swarmh`, `swarmhd`, `swarmh-mcp`, `swarmh-front-mcp`, `swarmh telemetry status`,
  `swarmh rsi cycle --session fake`, and Mode-A `swarmh start --intake fast` (M18).
- Packaging: wheel + sdist with web cockpit and bundled packs as package data, install smoke
  test, Linux + macOS CI, and signed GitHub release workflow.

### Changed
- `swarmh bench --promote` now records promotions into `<learning-home>/ledger.db` by default
  instead of `<state-dir>/ledger.db`.
- Launch configuration resolution lives in `sdk/run_config.py` (re-exported by
  `clients/cli/config.py`) and is exposed read-only via `run.plan`.
- After a daemon restart, `swarmhd` terminates (outcome `aborted`) runs none of whose agent
  sessions survived (`run.abandon`), instead of leaving them `running`.
- `AgyHarnessDriver` resolves `model="neon"` according to requested effort tier
  (`gemini-4-neon-{low,medium,high,xhigh}`) alongside `--effort`.
- `AuthorityGuard` now rejects `lock.clear` by non-user actors whenever the target dimension
  is locked (`dimension_locked`), preventing non-user lock-clearing bypasses.
- `swarmh-mcp` hides `tree_*` and workspace-requiring `workspace_*` tools on runs without an
  initialized git-forest workspace.

[0.1.0]: https://github.com/alberthupa/swarm_harness/releases/tag/v0.1.0
