# Full RSI, Global Learning Home, Neon Telemetry & Front Agent — Master Implementation & Handoff Plan

- **Status:** Approved & Locked for Multi-Session Execution (Milestones M12–M18)
- **Baseline:** `v0.1.0` (`main` @ `1205743`) — M10 (`ADR 0020`), M11 (`ADR 0021`), Real Runtime (`ADR 0022`), Deterministic Verifier (`ADR 0023`)
- **Target Parity:** Full realization of the **RSI** and **System Architecture** specification (`docs/guides/swarm-explorer.html#architecture` and website `panel-rsi`) with **zero architecture drift**, **zero third-party dependency bloat**, and **zero dummy/stub code**.

---

## 0. Cold-Start Session Handoff Protocol & Progress Tracker

> **READ THIS FIRST IF YOU ARE A NEW AGENT SESSION POINTED AT THIS FILE:**
> This document is the single authoritative handoff spec across sessions. Every design decision below is **locked**. Do not invent shortcuts, stub adapters, skip tests, or defer documentation updates.

### 0.1 Milestone Status Tracker (Update at the End of Every Milestone)

| Milestone | Branch Name | Status | Key Deliverables | Docs Updated | Final Commit SHA |
| --- | --- | --- | --- | --- | --- |
| **M12** | `feat/m12-xdg-ledger-neon` | `[x] done` | Global XDG learning home + local `.swarmh`; Ledger v2 (5D schema + v1→v2 migration); real harness version probing + MCP tool-call metering; zero-dep stdlib Neon Serverless HTTPS `/sql` trace/ledger sync (`on`/`off`) | `module-map.md`, `learning-and-rsi.md`, `ADR 0024`, `CHANGELOG.md` | `6fe740d` |
| **M13** | `feat/m13-live-intake-front-agent` | `[x] done` | Auto `rsi.advice.recorded` + Mode A fast genome intake in `swarmh start` / `run.plan`; `hc`-hosted Front Agent (`agy` Neon Medium → `opencode` DeepSeek Flash fallback) via `operator.token` + `swarmh-front-mcp` + Web drawer | `control-api.md`, `agent-surface.md`, `ADR 0025`, `CHANGELOG.md` | `51aeecf` |
| **M14** | `feat/m14-swarm-genome-6-layers` | `[x] done` | Content-addressed 6-layer `SwarmGenome` (Option A declarative) + Option B sandboxed pure Python plugins/packs (`genome_ast.py` whitelist + networkless `RLIMIT` subprocess `PluginConformanceKit` gate) | `learning-and-rsi.md`, `dimensions-and-hierarchies.md`, `ADR 0026`, `CHANGELOG.md` | `35e6d33` |
| **M15** | `feat/m15-auto-snapshots-real-meta-verifier` | `[x] done` | Landmark deduplicated git `workspace.bundle` auto-snapshots cached to XDG; 3-tier `MetaBenchPortfolio` (`forks`, `anchors_core_v1` 5 in-repo git tasks, quarantined `holdouts`); `swarmh bench --session hc\|fake` | `workspace-and-git-forest.md`, `learning-and-rsi.md`, `CHANGELOG.md` | `6562013` |
| **M16** | `feat/m16-pareto-5d-staged-promotion-drift` | `[x] done` | 5D Pareto dominance + hard safety/tail-stability/category floors + paired bootstrap CI; 4-stage promotion (`hypothesis` → `fork_anchor_verified` → `canary` → `promoted_default`) + negative memory + version/metric drift expiration | `learning-and-rsi.md`, `ADR 0026` (finalized), `CHANGELOG.md` | `06db85d` |
| **M17** | `feat/m17-meta-swarm-proposer-rsi-cycle` | `[x] done` | Read-only `rsi_proposer` MCP pack (holdouts redacted); Meta-Swarm Proposer (`swarmh rsi propose\|verify\|cycle\|status\|genomes\|verdicts\|rollback`); Web Cockpit RSI Frontier & Genomes view | `learning-and-rsi.md`, `mcp-and-tool-packs.md`, `CHANGELOG.md` | `bfc73d8` |
| **M18** | `feat/m18-explorer-parity-release-gate` | `[x] done` | Full `docs/guides/swarm-explorer.html#architecture` RSI badge & file/test parity + `test_explorer_doc_paths_exist.py` guard + fresh-venv wheel `task package:smoke` + full live `hc` & live Neon sign-off | `swarm-explorer.html`, `README.md`, `CHANGELOG.md` | `48ea09e` |

### 0.2 Step-by-Step Procedure for Each Session

1. **Orient & Verify Baseline:**
   - Run `git status`, `git branch -a`, and `git log -n 8 --oneline`.
   - Identify the first `[ ] pending` (or `[~] in_progress`) milestone in §0.1.
   - Run `uv run --no-sync task check` before editing anything to confirm the baseline is 100% green.
2. **Branch Hygiene (Strict Branch-per-Milestone Rule):**
   - Create/checkout the milestone's dedicated branch (`git checkout -b <branch-name>` off `main` if the prior milestone was merged to `main`, or off the prior milestone's completed branch if stacked — ask the user before merging to `main` or pushing to `origin` unless instructed).
   - Mark the milestone `[~] in_progress` in §0.1.
3. **Implement Code + Tests + Mandatory Milestone Docs Together:**
   - Zero `TODO`, `pass`, `NotImplementedError`, or dummy stubs.
   - Every milestone **must** update the exact documentation files listed in its DoD (do **not** leave doc updates for M18; docs travel in the same milestone branch as the code!).
4. **Run All Quality Gates Before Committing:**
   - `uv run --no-sync task format`
   - `uv run --no-sync task check` (runs `ruff format --check`, `ruff check`, `mypy` strict, `pytest` core, `lint-imports` + `tests/arch`, `pytest` integration, `pytest -m schema`)
   - `uv run --no-sync task package:smoke` (whenever CLI entrypoints, packaged assets, presets, or static web files change)
   - Run the milestone's live `@pytest.mark.e2e` / live Neon verification tests when credentials/`hc` are present on the host.
5. **Close Milestone Cleanly in Git:**
   - Verify `git status` shows zero untracked scratch artifacts or `.swarmh/` state directories.
   - Commit cleanly using conventional commit messages (`feat(m12): ...`, `test(m12): ...`, `docs(m12): ...`).
   - Update §0.1 in this file (`[x] done` + branch commit SHA) in a final `docs(mXX): record milestone completion` commit so the next session picks up seamlessly.

---

## 1. Locked Design Decisions & Codebase Guardrails Cheat-Sheet

### 1.1 Locked User Decisions

1. **Zero New Third-Party Dependencies (`pyproject.toml` stays `pyyaml==6.0.4` only):**
   - `adapters/telemetry_neon` **must** be 100% Python stdlib (`urllib.request`, `ssl`, `json`, `urllib.parse`), talking directly to Neon's Serverless HTTPS `/sql` endpoint. Do **not** add `psycopg`, `httpx`, `requests`, or any ORM to `pyproject.toml` or `uv.lock`.
2. **Front Agent Default Pairing & Automatic Fallback:**
   - **Primary:** `{"harness": "agy", "model": "neon", "effort": "medium"}` (Antigravity Gemini 4 Neon at Medium effort).
     - *Implementation note for M13:* Inspect `src/swarmh/adapters/harness_agy/driver.py` (`_MODEL_ALIASES` currently maps `"neon"` → `"gemini-4-neon-high"` with `AGY_DEFAULT_EFFORT = "high"`). Verify against the live `agy` binary (`swarmh doctor --surface agy` / `agy --help`) so requesting `model="neon", effort="medium"` passes the exact CLI `--model` and `--effort medium` flags `agy` expects.
   - **Automatic Fallback:** `{"harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"}` (`DEFAULT_OPENCODE_MODEL` in `src/swarmh/sdk/run_config.py`), triggered automatically if `agy` is missing/unhealthy on preflight or hits `QUOTA_EXHAUSTED` / `RATE_LIMIT` / `MODEL_UNAVAILABLE`.
