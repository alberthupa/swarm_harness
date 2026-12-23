# Agent Surface & MCP Architecture

This document describes the architecture of the `swarmh` agent surface implemented from
the unified agent surface design: authority-projected
MCP menus, the `swarmh-mcp` stdio bridge, data-driven tool packs, the 3-slot `SurfaceProfile` +
shared `SurfaceRenderer`, and the pulled `agent.brief` phase contract.

---

## Separation of concerns

| Role | Owner | Module(s) |
| --- | --- | --- |
| **Projection** (what an agent may call) | Kernel + API | `core/domain/registry.py` (`tool_name`), `core/kernel/bus.py` (`CommandBus.authorize_spec`), `core/api/mcp.py` (`McpMapping.tools_for`) |
| **Selection** (which servers + guidance a run gets) | Surface adapter + Daemon | `adapters/surface/packs.py` (`PackStore`), `assets/packs/{participant,front_concierge}/`, `core/daemon/{serve,front}.py` (`_build_agent_surface`, `FrontAgentService`) |
| **Rendering** (how a harness receives it) | Surface adapter + Harness drivers | `core/domain/surface.py`, `adapters/surface/renderer.py` (`SurfaceRenderer`), `adapters/harness_*/driver.py` |
| **Phase contract** (what the protocol expects now) | Execution plane + Plugins | `plugins/interaction/*` (`brief_for`), `core/planes/execution/interaction_engine.py`, `core/daemon/serve.py` (`agent.brief`) |
| **Agent & Front transport** (stdio MCP bridges) | Client | `clients/agent_tool/mcp_server.py` (`swarmh-mcp`), `clients/operator/mcp_server.py` (`swarmh-front-mcp`) |
| **Verification** (live MCP probe) | Surface adapter + CLI | `adapters/surface/probe_mcp.py`, `adapters/surface/doctor.py`, `clients/cli/main.py` (`swarmh doctor --surface`) |

---

## Hexagonal & `.importlinter` boundaries

All 17 contracts in [.importlinter](../../.importlinter) and all AST guards in
[test_architecture_guards.py](../../tests/arch/test_architecture_guards.py) are preserved:

1. **Domain purity (`core/domain/surface.py`):** pure frozen dataclasses (`AgentSurface`,
   `McpServerSpec`, `GuidanceDoc`, `AgentIdentity`, `PackRecord`, `SurfaceProfile`, `SurfaceSlot`,
   `RenderedSurface`, `SurfaceTier`). Zero filesystem, YAML, or subprocess imports.
2. **Single authority predicate (`CommandBus.authorize_spec`):** builds a synthetic `Envelope`
   using literal probe IDs (`EnvelopeId("auth_probe")`, `CommandId("auth_probe")`) and calls
   `AuthorityGuard.authorize()` against the run's live `AuthorityStateView`. `McpMapping.tools_for`
   never implements a parallel permission check.
3. **Shared surface helper (`adapters/surface/`):** sits in `adapters/` **outside** the
   mutually-independent leaf adapter list, importing only `swarmh.core.domain` + stdlib/PyYAML.
   Because `test_only_adapters_mutate_the_filesystem`, `test_only_adapters_probe_the_host_for_health`,
   and `test_only_adapters_import_subprocess_pty_or_fcntl` restrict filesystem writes, `shutil`,
   and `subprocess` to `adapters/`, all surface file materialization, pack installation (`pack add`),
   and live doctor probes live cleanly inside `adapters/surface/`.
4. **Client wire isolation (`clients/agent_tool/`):** `AgentMcpServer` imports only `swarmh.sdk`
   (`SwarmClient`, `RpcError`). `core/daemon` never imports `clients/`; it references `swarmh-mcp`
   as a bare command name resolved via `PATH`, which `LocalSwarmd._agent_spawn_env` prepends with
   `Path(sys.executable).parent`.

---

## Spawn & teardown lifecycle

```mermaid
sequenceDiagram
    participant Daemon as LocalSwarmd
    participant Packs as PackStore (adapters/surface)
    participant Driver as HarnessDriver + SurfaceRenderer
    participant Agent as Harness Process
    participant Bridge as swarmh-mcp (stdio)
    participant GW as ControlGateway (swarmhd.sock)

    Daemon->>Packs: build_surface(run_id, agent_id, peers, cwd, aim, tools)
    Packs-->>Daemon: AgentSurface (participant + state_dir + inline packs)
    Daemon->>Driver: resolve_launch(HarnessLaunchRequest(..., surface=...))
    Driver->>Driver: SurfaceRenderer.render(SURFACE_PROFILE, surface)
    Note over Driver: Writes run-scoped files strictly under<br/>$SWARMH_STATE_DIR/runs/<run>/agents/<id>/surface/
    Daemon->>Agent: hc terminal.run (argv + SWARMH_* env + PATH)
    Agent->>Bridge: spawn stdio MCP server (outside shell sandbox)
    Bridge->>GW: connect swarmhd.sock + session.hello(agent_token)
    Bridge->>GW: agent.brief + tools/list(run_id, prebind_run_id=true)
    Agent->>Bridge: tools/call(candidate_publish | swarmh_brief | run_snapshot)
    Bridge->>GW: command.submit / agent.brief / run.snapshot
    Note over Daemon,Driver: On agent.kill / run.terminate -> teardown_trust() deletes surface/
```

---

## Honesty & secret hygiene invariants

- **`mcp_enabled` honesty:** `ResolvedLaunchSettings.mcp_enabled` is `True` if and only if
  `SurfaceRenderer.render()` actually materialized MCP server configuration into `argv_extra`,
  `env_extra`, or `files`. Harnesses without MCP (`pi`) always record `mcp_enabled=False`.
- **No repo or global config mutation:** `SurfaceRenderer` only writes inside
  `$SWARMH_STATE_DIR/runs/<run_id>/agents/<agent_id>/surface/` (or `$SWARMH_STATE_DIR/front/surface/`
  for the `hc`-hosted Front Agent) with `0700` dir / `0600` files, and `teardown_trust()` /
  `FrontAgentService.stop()` removes that directory on stop/kill.
- **Front Agent surface isolation & `AgyHarnessDriver` Neon resolution (M13, ADR 0025):**
  `FrontAgentService` builds an isolated surface from the bundled `front_concierge` pack
  (`include_default_participant=False`) wiring `swarmh-front-mcp` strictly with
  `SWARMH_AUTH_FILE=operator.token` (never `user.token`). `AgyHarnessDriver` maps
  `model="neon"` + `effort` onto the live `agy` Neon model IDs (`gemini-4-neon-low`,
  `gemini-4-neon-medium`, `gemini-4-neon-high`, `gemini-4-neon-xhigh`) and passes `--effort`.
- **No secrets in logs or projections:** `McpServerSpec.to_metadata_dict()` and `PackRecord` emit
  only `env_keys`, `env_vars`, and `header_keys` — never secret values.
- **Turn-gated delivery coalescing:** `HcSessionAdapter._drain_queued_sends()` merges queued
  messages/nudges received while `state == WORKING` into a single `terminal.send` batch on the
  next `IDLE` transition, preventing multi-turn backlog storms.
