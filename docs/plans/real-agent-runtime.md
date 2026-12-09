# Real-Agent Runtime Enablement — Task Aim & Verification Checklist

- **Branch:** `feat/real-agent-runtime`
- **Date:** 2026-12-08
- **ADR:** [ADR 0022](../adr/0022-real-agent-runtime-and-harness-drivers.md)

## Aim

Make Swarm Harness **actually spawn, drive, observe, and stop real coding agents** (`codex`, `claude`, `agy`, `opencode`, `pi`) over `hc` from any working directory via the `swarm` CLI and `swarmd` daemon — closing the gap between the fake-backed test suite and real local execution.

Specifically, a user standing in any project directory (e.g. `~/Projects/sth`) must be able to:

1. Create a run (`swarm new "<aim>"`) that records the current working directory.
2. Start real agents on that run in one ergonomic step (`swarm start <run-id> --agent codex [--agent claude ...]`) — or step-by-step via the existing `objective.*` / `config.*` primitives — without hitting missing-driver errors.
3. Have `swarmd` launch real interactive agent sessions through `hc` with:
   - Concrete `HarnessDriverPort` implementations for all five supported harnesses (`codex`, `claude`, `agy`, `opencode`, `pi`), plus `FakeHarnessDriver` registrations in `--session fake` mode.
   - Workspace trust handling where required (`codex` trust journal, `agy` trusted-workspaces journal) and clean teardown on stop/exit.
   - Real evaluators (`eval:shell`, `eval:document`), git multi-tree workspace (`GitWorkspaceAdapter`), and local health checkers wired into `LocalSwarmd`.
4. Have each spawned agent receive the task and know how to report back to `swarmd` as its authenticated `swarm_agent:<agent_id>` principal (via per-agent 0600 tokens and `SWARM_STATE_DIR` / `SWARM_TOKEN` / `SWARM_RUN_ID` / `SWARM_AGENT_ID` environment variables), without ever spoofing `user` or bypassing `CommandBus`.
5. Observe live agent `session_id` and session state transitions (`starting` → `idle` / `working` / `blocked` / `exited`) in `swarm snapshot`, `swarm events --follow`, `swarm tui`, and `swarm web` via a live `SessionPort.subscribe()` event pump in `LocalSwarmd`, and attach directly with `hc attach <session_id>`.
6. Send follow-up messages / directives (`swarm agent.send`, `swarm message.post`, interaction directives) without deadlocking `swarmd` while an agent is booting or mid-turn (non-blocking turn-gated delivery).
7. Terminate the run (`swarm run.terminate`) and have `swarmd` cleanly stop and remove the `hc` sessions and release trust leases.

## Non-goals (out of scope for this branch)

- Autonomous LLM-powered intake planner (D6 intake remains explicit via primitives or `swarm start`).
- Remote / non-loopback web cockpit exposure or Windows named-pipe transport.
- Publishing the GitHub release / changing repository visibility.

## Verification Checklist (how to check this task)

- [x] **Architecture & quality gate green:** `uv run task check` passes with zero weakened guards (all 17 import-linter contracts including the 4 new harness adapters as independent leaves, all 49 arch tests, core, integration, and event-contract suites).
- [x] **Packaging smoke green:** `uv run task package:smoke` passes.
- [x] **Driver contract conformance:** All 5 real harness drivers (`codex`, `claude`, `agy`, `opencode`, `pi`) pass deterministic launch-resolution, capability-descriptor, and trust-lease contract tests without calling live LLMs.
- [x] **Local daemon wiring & event pump:** Integration tests (`tests/integration/test_real_daemon_wiring.py`) prove `LocalSwarmd` wires drivers/evaluators/workspace/health checkers, mints per-agent 0600 tokens (`SWARM_AUTH_FILE` / `SWARM_TOKEN`) bound to `Actor(SWARM_AGENT, agent_id)`, pumps `SessionPort.subscribe()` events into the roster projection (`session_id` + status), and drives `swarm start` end-to-end on fakes.
- [x] **Configurable default roster & JSON/YAML config:** `swarm start <run-id>` defaults to 3 `opencode` agents running `openrouter/~deepseek/deepseek-flash-latest`, and supports full customization via `--count`/`-n`, `--harness`, `--model`, `--effort`, `--agent`, `--agents-json`, or `--config <file.yaml|file.json>`. Documented with tested examples in [docs/runbooks/minimum-run.md](../runbooks/minimum-run.md).
- [x] **Real live agent runs (end-to-end from separate directories):**
  - **Codex (1 agent):** Verified live in `/tmp/sh-live-verify-*` with `swarm start <run-id> --agent bo:codex:gpt-6.2-sol:low`: spawned `t15c`, solved `input.txt` (`186276`), posted `hypothesis.added` + `blackboard.posted` as `swarm_agent:bo`, cleaned up on `run.terminate`.
  - **Default 3× OpenCode DeepSeek (`swarm start <run-id>`):** Verified live in `/tmp/sh-live-3oc-*` with zero extra flags: spawned `opencode-1`/`2`/`3` (`t15m`, `t15n`, `t15p`) on `openrouter/~deepseek/deepseek-flash-latest`, all 3 synced live `session_id`s, solved `input.txt` (`186276`) in ~14s, posted as `swarm_agent:opencode-{1,2,3}`, and were cleanly stopped/removed on `run.terminate`.