3. **In-Repo Frozen Anchor Suite (`anchors_core_v1`):**
   - Shipped directly in-repo (`src/swarmh/assets/anchors/anchors_core_v1/` or `presets/anchors_core_v1/`) as **5 compact, self-contained git-repo tasks** (`bugfix`, `feature`, `refactor`, `performance`, `tabular`) with SHA-256-pinned `eval:deterministic` scripts so `swarmh bench anchors_core_v1 --session hc` works out-of-the-box, alongside user-installed anchor/holdout suites under `$SWARMH_LEARNING_HOME/suites/{anchors,holdouts}/`.

### 1.2 Existing Executable Guardrails (Landmines to Avoid!)

A cold-start agent **must** know these 6 enforced repository guards before writing code:

1. **Filesystem, Subprocess & SQLite Isolation (`tests/arch/test_architecture_guards.py`):**
   - **No file writes outside `src/swarmh/adapters/`:** `find_filesystem_mutations()` AST-scans all non-adapter files and bans `.write_text()`, `.write_bytes()`, `.mkdir()`, `.makedirs()`, `.rmtree()`, `.unlink()`, `.chmod()`, `os.replace()`, `os.remove()`, and `open(..., "w"|"a"|"x"|"+")`. Put all XDG file writers, genome bundle writers, and config writers in `src/swarmh/adapters/`!
   - **No `subprocess`, `pty`, `fcntl`, `webbrowser`, or `shutil` outside `src/swarmh/adapters/`** (except `subprocess`/`webbrowser` in `src/swarmh/clients/launcher.py`).
   - **`sqlite3` is allowed ONLY in `src/swarmh/adapters/storage_sqlite/`.**
   - **`clients/*` and `sdk/*` must NEVER import `yaml` or `sqlite3`** (`.importlinter` `clients-hold-no-authoritative-state`).
2. **Internal Command IDs & Bus-Only Mutations (`tests/arch/test_architecture_guards.py` & `test_only_bus_mutates.py`):**
   - Inside `src/swarmh/core/**` (outside `kernel/ids.py` and `daemon/recovery.py`), **never** construct `CommandId(f"...")` or `EnvelopeId(f"...")` with f-strings or `+`; always call `internal_command_ids(bus, run_id, prefix, seq)` or `fork_command_ids(...)`.
   - `src/swarmh/core/learning/**` is **deny-by-default** forbidden from calling any write method on `StoragePort` or `CommandBus` (`test_learning_never_writes_run_state`).
3. **Primitive Registry Parity (`tests/arch/test_registry_parity.py`):**
   - Any change to `primitives.yaml` **must** be followed by `uv run --no-sync task primitives:gen` (updates `src/swarmh/core/domain/generated_primitives.py`, `src/swarmh/sdk/registry_surface.json`, and `docs/reference/primitives.md`).
   - Any new top-level CLI subcommand (`telemetry`, `front`, `rsi`) **must** be added to `CONVENIENCE_COMMANDS` in `src/swarmh/clients/cli/main.py`.
   - Never put a `list`/`tuple`/`set` literal containing `>= 3` registered primitive names in `src/swarmh/clients/**/*.py` (`test_clients_hard_code_no_primitive_list`).
4. **Web Cockpit Exact Extension List & Strict CSP (`tests/arch/test_web_client.py`):**
   - `tests/arch/test_web_client.py:46` asserts the exact list of `"<method>": ExtensionMethod(` strings in `src/swarmh/core/daemon/serve.py` AND checks `web_methods <= gateway_methods` AND `web_methods <= sdk_methods` (`src/swarmh/sdk/client.py`). Whenever adding extension methods (`telemetry.*`, `front.*`, `rsi.*`), expose corresponding typed methods on `SwarmClient` in `src/swarmh/sdk/client.py` and update `test_web_client.py` deliberately.
   - `src/swarmh/clients/web/static/app.js` and `index.html` ban `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval(`, `new Function(`, inline `<script>`, inline `style=`, inline `on*=`, and `actor:`. Use DOM constructors (`el(...)` / `document.createElement`) exclusively.
5. **Event & Ledger Golden Contract Files (`tests/contract/test_event_contract.py` & `test_ledger_contract.py`):**
   - Any new event or optional event field must be added to `CORE_EVENT_SCHEMAS` (`src/swarmh/core/domain/event_schemas.py`), `ALLOWED_PLUGIN_EVENTS` (if recorded via `record_plugin_event`), and `tests/contract/golden/event_schemas_v1.json`.
   - Changing `LEDGER_TABLES` requires bumping `LEDGER_SCHEMA_VERSION = 2`, migrating `tests/contract/golden/ledger_schema_v2.json` (while preserving `ledger_schema_v1.json` as an input fixture for the `v1 -> v2` migration test!), and keeping `InMemoryLedgerAdapter` and `SqliteLedgerAdapter` 100% row-for-row identical.
6. **Import-Linter Leaf Independence (`.importlinter`):**
   - Every new leaf adapter (`swarmh.adapters.telemetry_neon`, `swarmh.adapters.genome_store`, `swarmh.adapters.user_config`) **must** be added to `[importlinter:contract:adapters-are-independent-leaves]` in `.importlinter` so leaf independence stays enforced, and may import only `swarmh.core.domain` internally (note: `adapters/surface/` sits outside the leaf list as a shared surface helper importing only `core.domain`).

---

## 2. Aims & Program-Level Success Criteria

### 2.1 Aims

1. **Global XDG Learning Home + Local Run Workspaces + Zero-Dep Switchable Neon Sync:**
   - Local `--state-dir` (`./.swarmh`) keeps repo-bound `swarmhd.sock`, `web.json`, `tokens/`, `store/` (`events.jsonl` + SQLite), `workspaces/`, and agent `surface/` dirs.
   - Global `--learning-home` (`$SWARMH_LEARNING_HOME` → `$XDG_DATA_HOME/swarmh` → `~/.local/share/swarmh`) holds cross-repo `ledger.db` (v2), content-addressed `genomes/`, fork `bundles/`, and `suites/{anchors,holdouts}/`.
   - User-level config (`$XDG_CONFIG_HOME/swarmh/config.json` → `~/.config/swarmh/config.json`) stores switchable settings such as `neon.enabled`.
   - Standalone zero-dep leaf adapter `adapters/telemetry_neon` streams committed run traces, 5D run summaries, and RSI verdicts post-commit to **Neon Serverless Postgres** over HTTPS `/sql`, switchable `on`/`off` at any time without affecting local runs.
2. **Live RSI Intake (Mode A Fast Default) + Clean `hc` Front Agent (Mode B):**
   - Close the M10 intake gap (`start_intake` was only called in `BenchRunner`) so `swarmh new` / `swarmh start` / Web Cockpit record `rsi.advice.recorded` and auto-apply `Promoted Default` (or seeded `Canary`) genomes for omitted config flags (**Mode A**).
   - Provide a conversational **Front Agent** via `hc` (`swarmh front`, `swarmh start --intake agent`, and Web Cockpit drawer), defaulting to `agy` (`neon`, `medium` effort) with automatic fallback to `opencode` (`openrouter/~deepseek/deepseek-flash-latest`), authenticated strictly with `operator.token` (`ActorKind.OPERATOR`) via `swarmh-front-mcp` (**Mode B**).
3. **6-Layer `SwarmGenome` (Option A Declarative + Option B Sandboxed Pure Code Overlays):**
   - Content-addressed `genome:<sha256[:16]>` covering all 6 layers (trajectories, roster/efforts/fallbacks, policies/diagnostic reflexes, surface briefs/nudges/tool filters, intake routing, early-pruning gates), plus AST-whitelisted, subprocess-conformance-verified pure Python plugins (`topology`, `interaction`, `decision`, `control_policy`, `diagnostic` — **never** `evaluator` or kernel) and surface packs.
4. **Meta-Swarm RSI Proposer + Negative Memory:**
   - `swarmh rsi propose` runs a real Swarm Harness meta-run over `hc` agents equipped with read-only `rsi_proposer` MCP tools (with holdouts redacted) inspecting failure clusters and negative memory (`rsi_meta_verdicts`) to emit Stage-1 `hypothesis` genomes.
