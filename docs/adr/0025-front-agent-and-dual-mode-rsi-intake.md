# ADR 0025 — Live Dual-Mode RSI Intake and `hc`-Hosted Front Agent (`swarmh-front-mcp`)

- **Status:** Accepted
- **Date:** 2026-12-23
- **Scope:** Milestone M13 (`core/planes/control/objective_manager`, `core/kernel/authority`, `sdk/{run_config,client}`, `adapters/{harness_agy,surface}`, `assets/packs/front_concierge`, `core/daemon/{front,serve}`, `clients/{operator,cli,web}`)

## Context

In M10–M12, Swarm Harness gained a cross-repo global learning ledger (`~/.local/share/swarmh/ledger.db`) and a bench-gated promotion mechanism, but two practical gaps remained on the live run-launch path:

1. **RSI intake advice was inert by default:** `rsi.advice.recorded` was only emitted if a caller explicitly entered D6 intake (`start_intake`), and `swarmh start` / `run.plan` always fell back to static defaults without consulting promoted defaults from the global ledger or showing the user where each planned field came from.
2. **Operators lacked a first-class interactive concierge:** while `OperatorMcpServer` existed as a preview-and-confirm stdio bridge, there was no managed daemon lifecycle to host a conversational Front Agent inside `hc`, no bundled Front Agent protocol/guidance pack, no automatic provider-limit fallback, and no Web Cockpit drawer or CLI `swarmh front` entry point.

At the same time, introducing a conversational Front Agent must **never** weaken the Authority Firewall: a Front Agent runs strictly as `ActorKind.OPERATOR` (`operator.token`) and must never bypass user dimension locks, unlock locked dimensions, mutate user-only daemon configuration, or silently execute mutations without a preview/confirm cycle.

## Decision

### 1. Automatic `rsi.advice.recorded` on `run.create` and Mode A Fast Default (`--intake fast|agent|off`)

- `ObjectiveManager` subscribes post-commit to `run.created` and automatically records `rsi.advice.recorded` (idempotently, so explicit `start_intake` never duplicates it) whenever an `IntakeAdvisorPort` is wired and `metadata.rsi` is not `false`.
- `ControlGateway` exposes read-only `intake.advise` (mirrored on `SwarmClient.intake_advise`) to preview ledger advice for any `(aim, working_dir, run_id)` before creating a run.
- `sdk/run_config.py` (`resolve_start_config` / `plan_start`), `LocalSwarmd._plan_run`, `swarmh start --intake fast|agent|off` (default `fast`), and the Web Cockpit's *New Run* preview track explicit user overrides separately from defaults:
  - **`fast` (default, Mode A):** zero extra LLM latency. Promoted defaults (`mode == "default"`) or exploration canaries are applied **only** to fields not explicitly supplied via CLI flags or `swarm.yaml`/`swarm.json`. Explicit user values always win (`[user]`). Evaluator-requiring decision protocols (e.g. `truth_wins`, `best_of_n`) are never auto-adopted when no decision evaluator is configured. Adopted advice IDs are attached to `config.propose(rsi_adoptions=...)`, and every planned field carries source attribution (`user`, `rsi:default`, `rsi:canary`, `fallback`).
  - **`agent` (Mode B):** hands the run setup to the `hc`-hosted Front Agent (`front.ensure` + `front.send`) for interactive scoping and preview-first launch.
  - **`off`:** disables RSI default adoption and tags `run.create` with `metadata.rsi = false`.

### 2. `AgyHarnessDriver` Effort-Aware Neon Model Resolution

- Live verification against `agy models` confirmed distinct Neon model IDs (`gemini-4-neon-low`, `gemini-4-neon-medium`, `gemini-4-neon-high`, `gemini-4-neon-xhigh`) alongside `--effort`.
- `AgyHarnessDriver` exposes all four Neon models in its `HarnessCapabilityDescriptor` and maps `model="neon"` according to requested effort (`low` → `gemini-4-neon-low`, `medium` → `gemini-4-neon-medium`, `high`/unset → `gemini-4-neon-high`, `xhigh`/`max` → `gemini-4-neon-xhigh`), passing both `--model <resolved>` and `--effort <effort>`. `model="default"` continues to resolve to `gemini-4-neon-high` for backwards compatibility.

