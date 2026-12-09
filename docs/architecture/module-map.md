# Module Map

This document explains how the codebase realizes the hexagonal, event-sourced
architecture defined in [arch_summary.md](../../arch_summary.md) (§5 and §15).

## Package layout (`src/swarm_harness/`)

| Architecture block (§5 / §15) | Package path | Allowed internal imports | Responsibility |
| --- | --- | --- | --- |
| Domain vocabulary & ports | `swarm_harness.core.domain` | *(none)* | Primitives, `Envelope`, `Event`, `Effect`, `Actor`, typed IDs, driven `Port` protocols, `PluginInterface`. Pure Python 3.11+ stdlib only. |
| Run kernel | `swarm_harness.core.kernel` | `core.domain` | Command bus, authority guard, resource governor (`governor.py`, the `BudgetHook` the guard consults; kernel-resident because the bus calls it, ADR 0012), append-only event log, projections, scheduler, plugin registry. |
| Execution plane | `swarm_harness.core.planes.execution` | `core.kernel`, `core.domain` | Agent manager, health monitor (preflight), staleness monitor (runtime), limit watcher, topology service, message router, interaction engine, shared state, workspace manager (`workspace_manager.py`, M7: run git forest, `tree.*`/`workspace.*` handlers, cwd rebind — see [workspace-and-git-forest.md](workspace-and-git-forest.md)). |
| Control plane | `swarm_harness.core.planes.control` | `core.kernel`, `core.domain` | Objective manager, control policy engine, decision engine, lifecycle/termination. Recovery and limit fallback ladders are pure policy-plugin components (`plugins/policy/recovery.py`, `limits.py`). |
| Evaluation plane | `swarm_harness.core.planes.evaluation` | `core.kernel`, `core.domain` | Evaluation gateway, artifact evaluators, process diagnostics. |
| Learning & history | `swarm_harness.core.learning` | `core.domain` | Run registry (`registry.py`: events → ledger rows), exports, trajectory distiller (priors, lessons, competence), intake retrieval with exploration floor, bench model. Read-only on run state (arch guard). See [learning-and-rsi.md](learning-and-rsi.md). |
| Control API gateway | `swarm_harness.core.api` | `core.kernel`, `core.domain`, `sdk` (codec) | `ControlGateway` (framed JSON-RPC 2.0 methods, token-bound actor, subscriptions), `McpMapping`. See [control-api.md](control-api.md). |
| Client SDK | `swarm_harness.sdk` | *(nothing internal)* | Wire codec, WebSocket codec + transport (M11), `SwarmClient`, generated `registry_surface.json`, and `run_config.py` (the `swarm start` launch resolver: defaults, `swarm.yaml`/`swarm.json` parsing without a YAML dependency, agent prompts; used by the CLI and, through the daemon's `run.plan`, by the web cockpit). The only package clients depend on. |
| Composition root | `swarm_harness.core.daemon` | any internal package | Wires concrete adapters and discovered plugins into domain ports; `recovery.py` (`RunRecovery`, M6-T5) restores in-memory runtime of active runs on boot and ends runs with no surviving agent session; `serve.py` (`LocalSwarmd`) is the real `swarmd` and registers the read-only `run.plan` gateway method; `learning.py` (`LearningService`, M10) ingests finished runs into the ledger and serves `ledger.*`; `bench.py` is the `swarm bench` runner. Never imported by any other package. |
| Dimension plugins | `swarm_harness.plugins.*` | `core.domain` | `topology`, `interaction`, `decision`, `evaluator`, `diagnostic`, `health`, `policy`. Reactive, side-effect-free (`Effects` only). |
| Driven adapters | `swarm_harness.adapters.*` | `core.domain` | Independent leaves implementing domain ports: `session_hc`, `session_fake`, `harness_{claude,codex,opencode,pi,agy}`, `harness_fake` (deterministic driver for any harness id), `health_fake`, `health_local` (preflight checkers, see [health-limits-recovery.md](health-limits-recovery.md)), `storage_memory`, `storage_sqlite` (both also hold a `LedgerPort` adapter, M10), `export_tabular` (CSV/Parquet ledger exports, M10), `workspace_git` (git worktrees + shadow repo), `workspace_fake` (in-memory forest double, M7), `evaluator_{fake,shell,llm}`, `evaluator_document` (document-rules constraint evaluator, M6-T6), `control_socket` (Unix socket, M8), `control_websocket` (loopback WebSocket + static web cockpit, M11, [ADR 0021](../adr/0021-loopback-web-endpoint-and-web-cockpit.md)). |
| Run presets | `swarm_harness.presets` | *(none; stdlib only)* | Committed run configs as pure data (`swarm_debate.json` = prototype parity, see [prototype-parity.md](prototype-parity.md)) and `swarm bench` suites (`bench_*.json`, M10). |
| Stateless clients | `swarm_harness.clients.*` | `sdk` only | `cli`, `tui`, `operator` (M8), `web` (M11, static SPA only), `agent_tool` (stub). Must not import `core`, `plugins`, `adapters`, `sqlite3`, `yaml`; only `clients/launcher.py` starts processes. |

## Enforced architectural boundaries

All dependency rules above are executable and enforced on every commit and CI run via:

1. **Import-graph contracts** in [.importlinter](../../.importlinter) (17 contracts checked by `lint-imports`):
   - `domain` imports nothing internal and no DB/HTTP/UI/process/socket/lock tech libraries.
   - `kernel` imports only `domain`.
   - `planes` import only `kernel` and `domain`, and the three planes (`execution`, `control`, `evaluation`) are mutually independent.
   - `plugins`, `adapters`, and `learning` import only `domain` (the control plane reaches the learning layer only through the domain `IntakeAdvisorPort`, wired by the daemon); concrete adapters are mutually independent leaves; dimension plugin packages (`topology`, `interaction`, `decision`, `evaluator`, `diagnostic`, `health`, `policy`) are mutually independent.
   - `api` imports only `kernel`, `domain` and the `sdk` wire codec.
   - `clients` import none of `core`, `plugins`, or `adapters`; the composition root imports no client (it only serves `clients/web/static` as files).
   - Nothing imports `core.daemon`.
2. **AST + negative architecture tests** in [tests/arch/test_architecture_guards.py](../../tests/arch/test_architecture_guards.py):
   - Verifies `core/domain` never imports forbidden external/stdlib packages (including uninstalled ones like `hc`, `httpx`, `textual`, `sqlalchemy`).
   - `core/learning` never calls an event-store or bus write (`test_learning_never_writes_run_state`, M10): the ledger is derived data.
   - Enforces port completeness: `sqlite3` lives only in `adapters/storage_sqlite`, `subprocess`/`pty`/`fcntl`/`webbrowser` live only in `adapters/` (and `clients/launcher.py`), and only `adapters/session_hc` (and `core/daemon`) imports `session_hc`.
   - Programmatically injects deliberate violations into isolated copies of the repository and verifies `lint-imports` fails on the expected contract.

## Driven ports (`core/domain/ports.py` & `plugins.py`)

| Port | Purpose |
| --- | --- |
| `Clock` | Deterministic time source (`now`, `monotonic`) for schedulers and the `StalenessMonitor` (`core/planes/execution/staleness_monitor.py`, M6-T3). |
| `SessionPort` | Agent terminal lifecycle (`spawn`, `send`, `interrupt`, `stop`, `read`, `status`, `list_sessions`, `subscribe`, `capability_descriptor`). |
| `HarnessDriverPort` | Harness-specific capability descriptor, command/settings resolution (`resolve_launch`), and advisory-locked trust lease lifecycle (`setup_trust`, `teardown_trust`, `reconcile_trust`). |
| `EvaluatorPort` | Independent artifact/process evaluation (`evaluate(EvaluationRequest) -> EvaluationResult`). |
| `StoragePort` | Append-only event persistence, atomic `CommitBatch` transactions, rebuildable projections, pending-effect outbox, durable command outcomes, and artifact blobs. |
| `ReconciliationProbe` / `EffectDispatcher` | Startup external-target inspection and strictly post-commit side-effect execution. |
| `WorkspacePort` | Run git forest (M7, ADR 0015): `init_run` at `base_sha`, `create`, `branch`, `checkout`, `snapshot`, `merge` (conflicts reported, head unchanged), `diff`, `promote`, `list_trees`, `resolve`, `read_file`, `bind_view` (stable per-agent cwd), `bundle`/`restore` (`repo.bundle`). |
| `LedgerPort` / `IntakeAdvisorPort` / `TableWriterPort` | Run-history ledger (`ledger.db`), intake advice from it, and tabular export writers (M10, ADR 0020). |
| `PluginInterface` | Side-effect-free dimension plugin contract (`on_activate`, `on_event`, `on_deactivate -> Effects`). |