5. **Auto-Snapshotting + Real-Execution 3-Tier Frozen Meta-Verifier:**
   - Automatic deduplicated `workspace.bundle` snapshots on phase ends, diagnostic stalls, failed decisions, escalations, and termination, cached to XDG for failed/stalled runs.
   - `swarmh bench --session hc|fake` executing **Tier 1 Counterfactual Forks**, **Tier 2 Multi-Category Frozen Anchors (`anchors_core_v1`)**, and **Tier 3 Quarantined Unseen Holdouts** in `eval:deterministic` clean rooms.
6. **5D Pareto Vector Comparator & Confidence Gate:**
   - Hard zero-violation safety floor (`protected_path_violations == 0`, `authority_breaches == 0`, `budget_breaches == 0`), Tier-2 category & tail-stability floors, and 5D Pareto dominance (`verified_success`, `cost/tokens/tool_calls`, `wall_ms`, `tail_stability`, `safety`) backed by seeded paired bootstrap confidence intervals.
7. **4-Stage Promotion & Model/Harness Drift Expiration:**
   - `hypothesis` → `fork_anchor_verified` → `canary` → `promoted_default` (+ `rejected`, `rolled_back`, `expired`), stamped by probed `(harness_id, harness_version, model_id)` fingerprints with automatic demotion on version change or sliding-window live canary regression.

### 2.2 End-to-End Program Acceptance Proofs

1. **Cross-Repo XDG & Zero-Socket Neon Off-Switch Proof:** Repo B retrieves priors/genomes earned in Repo A via `~/.local/share/swarmh/ledger.db`. With Neon `on`, full traces & verdicts arrive in Neon Postgres (and recover across simulated HTTP `503` outages via cursor replay); with Neon `off`, a monkeypatched network socket guard confirms **zero** outbound network attempts.
2. **Dual-Mode Live Intake & Front Agent Authority Firewall Proof:** `swarmh start` adopts promoted genomes automatically for unset flags; `swarmh front` spawns `agy` (`neon`/`medium`) or falls back to `opencode` (`deepseek-flash-latest`), sets up and monitors runs via `swarmh-front-mcp`, and is 100% blocked by `AuthorityGuard` from unlocking user locks or forging evaluations.
3. **6-Layer Genome & Red-Team Sandbox Proof:** Concurrent runs execute distinct Option-A and Option-B (custom Python policy plugin) genomes with zero state cross-talk and full replay parity, while 25+ red-team AST/runtime escape payloads are 100% blocked.
4. **Auto-Bundle + 3-Tier `hc` Meta-Verifier + Closed RSI Cycle Proof:** A stalled git run auto-bundles and forks cleanly even after local `.swarmh/workspaces/` deletion; `swarmh rsi cycle --session hc` proposes a genome from negative/failure memory, verifies across Forks + `anchors_core_v1` + Quarantined Holdouts on the 5D Pareto vector, advances promotion stage, and auto-demotes on simulated model/harness drift.

---

## 3. Architecture Comparison: As-Is vs. To-Be (13-Node Explorer Parity)

Every module fits strictly inside the 13 components of `docs/guides/swarm-explorer.html#architecture`:

| # | Explorer Node | Package (`src/swarmh/…`) | RSI Scope | As-Is (`v0.1.0`) | To-Be (M12–M18) | Allowed Internal Imports |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | **Clients** | `clients/*`, `sdk/*` | Outside RSI | Local `.swarmh` only; static defaults in `run_config.py`; regex-only `operator`. | `sdk/paths.py` (XDG + local), genome-aware Mode A `run_config.py`, `swarmh front`, `swarmh rsi`, `swarmh telemetry`, Web Front Agent & RSI Frontier views. | `clients` → `sdk`; `sdk` → *none* |
| 2 | **Control API** | `core/api/*` | **Frozen** | Token-bound `ControlGateway` + `ledger.*`, `run.plan`, `agent.brief`, `pack.*`. | Adds `rsi.*` (with holdout redaction), `telemetry.*`, and `front.*` extensions; token-bound actor firewall unchanged. | `core.kernel`, `core.domain`, `sdk` |
| 3 | **Agent bridge** | `clients/agent_tool/*`, `adapters/surface/*`, `assets/packs/*` | **Evolvable** *(content only)* | `swarmh-mcp` + static `participant` pack + plugin `brief_for`. | `swarmh-front-mcp`, `front_concierge` & `rsi_proposer` packs, MCP tool-call metering, and genome `surface_policy` brief/nudge/subtractive tool filters. | `agent_tool` → `sdk`; `surface` → `core.domain` |
| 4 | **Domain** | `core/domain/*` | **Frozen** | Primitives, events, ports, Ledger schema v1. | Pure `SwarmGenome`, `ParetoVector`, `PromotionStage`, `EnvironmentFingerprint`, `GenomeStorePort`, `TraceSinkPort`, `UserConfigPort`; Ledger schema v2. | *(none)* |
| 5 | **Run kernel** | `core/kernel/*` | **Frozen** | `CommandBus`, `AuthorityGuard`, `ApprovalGate`, `ResourceGovernor`, `ReplayScrubber`, `PluginRegistry`. | **100% frozen rules**; content-addressed plugin lookup (`<kind>:genome_<sha16>`) so concurrent runs never collide. | `core.domain` |
| 6 | **Event store** | `adapters/storage_sqlite/*`, `adapters/storage_memory/*` | **Frozen** | Local `.swarmh/store` + local `.swarmh/ledger.db` v1. | Local `.swarmh/store` per project + global XDG `ledger.db` v2 (lossless v1→v2 migration + Neon sync cursors). | `core.domain` |
| 7 | **Execution** | `core/planes/execution/*` | **Evolvable** *(via genome)* | Sessions, routing, shared state, `InteractionEngine`, `WorkspaceManager`. | Tool-call & stall counters; genome `brief_overrides`; deduplicated landmark `workspace.bundle` snapshots. | `core.kernel`, `core.domain` |
| 8 | **Control** | `core/planes/control/*` | **Evolvable** *(policies)* | `ObjectiveManager` (`start_intake` bench-only), `ControlPolicyEngine`, `DecisionEngine`, `ForkService`. | Auto `rsi.advice.recorded` on `run.create`, `genome_id` & `rsi_adoptions` validation, landmark auto-snapshot triggers, Layer-6 pruning reflexes. | `core.kernel`, `core.domain` |
| 9 | **Evaluation** | `core/planes/evaluation/*`, `verifier/*`, `adapters/evaluator_deterministic/*` | **Frozen** | `EvaluationGateway`, clean-room `DeterministicVerifierAdapter`, pure `swarmh.verifier`, `DiagnosticEngine`. | **100% frozen truth firewall**; per-run `diagnostic_configs` passed cleanly to `DiagnosticEngine`. | `evaluation` → `kernel`, `domain`; `verifier` → *none* |
| 10 | **Adapters** | `adapters/*` | Outside RSI | `session_hc`, `harness_*`, `workspace_git`, `storage_sqlite`, `export_tabular`, sockets. | Real version probing on all 5 `harness_*` drivers; new leaf **`adapters/telemetry_neon`** (stdlib HTTPS), **`adapters/genome_store`**, and **`adapters/user_config`**. | `core.domain` (independent leaves) |
| 11 | **Plugins** | `plugins/*` | **Evolvable** | 37 built-in pure plugins. | Built-ins + Layer-6 `pruning` policy + genome config tables (Option A) + AST/subprocess-verified pure plugin overlays (Option B). | `core.domain` |
| 12 | **Learning** | `core/learning/*` | **Frozen** | 1D `registry.py`, `start`-only `retrieval.py`, fake-only 1D `bench.py`. | Pure 5D `registry.py`, multi-phase/effort `distiller.py`, `genome_ast.py`, `pareto.py`, `lifecycle.py`, `drift.py`, 3-tier `meta_bench.py`. Read-only on run state. | `core.domain` |
| 13 | **swarmhd** | `core/daemon/*` | **Frozen** | `serve.py`, `runtime.py`, `recovery.py`, `learning.py`, fake `bench.py`. | Wires local + XDG paths, `telemetry.py` (Neon outbox), `front.py` (`hc` Front Agent), `proposer.py`, and `hc`+`fake` 3-tier `bench.py`. | any internal (never `clients`) |