### 3. `hc`-Hosted Front Agent (`FrontAgentService`) & Automatic Fallback

- `src/swarmh/core/daemon/front.py` (`FrontAgentService`) manages one operator-scoped Front Agent session via `SessionPort` (`hc` in production, `FakeSessionAdapter` in tests), isolated strictly inside `<state_dir>/front/surface/` (`0700`) and cleaned up on `front.stop` / daemon close:
  - **Primary pairing:** `agy` / `neon` (`gemini-4-neon-medium`) at `medium` effort.
  - **Fallback pairing:** `opencode` / `openrouter/~deepseek/deepseek-flash-latest`.
  - **Automatic fallback triggers:** `agy` driver unavailable, preflight verdict `UNHEALTHY`, spawn failure, or provider limit (`QUOTA_EXHAUSTED`, `RATE_LIMIT`, `MODEL_UNAVAILABLE`, `429`) during `front.send`.
- `LocalSwarmd` exposes `front.ensure` (user-only), `front.status`, `front.send` (user-only), `front.read`, and `front.stop` (user-only) as gateway extensions, mirrored on `SwarmClient`.
- CLI adds `swarmh front [--harness H] [--model M] [--effort E] [--run RUN] [--send TEXT] [--attach] [--status] [--stop]`, delegating interactive `--attach` to `clients/launcher.py:run_attached(["hc", "attach", session_id])`.
- Web Cockpit adds a CSP-clean slide-over **Front Agent** chat drawer (`index.html`, `style.css`, `app.js`) constructed purely via DOM builders (zero `innerHTML`, zero inline scripts/styles/handlers).

### 4. Upgraded `swarmh-front-mcp`, Bundled `front_concierge` Pack, and Hardened Authority Firewall

- `pyproject.toml` publishes the `swarmh-front-mcp` console script pointing to `swarmh.clients.operator.mcp_server:main`, backed by the bundled `src/swarmh/assets/packs/front_concierge/` pack (`pack.yaml` + `guidance/front_concierge.md`).
- `OperatorMcpServer` (`serverInfo.name = "swarmh-front-mcp"`) adds read-only concierge and monitoring tools (`ledger_advise`, `ledger_query`, `run_plan`, `run_create_preview`, `runs_list`, `run_snapshot`, `run_events_tail`, `scoreboard_status`, `approvals_list`) alongside preview-only registry primitives, `operator_request`, and `confirm_preview`.
- **Authority Firewall hardening (`core/kernel/authority.py`):** `FrontAgentService` binds strictly `operator.token` (`SWARMH_AUTH_FILE=operator.token`, never `user.token`). In addition to existing dimension-lock enforcement, `AuthorityGuard` now explicitly rejects `lock.clear` by any non-user actor whenever the target dimension is currently locked (`error_code="dimension_locked"`), closing any two-step unlock-then-mutate bypass.

## Consequences

- Every run created with RSI enabled records `rsi.advice.recorded` automatically and adopts bench-promoted defaults on un-overridden fields with clear per-field source attribution in CLI and Web Cockpit.
- Users can launch or attach to a conversational Front Agent (`swarmh front` / `swarmh start --intake agent` / Web Cockpit drawer) that automatically degrades from `agy` Neon Medium to `opencode` DeepSeek Flash when unavailable or rate-limited.
- The Front Agent has zero privileged paths: every mutation goes through `command.validate` + `confirm_preview` + `CommandBus` under `ActorKind.OPERATOR`, cannot clear user locks, cannot bypass `operator_denied_primitives`, and cannot invoke user-only daemon extensions (`ledger.rebuild`, `telemetry.{configure,flush}`, `front.{ensure,stop}`).
- Hexagonal boundaries remain intact: `core/daemon/front.py` never imports `clients/*`, `clients/operator/*` imports only `swarmh.sdk` + client helpers, and zero third-party dependencies were added.
