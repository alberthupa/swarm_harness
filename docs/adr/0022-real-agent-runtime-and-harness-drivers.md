# ADR 0022 — Real-Agent Runtime Wiring, Harness Drivers, and Live Session Pump

- **Status:** Accepted
- **Date:** 2026-12-08
- **Branch / Scope:** `feat/real-agent-runtime` (arch_summary.md §10.6–10.8, §14)

## Context

Through M11, every plane, plugin, client, and the `HcSessionAdapter` / `CodexHarnessDriver` adapters were implemented and verified in isolation or against fakes. However, running `swarmd` as a real CLI user (`--session hc`) could not yet spawn real agents because:

1. `LocalSwarmd` (`core/daemon/serve.py`) constructed `SwarmDaemon` with `drivers=None`, `evaluators=None`, `workspace=None`, and `health_checkers=None`, causing `agent.spawn` to fail immediately with `No HarnessDriverPort registered`.
2. Only `harness_codex` and `harness_fake` implemented `HarnessDriverPort`; `harness_claude`, `harness_agy`, `harness_opencode`, and `harness_pi` were empty stubs.
3. `LocalSwarmd` did not subscribe to `SessionPort.subscribe(run_id)`, so live `hc` session IDs and state transitions (`idle`, `working`, `blocked`, `exited`) never reached `AgentManager.ingest_session_event()` or the roster projection.
4. Spawned agents had no `swarm_agent` authentication token or `SWARM_*` environment variables to call back into `swarmd` via `swarm` CLI primitives.
5. `agent.send` and `MessageRouter` dispatched `session.send` effects with `wait_until_idle=True` and no timeout, which blocks `CommandBus` and `ControlGateway.runtime_lock` whenever a real `hc` terminal is booting or mid-turn.
6. `swarm new` left runs in `draft` without recording `working_dir` or offering a single-command startup path.

## Decision

### 1. Concrete `HarnessDriverPort` adapters for all five harnesses

Implement thin, independent leaf adapters (each added to `.importlinter`'s `adapters-are-independent-leaves` contract):

- `adapters/harness_codex` (`CodexHarnessDriver`, existing — with `CodexTrustJournal`).
- `adapters/harness_claude` (`ClaudeHarnessDriver` — `claude --model ... --effort ...` with permission profiles `default`, `read_only`, `workspace_write`, `auto_workspace`, `full_access`, optional `--append-system-prompt` and positional `task_prompt`).
- `adapters/harness_agy` (`AgyHarnessDriver` — `agy --model ... --effort ...` with permission profiles and a journaled workspace trust adapter for `~/.gemini/antigravity-cli/settings.json` mirroring `CodexTrustJournal`).
- `adapters/harness_opencode` (`OpenCodeHarnessDriver` — `opencode --mini --model ...` with `--auto` for permissive profiles and `--prompt`).
- `adapters/harness_pi` (`PiHarnessDriver` — `pi --model ... --thinking ...` with `--append-system-prompt` and positional `task_prompt`).

Each driver exposes a `HarnessCapabilityDescriptor`, resolves model aliases (`"default"` → harness default model), records full `ResolvedLaunchSettings`, and passes a shared driver conformance suite.

### 2. Full adapter wiring in `LocalSwarmd`

`LocalSwarmd` (`core/daemon/serve.py`, the composition root) wires:

- **Drivers:** all 5 real drivers when `session == "hc"`, and `FakeHarnessDriver` instances for `codex`, `claude`, `agy`, `opencode`, `pi`, and `fake` when `session == "fake"` (so `--session fake` can dry-run real configs too).
- **Evaluators:** `ShellEvaluatorAdapter("eval:shell")` and `DocumentEvaluatorAdapter("eval:document")` (plus `FakeEvaluatorAdapter("eval:fake")` in fake mode).
- **Workspace:** `GitWorkspaceAdapter(self.paths.workspaces)` in `hc` mode and `FakeWorkspaceAdapter()` in `fake` mode.
- **Health checkers:** `LocalHealthChecker(driver, session_port, probe=True)` per driver with `require_preflight=False` by default (opt-in via `swarmd --require-preflight`), so `health.check` works on demand without blocking quick starts.

### 3. Live `SessionPort` event pump

`LocalSwarmd` maintains a lightweight per-run subscription manager (`_SessionEventPump`):

- Starts a daemon thread calling `session_port.subscribe(run_id)` whenever a run spawns an agent (and on daemon boot for active recovered runs).
- Translates both initial `SNAPSHOT` terminals and live `CREATED` / `STATUS` / `FINISHED` / `LOST` / `RESTARTED` / `LIMIT` events into `agent_manager.ingest_session_event()` under `gateway.runtime_lock`.
- Closes the subscription when `run.terminated` commits or `LocalSwarmd.close()` runs.

### 4. Per-agent token binding (`SWARM_TOKEN`)

To let real agents invoke `swarm` primitives under their own cryptographic `Actor(SWARM_AGENT, agent_id)` identity (arch §8.1) without filesystem writes outside `adapters/`:

- `ControlGateway.register_principal(token, actor)` allows the composition root to bind agent tokens dynamically under lock.
- `LocalSwarmd` passes an agent-env callback to `SessionSpawnEffectDispatcher` that mints/reads `<state_dir>/tokens/agents/<agent_id>.token` via `adapters.control_socket.read_or_create_token` (0600), registers `Actor(ActorKind.SWARM_AGENT, agent_id)` on the gateway, and injects `SWARM_STATE_DIR`, `SWARM_AUTH_FILE` (chosen without `TOKEN`/`KEY`/`SECRET` so harnesses like Codex do not scrub it from shell subshells), `SWARM_TOKEN`, `SWARM_RUN_ID`, and `SWARM_AGENT_ID` into the spawned process environment.
- `clients/cli/main.py` defaults `--token` to `SWARM_TOKEN` or `SWARM_AUTH_FILE` (falling back to `user.token`).

### 5. Non-blocking turn-gated sends & `working_dir` propagation

- `AgentManager._handle_agent_send`, `_continuation_effect`, and `MessageRouter` dispatch `session.send` effects with `wait_until_idle=False` so `HcSessionAdapter` delivers immediately when idle and queues asynchronously on its turn-drain thread when booting or mid-turn, never deadlocking `CommandBus` or `ControlGateway.runtime_lock`.
- `swarm new` defaults `working_dir` to `os.getcwd()` (overridable via `--working-dir`), and `AgentManager._with_view_cwd` falls back to `run_state.working_dir` when no workspace tree view or explicit `options.cwd` is set.
- When `ObjectiveManager` spawns agents from an approved config, it injects concise swarm CLI instructions (`SWARM_RUN_ID`, `SWARM_AGENT_ID`, `swarm` commands) into `system_prompt` (unless already provided) and passes an initial `task_prompt` when none is set so interactive CLIs begin working immediately upon boot.

### 6. `swarm start` CLI convenience

Add `swarm start <run-id>` (registered in `CONVENIENCE_COMMANDS`) as a thin client convenience that submits `objective.propose` (if needed), `config.propose`, `objective.approve`, and `config.approve` strictly through `ControlGateway`. It never bypasses the bus or embeds core logic.

## Consequences

- Real multi-agent runs work end-to-end from any directory with zero manual boilerplate.
- All hexagonal boundaries, import-linter contracts, filesystem-mutation guards, and registry-parity guards remain intact and strengthened (4 new independent adapter leaves).
- Existing fake-based tests continue to run deterministically with zero live LLM calls.