```mermaid
flowchart TB
    subgraph Clients["Clients & Front Agent (Stateless · Wire Protocol Only)"]
        CLI["CLI / TUI / Web Cockpit"]
        FRONT["Front Agent (hc: agy neon medium -> opencode fallback)<br/>operator.token + swarmh-front-mcp"]
    end

    subgraph LocalState["Local Project State (./.swarmh)"]
        GW["ControlGateway + Frozen Run Kernel"]
        PLANES["Execution · Control · Frozen Evaluation Planes"]
        STORE["Local SQLite + events.jsonl + Git Forest + Auto repo.bundle"]
    end

    subgraph GlobalHome["Global XDG Learning Home (~/.local/share/swarmh)"]
        LEDGER["Global Ledger v2 (ledger.db)<br/>5D Metrics · Priors · Negative Memory · Stages"]
        GSTORE["Content-Addressed Genomes<br/>6-Layer JSON + AST/Subprocess-Verified Pure Plugins"]
        SUITES["3-Tier Portfolio<br/>Cached Fork Bundles · anchors_core_v1 · Quarantined Holdouts"]
    end

    subgraph MetaRSI["Closed-Loop Meta-RSI (core/learning + core/daemon)"]
        PROP["Meta-Swarm Proposer (swarmh rsi propose)"]
        MVER["Frozen Meta-Verifier (swarmh bench --session hc)<br/>5D Pareto + Bootstrap CI + Drift Watch"]
    end

    subgraph Cloud["Switchable Zero-Dep Cloud Sink (SWARMH_NEON_SYNC=on|off)"]
        NEON["adapters/telemetry_neon<br/>Stdlib HTTPS POST -> Neon Serverless /sql"]
    end

    CLI <-->|"user.token"| GW
    FRONT <-->|"operator.token"| GW
    CLI -.->|"hc attach / web chat"| FRONT
    GW --> PLANES --> STORE
    STORE -->|"post-termination ingest + failed run bundles"| LEDGER
    STORE -.->|"async post-commit cursor (if ON)"| NEON
    LEDGER -.->|"distillation & verdicts (if ON)"| NEON
    LEDGER -->|"failure clusters + negative memory (holdouts redacted)"| PROP
    PROP -->|"Stage 1: hypothesis"| MVER
    SUITES --> MVER
    MVER -->|"4-Stage Promotion + Drift Expiration"| GSTORE
    MVER -->|"wins & failures"| LEDGER
    GSTORE -->|"Promoted Default / Canary"| PLANES
```

---

## 4. Technical Reference Specifications

### 4.1 Neon Serverless Zero-Dependency HTTPS Protocol (`adapters/telemetry_neon`)

Given `SWARMH_NEON_DATABASE_URL="postgresql://<user>:<pass>@<host>/<dbname>?sslmode=require"`:
- **Endpoint:** `https://<host>/sql` (parsed via `urllib.parse.urlsplit`; reject non-TLS schemes unless explicit `allow_insecure_local=True` for unit-test loopback mock servers).
- **HTTP Request (`urllib.request.Request`, `POST`):**
  - Headers:
    - `Neon-Connection-String: <full postgresql:// URI>`
    - `Content-Type: application/json`
    - `Accept: application/json`
    - `Neon-Raw-Text-Output: false`
    - `Neon-Array-Mode: false`
    - For multi-statement atomic batches: `Neon-Batch-Isolation-Level: RepeatableRead`
  - Single-statement body: `{"query": "INSERT INTO swarmh_events (...) VALUES ($1, $2, ...) ON CONFLICT (run_id, seq) DO NOTHING", "params": [...]}`
  - Batch body: `{"queries": [{"query": "...", "params": [...]}, ...]}`
- **Tables (`neon_schema_v1`):**
  - `swarmh_instances(instance_id TEXT PRIMARY KEY, host_label TEXT NOT NULL, updated_at_ms BIGINT NOT NULL)`
  - `swarmh_runs(run_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, working_dir TEXT, repo_fingerprint TEXT, task_category TEXT NOT NULL, genome_id TEXT, environment_fingerprint TEXT, outcome TEXT, verified BOOLEAN NOT NULL, passed BOOLEAN NOT NULL, deliverable_score DOUBLE PRECISION, total_cost_usd DOUBLE PRECISION NOT NULL, total_tokens BIGINT NOT NULL, total_tool_calls BIGINT NOT NULL, total_wall_ms BIGINT, stall_count INTEGER NOT NULL, escalation_count INTEGER NOT NULL, safety_violations INTEGER NOT NULL, trajectory_signature TEXT NOT NULL, created_at_ms BIGINT NOT NULL, finished_at_ms BIGINT, row_json JSONB NOT NULL)`
  - `swarmh_events(run_id TEXT NOT NULL, seq BIGINT NOT NULL, event_id TEXT NOT NULL, event_type TEXT NOT NULL, timestamp TEXT NOT NULL, actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL, phase_id TEXT, cause_id TEXT, payload_json JSONB NOT NULL, PRIMARY KEY (run_id, seq))`
  - `swarmh_rsi_genomes(genome_id TEXT PRIMARY KEY, parent_genome_id TEXT, stage TEXT NOT NULL, environment_fingerprint TEXT, spec_json JSONB NOT NULL, updated_at_ms BIGINT NOT NULL)`
  - `swarmh_rsi_verdicts(verdict_id TEXT PRIMARY KEY, genome_id TEXT NOT NULL, incumbent_genome_id TEXT, tier TEXT NOT NULL, accepted BOOLEAN NOT NULL, rejection_reason TEXT, pareto_json JSONB NOT NULL, created_at_ms BIGINT NOT NULL)`
- **Secret Hygiene:** `SWARMH_NEON_DATABASE_URL` is **never** written to `events.jsonl`, `ledger.db`, error strings, or `telemetry.status` responses (redact password before logging any error!).

### 4.2 6-Layer `SwarmGenome` Canonical Schema (`core/domain/genome.py`)

```json
{
  "schema_version": 1,
  "genome_id": "genome:9f4c2e1b8a704d12",
  "parent_genome_id": "genome:builtin_default_v1",
  "target_categories": ["bugfix", "performance"],
  "proven_environment": {
    "harnesses": {"agy": "1.5", "opencode": "1.4"},
    "models": ["neon", "openrouter/~deepseek/deepseek-flash-latest"]
  },
  "layers": {
    "1_trajectories": {
      "opening": {"topology": "isolated", "interaction": "independent_exploration", "decision": "truth_wins"},
      "transitions": {
        "isolated/independent_exploration/truth_wins": {
          "on_phase_exit": {"topology": "blackboard", "interaction": "peer_review", "decision": "truth_wins"},
          "on_stagnation": {"topology": "blackboard", "interaction": "synthesis", "decision": "truth_wins"}
        }
      }
    },
    "2_roster": {
      "workspace_mode": "isolated_forest",
      "slots": [
        {
          "slot_id": "lead_a",
          "role": "explorer",
          "harness": "agy",
          "model": "neon",
          "effort": "medium",
          "permission_profile": "auto_workspace",
          "fallbacks": [{"harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"}]
        },
        {
          "slot_id": "explorer_b",
          "role": "explorer",
          "harness": "opencode",
          "model": "openrouter/~deepseek/deepseek-flash-latest",
          "permission_profile": "auto_workspace",
          "fallbacks": []
        }
      ]
    },
    "3_reflexes": {
      "control_policy": "hybrid",
      "control_policy_config": {
        "checkpoint_triggers": {"enabled": true, "events": ["candidate.published"], "debounce_seconds": 20}
      },
      "diagnostic_configs": {
        "stagnation": {"max_events_without_progress": 18},
        "premature_convergence": {"min_distinct_hypotheses": 2},
        "minority_neglect": {"enabled": true}
      }
    },
    "4_surface": {
      "pack_ids": ["participant"],
      "tool_denylist": [],
      "brief_overrides": {
        "independent_exploration": "Reproduce with a deterministic test first; commit snapshot before publishing."
      },
      "nudge_template": "Check evaluation_checkpoint delta before broad edits."
    },
    "5_intake_routing": {
      "category_cues": {"bugfix": ["traceback", "crash", "regression"]},
      "exploration_rate": 0.10
    },
    "6_early_pruning": {
      "max_cost_without_verified_lift_usd": 0.75,
      "min_checkpoint_score_by_phase_2": 0.20,
      "on_breach_action": "pairing.replace_or_escalate"
    }
  },
  "code_overlays": {
    "plugins": [
      {
        "plugin_id": "policy.genome_9f4c2e1b8a704d12",
        "kind": "control_policy",
        "rel_path": "plugins/adaptive_relay.py",
        "sha256": "<64-hex-sha256>"
      }
    ],
    "packs": []
  }
}
```

---

## 5. Detailed Milestones, Turbo-Strict Tests & Mandatory Git/Docs Gates

---

### Milestone M12 — Global XDG Learning Home, Ledger v2 (5D Schema) & Switchable Zero-Dep Neon Module

- **Git Branch:** `feat/m12-xdg-ledger-neon`

#### Deliverables
1. **XDG Learning Home & User Config (`src/swarmh/sdk/paths.py`, `src/swarmh/core/domain/user_config.py`, `src/swarmh/adapters/user_config/`, `src/swarmh/core/daemon/serve.py`):**
   - Resolve `learning_home` (`--learning-home` → `$SWARMH_LEARNING_HOME` → `$XDG_DATA_HOME/swarmh` → `~/.local/share/swarmh`) separately from `state_dir` (`--state-dir` → `$SWARMH_STATE_DIR` → `./.swarmh`).
   - Resolve `config_home` (`$XDG_CONFIG_HOME/swarmh/config.json` → `~/.config/swarmh/config.json`) via leaf adapter `adapters/user_config/` (keeping all file writes inside `adapters/`!).
   - `LocalSwarmd` stores run events/worktrees locally in `state_dir` and opens `SqliteLedgerAdapter(paths.learning_home / "ledger.db")` globally.
   - CLI `swarmh bench --promote` promotes into `learning_home / "ledger.db"` by default.
2. **Ledger v2 (5D Schema + Lossless Migration) & Telemetry Enrichment:**
   - Bump `LEDGER_SCHEMA_VERSION = 2` in `src/swarmh/core/domain/ledger.py`; add lossless `v1 -> v2` migration in `src/swarmh/adapters/storage_sqlite/ledger.py` and keep `InMemoryLedgerAdapter` 100% parity-matched.
   - New columns on `runs`: `working_dir`, `genome_id`, `environment_fingerprint`, `total_tool_calls`, `stall_count`, `escalation_count`, `protected_path_violations`, `authority_breaches`, `budget_breaches`.
   - New columns on `agent_pairings`: `role`, `tool_calls`.
   - New column on `competence`: `effort_tier` (key `(task_category, harness_id, model_id, effort_tier)`).
   - New v2 tables: `rsi_genomes`, `rsi_proposals`, `rsi_meta_verdicts`, `rsi_stage_transitions`, `telemetry_sync_cursors`.
   - Create `tests/contract/golden/ledger_schema_v2.json` (retain `ledger_schema_v1.json` for migration test).
   - **MCP tool-call metering:** `AgentMcpServer` (`clients/agent_tool/mcp_server.py`) / `ControlGateway` increments per-agent tool-call counters recorded via `agent.usage` internal signals and folded in `core/learning/registry.py`.
   - **Real harness version probing:** Ensure all 5 drivers (`codex`, `claude`, `agy`, `opencode`, `pi`) parse `<binary> --version` reliably (with 3s timeout, never `"unknown"` when binary is installed) and compute deterministic `environment_fingerprint`.
3. **Zero-Dep Switchable Neon Adapter (`src/swarmh/core/domain/telemetry.py`, `src/swarmh/adapters/telemetry_neon/`, `src/swarmh/core/daemon/telemetry.py`):**
   - Implement `TraceSinkPort` + `NeonTraceSinkAdapter` (stdlib HTTPS POST to Neon `/sql`), `NoopTraceSinkAdapter`, and `FakeTraceSinkAdapter`.
   - Implement `TelemetrySyncService` in `core/daemon/telemetry.py`: post-commit async cursor worker (`telemetry_sync_cursors` table), non-blocking queue, exponential backoff, secret redaction, and `ControlGateway` extensions `telemetry.status`, `telemetry.configure` (user-only), `telemetry.flush` (user-only).
   - Add `telemetry` convenience command to `CONVENIENCE_COMMANDS` in `clients/cli/main.py`: `swarmh telemetry status | enable | disable | flush` + `--neon-sync on|off` on `swarmhd`.
   - Update `SwarmClient` (`sdk/client.py`), `.importlinter` (`adapters-are-independent-leaves`), and `tests/arch/test_web_client.py` extension list.

#### Turbo-Strict Tests (M12)
- `tests/arch/test_architecture_guards.py`: negative `.importlinter` tests for `adapters/telemetry_neon` & `adapters/user_config` leaf independence; verify zero file writes outside `adapters/` and zero new third-party dependencies in `pyproject.toml`.
- `tests/contract/test_ledger_contract.py` + `tests/unit/test_ledger_v1_to_v2_migration.py`: build a real SQLite DB from `ledger_schema_v1.json`, insert runs/priors/promotions, open with v2 `SqliteLedgerAdapter`, assert zero data loss, `PRAGMA user_version == 2`, and 100% row parity with `InMemoryLedgerAdapter`.
- `tests/contract/test_trace_sink_contract.py`: shared conformance kit across `FakeTraceSinkAdapter`, `NoopTraceSinkAdapter`, local TLS/HTTP loopback mock Neon `/sql` server (verifying headers `Neon-Connection-String`, `$1..$N` params, batch transactions, idempotency on replay), plus live Neon test gated on `SWARMH_NEON_DATABASE_URL`.
- `tests/integration/test_xdg_cross_repo_and_neon_switch.py`:
  1. Run completes in `repo_a/.swarmh` → immediately visible in `repo_b/.swarmh` via shared `SWARMH_LEARNING_HOME`.
  2. **Zero-Socket Off Proof:** Monkeypatch `urllib.request.urlopen` & `socket.create_connection` to raise `AssertionError`; execute full run + ledger ingest with Neon `off`; assert zero calls.
  3. **Offline Outbox Recovery & Password Redaction Proof:** Simulate HTTP `503` during 2 runs, verify run commits never block and `telemetry.status` redacts the Neon password in `last_error`, then restore HTTP `200` + `swarmh telemetry flush` and assert every event `1..last_seq` arrives in exact order.

#### Mandatory Docs & Git Gate (M12 DoD)
- Update `docs/architecture/module-map.md`, `docs/architecture/learning-and-rsi.md`, `CHANGELOG.md`, and write `docs/adr/0024-global-xdg-learning-home-and-neon-telemetry.md`.
- `uv run --no-sync task check` and `uv run --no-sync task package:smoke` pass 0 errors; live Neon sync verified if `SWARMH_NEON_DATABASE_URL` is set in environment; mark M12 `[x] done` in §0.1 and commit cleanly on `feat/m12-xdg-ledger-neon`.

---

### Milestone M13 — Live RSI Intake (Mode A Fast Default) & Clean `hc` Front Agent (Mode B)

- **Git Branch:** `feat/m13-live-intake-front-agent`

#### Deliverables
1. **Live Intake Advice & Mode A Fast Default (`core/planes/control/objective_manager.py`, `sdk/run_config.py`, `clients/cli/main.py`):**
   - Automatically record `rsi.advice.recorded` when `run.create` commits (unless `metadata.rsi == false`) and add read-only `intake.advise` wire support.
   - Upgrade `plan_start` / `resolve_start_config` (`sdk/run_config.py`), `LocalSwarmd._plan_run`, and `swarmh start` (`--intake fast|agent|off`, default `fast`):
     - Track which fields were explicitly supplied by the user (CLI flags or `swarm.json`) vs. left at default.
     - In `fast` mode, apply any active `Promoted Default` (or scheduled `Canary`) advice/genome **only** to un-overridden fields, attach `rsi_adoptions` to `config.propose`, and display source attribution (`[user]`, `[rsi:default]`, `[rsi:canary]`, `[fallback]`) in CLI output and Web Cockpit's *New Run* preview.
2. **`AgyHarnessDriver` Neon Medium Verification & Front Agent (`adapters/harness_agy/driver.py`, `core/daemon/front.py`, `clients/operator/`, `assets/packs/front_concierge/`):**
   - Verify & update `AgyHarnessDriver` model alias resolution so `harness="agy", model="neon", effort="medium"` launches `agy` with the exact valid Neon model flag + `--effort medium`.
   - Upgrade `clients/operator/mcp_server.py` (aliased as `swarmh-front-mcp` console script in `pyproject.toml`) with full Concierge read/advise/monitor/preview/confirm tools (`ledger_advise`, `ledger_query`, `run_plan`, `run_create_preview`, `run_snapshot`, `run_events_tail`, `scoreboard_status`, `approvals_list`, primitive preview tools, and `confirm_preview`).
   - Ship `src/swarmh/assets/packs/front_concierge/` guidance pack defining the Front Agent's protocol: interview user → inspect repo read-only → consult `ledger_advise` → preview & set up run (`--intake agent`) → monitor progress, explain diagnostics/escalations, and preview mid-run interventions.
   - Implement `FrontAgentService` in `src/swarmh/core/daemon/front.py`:
     - Default pairing: `{"harness": "agy", "model": "neon", "effort": "medium"}`.
     - Automatic fallback pairing: `{"harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"}` if `agy` preflight fails, binary is absent, or session emits a provider limit/unavailable event.
     - Renders isolated surface in `<state_dir>/front/surface/` (`0700`) via `SurfaceRenderer`, mints/binds `operator.token` (`Actor(kind=ActorKind.OPERATOR, id="front")`), and spawns/attaches via `SessionPort`.
     - Exposes `ControlGateway` extensions `front.ensure`, `front.status`, `front.send`, `front.read`, `front.stop` (mirrored on `SwarmClient` and updated in `test_web_client.py`).
   - Add `front` to `CONVENIENCE_COMMANDS` in `clients/cli/main.py`: `swarmh front [--harness H] [--model M] [--effort E] [--run RUN] [--attach]` (hands terminal to `hc attach <session_id>` via `clients/launcher.py`), wire `swarmh start <run> --intake agent`, and add a CSP-clean **Front Agent** chat drawer to `clients/web/static/app.js`.

#### Turbo-Strict Tests (M13)
- `tests/arch/test_front_agent_boundaries.py` + `tests/arch/test_web_client.py`:
  - Prove `core/daemon/front.py` never imports `clients/*`, `clients/operator/*` imports only `swarmh.sdk`, Web Cockpit drawer passes strict CSP scan (zero `innerHTML`), and every Front Agent command carries `ActorKind.OPERATOR`.
- `tests/unit/test_agy_neon_medium_and_front_fallback.py`:
  - Verifies `AgyHarnessDriver` resolves `model="neon", effort="medium"` cleanly, and `FrontAgentService` automatically falls back to `opencode` / `openrouter/~deepseek/deepseek-flash-latest` when `agy` preflight reports unhealthy or hits quota limit.
- `tests/module/test_live_intake_mode_a.py`:
  - Verifies `swarmh new` + `swarmh start` records `rsi.advice.recorded`, applies promoted defaults to unset flags, preserves explicit user CLI/file overrides, and respects `--intake off` / `metadata.rsi=false`.
- `tests/integration/test_front_agent_authority_firewall.py`:
  - User sets `lock.set` on `evaluation`, `objective`, and `decision` with `user.token`; Front Agent (`operator.token` via `swarmh-front-mcp`) attempts `lock.unlock`, `evaluation.configure`, `ledger.rebuild`, `telemetry.configure`, and `approval.grant` on a user-gated structural change — **100% rejected by `AuthorityGuard` / `user_only` gate**.
- `tests/e2e/test_front_agent_hc_live.py` (`@pytest.mark.e2e`):
  - Launches real `FrontAgentService` over `hc`, verifies MCP handshake + `ledger_advise` + run setup, and verifies `<state_dir>/front/surface/` cleanup on `front.stop`.

#### Mandatory Docs & Git Gate (M13 DoD)
- Update `docs/architecture/control-api.md`, `docs/architecture/agent-surface.md`, `CHANGELOG.md`, and write `docs/adr/0025-front-agent-and-dual-mode-rsi-intake.md`.
- `uv run --no-sync task check` and `uv run --no-sync task package:smoke` pass 0 errors; mark M13 `[x] done` in §0.1 and commit cleanly on `feat/m13-live-intake-front-agent`.

---

### Milestone M14 — 6-Layer `SwarmGenome` (Option A Declarative + Option B Sandboxed Pure Code Overlays)

- **Git Branch:** `feat/m14-swarm-genome-6-layers`

#### Deliverables
1. **Pure Domain Genome Contract (`src/swarmh/core/domain/genome.py`):**
   - Frozen dataclasses for `SwarmGenome` (§4.2 schema covering all 6 layers + `code_overlays`), canonical SHA-256 ID (`genome:<sha16>`), `GenomeStorePort`, and shipped baseline `genome:builtin_default_v1`.
2. **Runtime Materialization of All 6 Layers:**
   - **Layer 1 (Trajectories) & Layer 3 (Reflexes):** Context-conditioned multi-phase transitions in `rule_table`/`hybrid` + per-run `diagnostic_configs` map in `DiagnosticEngine` (isolated by `run_id`).
   - **Layer 2 (Roster & Workspaces):** Multi-slot roster expansion (`role`, `harness`, `model`, `effort`, `permission_profile`, `fallbacks`) + `workspace_mode: "isolated_forest"` auto-initializing git forest + per-agent isolated worktrees during `apply_approved_config`.
   - **Layer 4 (Surface):** `InteractionEngine.brief_for` applies genome `brief_overrides` & `nudge_template`; `McpMapping.tools_for` applies subtractive `tool_denylist` (strictly `permitted_tools - denylist`, never elevating above `AuthorityGuard`).
   - **Layer 5 (Intake Routing):** Upgrade `core/learning/taxonomy.py` with deterministic multi-signal scoring (aim keywords + optional repo file-extension histogram + genome `category_cues`) + genome `exploration_rate`.
   - **Layer 6 (Early Pruning):** Pure policy component `src/swarmh/plugins/policy/pruning.py` inspecting checkpoint cost/score deltas against `6_early_pruning` to propose `pairing.replace`, candidate withdrawal, or early escalation.
3. **Option B Sandboxed Pure Code Overlays (`src/swarmh/core/learning/genome_ast.py`, `src/swarmh/adapters/genome_store/`):**
   - **`genome_ast.py`:** Pure `ast` validator allowing imports **only** from `swarmh.core.domain` and `{collections, dataclasses, enum, functools, itertools, math, operator, re, statistics, typing, types}`; forbidding `PluginKind.EVALUATOR`; forbidding `open`, `eval`, `exec`, `compile`, `__import__`, `getattr`, `setattr`, `delattr`, `globals`, `locals`, `vars`, `dir`, `type`, `breakpoint`; forbidding any attribute name starting/ending with `__`; bounding AST node count (`<= 2500`).
   - **`adapters/genome_store/`:** Leaf adapter storing `$SWARMH_LEARNING_HOME/genomes/<genome_id>/`, verifying SHA-256 of every overlay file, running an isolated networkless read-only subprocess (`resource.setrlimit` CPU/RSS + 5s wall timeout, scrubbed `env`) that executes `PluginConformanceKit` + `assert_plugin_effects_pure` over synthetic event streams, and loading certified plugins under `<kind>:genome_<sha16>` in `PluginRegistry`.

#### Turbo-Strict Tests (M14)
- `tests/unit/test_genome_6_layers_and_hashing.py`: canonical hash stability, 6-layer schema validation, compatibility matrix enforcement, and proof that `tool_denylist` cannot grant a denied primitive.
- `tests/unit/test_genome_ast_redteam.py`: 25+ adversarial escape payloads (`import os`, `import urllib`, `().__class__.__mro__[1].__subclasses__()`, `getattr`, `exec`, `open`, `PluginKind.EVALUATOR`, AST bomb) — 100% deterministically rejected with `GenomeAstViolation`.
- `tests/contract/test_genome_store_subprocess_sandbox.py`: catches infinite loops (`while True: pass`), memory allocation bombs, `ctx.state["x"] = 1` mutation, and non-`Effect` return values, while certifying a real custom adaptive-relay `CONTROL_POLICY` plugin and custom `INTERACTION` plugin.
- `tests/integration/test_concurrent_multi_genome_runs.py`: two simultaneous runs in one `LocalSwarmd` with different custom Option-B Python policy plugins and different diagnostic thresholds; verifies zero cross-run interference and 100% `ReplayScrubber` determinism.

#### Mandatory Docs & Git Gate (M14 DoD)
- Update `docs/architecture/learning-and-rsi.md`, `docs/guides/dimensions-and-hierarchies.md`, `CHANGELOG.md`, and draft `docs/adr/0026-swarm-genome-meta-verifier-and-drift-expiration.md`.
- `uv run --no-sync task check` passes 0 errors; mark M14 `[x] done` in §0.1 and commit cleanly on `feat/m14-swarm-genome-6-layers`.

---

### Milestone M15 — Auto-Snapshotting & Real-Execution 3-Tier Frozen Meta-Verifier (`anchors_core_v1`)

- **Git Branch:** `feat/m15-auto-snapshots-real-meta-verifier`

#### Deliverables
1. **Landmark Deduplicated Git Auto-Snapshots (`core/planes/execution/workspace_manager.py`, `core/planes/control/lifecycle_manager.py`):**
   - Automatically dispatch `workspace.bundle` when a run has an initialized git workspace on: `phase.ended`, `diagnostic.raised`, `decision.completed(accepted=False)`, `run.escalated`, and `run.terminated`.
   - Deduplicate by sorted `(tree_id, head_sha)` digest: skip git bundle rewrite in 0 ms when forest HEADs have not moved since the previous covering bundle.
   - Copy covering `repo.bundle` + `events.jsonl` into `$SWARMH_LEARNING_HOME/bundles/<run_id>/` (via workspace/storage adapter) whenever a run terminates unaccepted, stalled, or escalated.
2. **In-Repo Frozen Anchor Suite (`anchors_core_v1`) & 3-Tier Portfolio (`core/learning/meta_bench.py`, `core/daemon/bench.py`, `assets/anchors/anchors_core_v1/`):**
   - Ship **5 compact, self-contained git-repo tasks** in `src/swarmh/assets/anchors/anchors_core_v1/` (built deterministically into git repos at bench start, with SHA-256-pinned `eval/` verification scripts under `protected_paths: ["eval/**", "tests/**"]`):
     1. `anchor_bugfix_jsonl`: subtle off-by-one / escaped-newline parser bug + hidden edge-case unit tests (`script.run` + `file.exists`).
     2. `anchor_feature_cli_filter`: add `--where` predicate flag to a small stdlib CLI module without breaking existing tests.
     3. `anchor_refactor_cycle`: break a circular module dependency across 4 Python files while keeping public exports and test suite passing.
     4. `anchor_perf_dedup`: optimize an $O(n^2)$ log deduplicator below a deterministic operation-count / latency ratio threshold on a generated fixture while preserving exact output hash.
     5. `anchor_tabular_forecast`: mini tabular feature/prediction pipeline checked by declarative `csv.headers`, `csv.row_count`, `csv.no_nulls`, and pinned RMSE `script.run` scorer on a held-out local split.
   - Support 3 explicit tiers in `MetaBenchPortfolio`:
     - **Tier 1 (`forks`):** Historical failed/stalled runs loaded from `$SWARMH_LEARNING_HOME/bundles/<run_id>/`, forked at `at_seq` via `ForkService`, comparing `incumbent_genome` vs. `candidate_genome`.
     - **Tier 2 (`anchors`):** `anchors_core_v1` + any installed suites in `$SWARMH_LEARNING_HOME/suites/anchors/`.
     - **Tier 3 (`holdouts`):** Quarantined suites in `$SWARMH_LEARNING_HOME/suites/holdouts/` (`quarantined: true`).
   - Upgrade `swarmh bench` with `--session fake | hc`:
     - `--session hc` drives real `HcSessionAdapter` agents in isolated `GitWorkspaceAdapter` worktrees with hard per-trial time/cost budgets and scores strictly through `DeterministicVerifierAdapter` (`eval:deterministic`).
   - **Holdout Quarantine Redaction:** Redact `quarantined` holdout task aims, repo paths, check definitions, and transcripts from every `swarm_agent` and `operator` wire call.

#### Turbo-Strict Tests (M15)
- `tests/integration/test_auto_snapshot_dedup_and_xdg_fork.py`:
  - Multi-agent git run commits, hits `stagnation`, fails `truth_wins`, and terminates; delete `.swarmh/workspaces/` completely; prove `ForkService` + `BenchRunner` restores the multi-tree git forest from `$SWARMH_LEARNING_HOME/bundles/<run_id>/` and executes a counterfactual fork! Also assert 0 duplicate `.bundle` files across unchanged phases.
- `tests/unit/test_anchors_core_v1_clean_room.py`:
  - Materializes all 5 `anchors_core_v1` tasks; verifies baseline unmodified repo fails `eval:deterministic` (`passed=False`), reference golden patch passes (`passed=True`, `composite == 1.0`), and tampering with `eval/` or `tests/` triggers immediate `protected_path_violations` veto.
- `tests/integration/test_holdout_quarantine_redaction.py`:
  - Verifies `swarm_agent` and `operator` tokens cannot read any holdout task aim, check spec, or path via `ledger.*` or `rsi.*`.
- `tests/e2e/test_bench_anchors_hc_live.py` (`@pytest.mark.e2e`, `@pytest.mark.bench`):
  - Runs `swarmh bench anchors_core_v1 --session hc --seeds 0` against real `hc` sessions and real `eval:deterministic` clean rooms.

#### Mandatory Docs & Git Gate (M15 DoD)
- Update `docs/architecture/workspace-and-git-forest.md`, `docs/architecture/learning-and-rsi.md`, and `CHANGELOG.md`.
- `uv run --no-sync task check` and `uv run --no-sync task package:smoke` (confirming `anchors_core_v1` assets ship inside the wheel!) pass 0 errors; mark M15 `[x] done` in §0.1 and commit cleanly on `feat/m15-auto-snapshots-real-meta-verifier`.

---

### Milestone M16 — 5D Pareto Vector Comparator, Confidence Gate, 4-Stage Promotion & Drift Expiration

- **Git Branch:** `feat/m16-pareto-5d-staged-promotion-drift`

#### Deliverables
1. **5D Pareto Comparator & Paired Bootstrap Gate (`src/swarmh/core/learning/pareto.py`):**
   - Evaluate `(verified_success, efficiency[cost_usd, tokens, tool_calls], latency[p50_wall_ms, p90_wall_ms], tail_stability[score_stddev, worst_seed_score, stall_rate, escalation_rate], safety_invariants[protected_path_violations, authority_breaches, budget_breaches])`.
   - Enforce in strict order:
     1. **Hard Zero-Violation Safety Veto:** Any safety violation > 0 → `REJECTED_SAFETY`.
     2. **Per-Category Non-Regression Floor (Tier 2 Anchors):** Every tested category stays within `epsilon_cat` of incumbent.
     3. **Tail-Stability Floor:** `stall_rate`, `escalation_rate`, and `worst_seed_score` do not degrade beyond floor.
     4. **Pareto Dominance + Deterministic Paired Bootstrap CI:** Seeded paired bootstrap (`2,000` resamples over `(task_id, seed)` pairs, `alpha = 0.05`) confirms statistically significant improvement on quality (`pass_rate` / `mean_verified_score` ↑) at non-worse cost, or significant reduction in `cost_usd` / `tool_calls` / `p50_wall_ms` (`>= min_relative_gain`) at non-inferior quality.
2. **4-Stage Promotion State Machine & Negative Memory (`src/swarmh/core/learning/lifecycle.py`, `retrieval.py`):**
   - Enforce `hypothesis` → `fork_anchor_verified` (Tier 1 + Tier 2 pass) → `canary` (Tier 3 Holdouts pass) → `promoted_default` (`>= min_canary_runs` live canary runs maintaining 5D non-inferiority/superiority; old default → `superseded`).
   - Every failed check transitions to `rejected` and records full 5D deltas + `failing_tier` + `failing_dimension` into `rsi_meta_verdicts` (**Negative Memory**).
   - `PriorRetriever` deterministically routes `canary_rate` (default `0.15`) of matching live runs to `canary`, `exploration_rate` (default `0.10`) to under-sampled exploration, and the remainder to `promoted_default`.
3. **Environment Fingerprinting & Drift Expiration (`src/swarmh/core/learning/drift.py`):**
   - Stamp every verified genome with `proven_environment` (`(harness_id, major.minor, model_id)`).
   - **Version Drift Demotion:** On `swarmhd` boot and `run.plan`, if active harness `major.minor` or `model_id` differs from `promoted_default`'s stamp, auto-demote `promoted_default` → `canary` (`reason="environment_version_drift"`).
   - **Live Performance Drift Rollback:** Post-run `LearningService.ingest` checks a rolling window (`W = 10` live runs) against certified lower confidence bounds; significant pass-rate drop, stall spike, or cost blowout auto-transitions the genome to `rolled_back` and restores the last clean `superseded` genome (or `genome:builtin_default_v1`).

#### Turbo-Strict Tests (M16)
- `tests/unit/test_pareto_5d_and_bootstrap.py`: tests all 5 rejection modes (`REJECTED_SAFETY`, `REJECTED_CATEGORY_REGRESSION`, `REJECTED_TAIL_STABILITY`, `REJECTED_DOMINATED`, `REJECTED_LOW_CONFIDENCE`) plus both quality-push and cost/tool-call-push Pareto wins.
- `tests/unit/test_staged_promotion_and_drift_expiration.py`:
  - Illegal stage skips raise `InvalidPromotionTransitionError`.
  - Bumping `agy 1.5 -> 1.6` or swapping `model` auto-demotes `promoted_default` → `canary` with an auditable `rsi_stage_transitions` row.
  - Injecting rolling live failures auto-rolls back `promoted_default` → `rolled_back` and restores the previous verified default.

#### Mandatory Docs & Git Gate (M16 DoD)
- Update `docs/architecture/learning-and-rsi.md`, finalize `docs/adr/0026-swarm-genome-meta-verifier-and-drift-expiration.md`, and update `CHANGELOG.md`.
- `uv run --no-sync task check` passes 0 errors; mark M16 `[x] done` in §0.1 and commit cleanly on `feat/m16-pareto-5d-staged-promotion-drift`.

---

### Milestone M17 — Meta-Swarm RSI Proposer ("Step 2"), Closed-Loop `swarmh rsi` CLI & Web Frontier UX

- **Git Branch:** `feat/m17-meta-swarm-proposer-rsi-cycle`

#### Deliverables
1. **Read-Only Proposer MCP Pack (`src/swarmh/assets/packs/rsi_proposer/`, `core/daemon/learning.py`):**
   - Tools exposed to proposer agents (with strict holdout redaction):
     - `rsi_failure_clusters`: aggregates failed, stalled, escalated, and high-token/tool-call runs by `(task_category, trajectory_signature, diagnostic_kind)` with phase marginals.
     - `rsi_memory_lookup`: returns both promoted winners and **rejected/rolled-back negative memory** (`rsi_meta_verdicts`) so dead-end edits are never repeated.
     - `rsi_validate_genome`: dry-runs schema + compatibility matrix + AST purity check on a candidate `genome.json` + plugin overlays.
2. **Meta-Swarm Proposer & Closed-Loop Runner (`src/swarmh/core/daemon/proposer.py`, `clients/cli/main.py`):**
   - Add `rsi` to `CONVENIENCE_COMMANDS` in `clients/cli/main.py`:
     - `swarmh rsi propose [--category CAT] [--session hc|fake] [--count 3]` — runs a bounded Swarm Harness meta-run (`metadata.run_kind="rsi_proposer"`, `metadata.rsi=false`, `decision="truth_wins"`) where `eval:deterministic` verifies schema, AST + subprocess plugin purity, and **hash deduplication against all prior `rsi_genomes` / `rsi_proposals`**, registering surviving candidates strictly at `stage="hypothesis"`.
     - `swarmh rsi verify <genome_id> [--session hc|fake]` — runs the Frozen Meta-Verifier across Tiers 1–3 and records stage transitions + verdicts.
     - `swarmh rsi cycle [--category CAT] [--session hc|fake]` — runs one budget-capped closed loop (`propose` → `verify` → stage update → Neon sync if enabled).
     - `swarmh rsi status | genomes | verdicts | rollback <genome_id>`.
3. **Web Cockpit RSI Frontier & Genomes View (`src/swarmh/clients/web/static/`):**
   - CSP-clean (`document.createElement` only!) view displaying the 5D Pareto frontier, active `Promoted Default` / `Canary` genomes per category, environment version stamps, and negative-memory verdict history.

#### Turbo-Strict Tests (M17)
- `tests/arch/test_meta_producer_not_evaluator.py`: AST + runtime authority guard proving proposer agents and `proposer.py` cannot write `fork_anchor_verified`, `canary`, or `promoted_default` stage transitions (only `MetaVerifier` can).
- `tests/integration/test_closed_rsi_cycle_e2e.py`: seeds failing/overspending runs + one rejected genome in negative memory → runs `rsi cycle` → asserts duplicate bad hash is vetoed, new genome passes AST gate → passes Tiers 1–3 5D Pareto gate → advances to `canary` → promotes to `promoted_default` after live canary window → replicates verdicts to mock Neon.
- `tests/e2e/test_rsi_cycle_hc_live.py` (`@pytest.mark.e2e`): executes `swarmh rsi cycle --session hc` with real `hc` proposer agents and real `hc` + `eval:deterministic` meta-verification on `anchors_core_v1`.

#### Mandatory Docs & Git Gate (M17 DoD)
- Update `docs/architecture/learning-and-rsi.md`, `docs/guides/mcp-and-tool-packs.md`, and `CHANGELOG.md`.
- `uv run --no-sync task check` and `uv run --no-sync task package:smoke` pass 0 errors; mark M17 `[x] done` in §0.1 and commit cleanly on `feat/m17-meta-swarm-proposer-rsi-cycle`.

---

### Milestone M18 — Explorer/Docs Parity Guard, Packaging Hardening & Final Live Sign-Off

- **Git Branch:** `feat/m18-explorer-parity-release-gate`

#### Deliverables
1. **In-Repo Architecture Explorer Parity (`docs/guides/swarm-explorer.html`, `README.md`):**
   - Update `docs/guides/swarm-explorer.html#architecture` with RSI scope badges (`RSI-evolvable`, `Frozen`, `Outside RSI`) and exact updated sub-module file paths & test references matching M12–M17 and the website's Architecture & RSI tabs.
2. **Executable Documentation Drift Guard (`tests/arch/test_explorer_doc_paths_exist.py`):**
   - Parses `components` in `docs/guides/swarm-explorer.html` and asserts every `src/swarmh/<path>` and `tests/<path>.py` referenced in the interactive architecture map physically exists on disk.
3. **Fresh-Venv Wheel Smoke Expansion (`scripts/smoke_install.py`):**
   - Exercises installed `swarmh`, `swarmhd`, `swarmh-mcp`, and `swarmh-front-mcp` binaries in an isolated temp `XDG_DATA_HOME` & `XDG_CONFIG_HOME`: verifies `swarmh telemetry status` (off by default), `swarmh front --help`, `swarmh rsi cycle --session fake`, and Mode-A `swarmh start` adoption.

#### Turbo-Strict Tests & Final Release Gate (M18 DoD)
- `uv run --no-sync task check` → 0 errors.
- `uv run --no-sync task package:smoke` → 0 errors.
- Live E2E verification (`uv run --no-sync task test:e2e` + live Neon sync test with `SWARMH_NEON_DATABASE_URL`) → 0 errors, zero skipped assertions.
- Update `README.md`, `CHANGELOG.md`, and mark M18 `[x] done` in §0.1 on `feat/m18-explorer-parity-release-gate`.
