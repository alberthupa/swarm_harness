# MCP, `swarmh_brief`, and Data-Driven Tool Packs

`swarmh` gives each spawned agent a clean, harness-neutral **agent surface**: typed MCP tools,
a live `swarmh_brief` tool that states what the current phase expects, and optional external
tool packs (`pack.yaml`) — while keeping the prompt focused on pure identity and the user's
objective.

For the internal hexagonal architecture and `.importlinter` boundaries, see
[docs/architecture/agent-surface.md](../architecture/agent-surface.md).

---

## Why MCP (`swarmh-mcp`) instead of shell-only CLI

Running `swarmh` CLI commands inside an agent's shell tool breaks down in sandboxed harnesses:

- **Codex (`workspace-write`):** blocks `AF_UNIX` `connect()` to `.swarmh/swarmhd.sock` with
  `EPERM` (`Operation not permitted`) while still allowing MCP servers to run outside the shell
  sandbox.
- **Antigravity (`agy --mode auto`):** running `swarmh` CLI via `BypassSandbox` incurs auto-mode
  approval overhead on every call, whereas a run-scoped plugin MCP server with `permissions.allow`
  executes directly in milliseconds.

`swarmh-mcp` is a thin stdio MCP bridge shipped alongside `swarmh` and `swarmhd`. When `swarmhd`
spawns a Tier A agent (`codex`, `agy`, `claude`, `opencode`), it automatically binds `swarmh-mcp`
using the agent's own `SWARMH_STATE_DIR`, `SWARMH_AUTH_FILE`, `SWARMH_RUN_ID`, and
`SWARMH_AGENT_ID` environment variables:

- **Authority-projected tool menu:** `tools/list` exposes *only* the primitives the bus's
  `AuthorityGuard` allows for `swarm_agent:<id>` in the current run state (respecting approval
  mode, locks, and overrides), plus `run_snapshot` and `swarmh_brief`.
- **Pre-bound `run_id`:** `run_id` is injected automatically by `swarmh-mcp`, so models never
  have to type or mistype `--run <run_id>`.
- **Zero stale binaries after upgrades:** `swarmhd` prepends its own Python bin directory to the
  agent's `PATH`, so bare `swarmh-mcp` always resolves to the daemon's own installation.

---

## Pulled phase contract (`swarmh_brief`) & turn lifecycle

Instead of stuffing long protocol prose into the initial prompt (which drifts as phases switch
from `independent_exploration` → `peer_review` → `synthesis`), the phase contract is **pulled**
from the read-only `agent.brief` gateway extension:

1. **`initialize.instructions`** — static participant norms + the current live phase brief.
2. **`swarmh_brief` tool** — returns the live phase (`independent_exploration`, `peer_review`,
   `synthesis`, etc.), active topology, peers, pending reviews, required MCP tool names, and a
   concise (≤ 15 lines) imperative checklist with zero shell verbs.
3. **`swarmh://run/<run_id>/brief` resource** — same live JSON brief for harnesses that read MCP
   resources.

When phases change or new candidate revisions land, Tier A agents receive a 1–2 line nudge
pointing to `swarmh_brief` / `candidate_approve` / `candidate_object`.

### Participant turn-yielding & coalescing
Incoming `<swarmh-message>` peer broadcasts and phase nudges are delivered via `hc` between
turns while the agent is idle. The bundled `participant` guidance instructs agents to:
- announce newly published or revised candidates via `message_send` (in `mesh`) or
  `blackboard_post`, and
- **end their turn** after acting instead of polling `run_snapshot` in a long loop.

If multiple messages arrive while an agent is busy (`WORKING`), `HcSessionAdapter` coalesces the
entire backlog into a single combined turn delivery (`---`-separated) as soon as the agent
returns to `IDLE`.

---

## Per-harness surface tiers

Every harness declares a 3-slot `SurfaceProfile` rendered by the shared `SurfaceRenderer`. All
generated files live strictly inside `$SWARMH_STATE_DIR/runs/<run_id>/agents/<agent_id>/surface/`
and are deleted on `teardown_trust` — `swarmh` never writes into your repository or user-global
harness config files (`~/.claude`, `~/.codex`, `~/.config/opencode`, `~/.gemini`).

| Harness | Tier | MCP delivery | Guidance delivery |
| --- | --- | --- | --- |
| `codex` | **Tier A** | `-c mcp_servers.<name>.command/args/env_vars=...` | MCP `initialize.instructions` + `-c developer_instructions=` |
| `agy` | **Tier A** | Run-scoped `.agents/plugins/swarmh/` (`plugin.json`, `mcp_config.json`, `rules/AGENTS.md`) via `--add-dir <surface_dir>` + `--settings <agy_settings.json>` (`permissions.allow`) | Plugin `rules/AGENTS.md` + MCP `initialize.instructions` |
| `claude` | **Tier A** | `--mcp-config <surface/mcp.json> --strict-mcp-config` | `--append-system-prompt-file <surface/guidance.md>` + MCP `instructions` |
| `opencode` | **Tier A** | `OPENCODE_CONFIG=<surface/opencode.json>` (`mcp` block) | `instructions` array in `opencode.json` + MCP `instructions` |
| `pi` | **Tier B** | None (`mcp_enabled=false`; uses `swarmh` CLI) | `--skill <surface/skill.md>` + `--append-system-prompt <surface/guidance.md>` |
| *unknown* | **Tier C** | None (`swarmh` CLI) | Inline prompt fallback |

---

## Verifying a harness with `swarmh doctor --surface`

Test real MCP tool discovery on your machine without touching any run or repo:

```bash
# Live probe: spawns the harness against an ephemeral probe MCP server
swarmh doctor --surface codex
swarmh doctor --surface agy
swarmh doctor --surface claude
swarmh doctor --surface opencode

# Offline render-only check (verifies SurfaceRenderer output + binary on PATH)
swarmh doctor --surface codex --no-live
```

A passing Tier A live probe prints `OK` with `initialize=True tools/list=True tools/call=True`
and deletes its temporary `doctor/` directory automatically.

---

## Data-driven tool packs (`pack.yaml`)

`swarmh` ships three built-in packs under `src/swarmh/assets/packs/`:
- **`participant`**: the standard participant surface (`swarmh-mcp` + `guidance/participant.md`).
- **`front_concierge`**: the operator-scoped Front Agent concierge surface (`swarmh-front-mcp` +
  `guidance/front_concierge.md`).
- **`rsi_proposer`**: the strictly read-only Meta-Swarm Proposer surface
  (`swarmh-mcp --rsi-proposer` + `guidance/rsi_proposer.md`), exposing `rsi_failure_clusters`,
  `rsi_memory_lookup`, and `rsi_validate_genome` with server-side holdout quarantine redaction
  and zero write/promotion tools (M17).

External MCP tool suites (e.g. Apify, Context7, internal APIs)
use the exact same `pack.yaml` format — no Python code required.

### Pack manifest format

```yaml
# pack.yaml
id: apify
version: "1"
description: Apify Actors (web scraping) as agent tools.
mcp_servers:
  apify:
    command: npx
    args: ["-y", "@apify/actors-mcp-server"]
    env:
      APIFY_TOKEN: { from_env: APIFY_TOKEN }   # reference, never a literal secret
guidance:
  - file: guidance/apify.md
requires:
  env: [APIFY_TOKEN]                           # missing -> skipped cleanly with warning
```

- **Secret hygiene:** `env` and `headers` support `{ from_env: VAR }` and `{ from_file: PATH }`.
  Values are resolved strictly at spawn time and are never written to `events.jsonl` or
  `resolved_settings` (only `env_keys` and pack `(id, version, command)` are recorded).
- **Missing prerequisites:** if an env var listed under `requires.env` is unset, the pack is
  skipped with a warning instead of failing the run.

### Three resolution roots (highest precedence first)

1. **Inline in run config** (`swarm.yaml` → `tools:`):
   ```yaml
   tools:
     apify:
       version: "1"
       mcp_servers:
         apify:
           command: npx
           args: ["-y", "@apify/actors-mcp-server"]
           env:
             APIFY_TOKEN: { from_env: APIFY_TOKEN }
       requires:
         env: [APIFY_TOKEN]
   ```
2. **State directory** (`$SWARMH_STATE_DIR/packs/<id>/pack.yaml`) — installed without upgrading
   `swarmh`:
   ```bash
   swarmh pack add /path/to/apify-pack
   swarmh pack add https://github.com/org/apify-pack
   swarmh pack list
   ```
3. **Bundled wheel assets** (`src/swarmh/assets/packs/<id>/pack.yaml`) — updated automatically
   when upgrading `swarmh`.

*(Advanced: Python packages may also register packs via the `[project.entry-points."swarmh.tool_packs"]` entry-point group.)*

---

## Sandboxed CLI fallback diagnostics

If a sandboxed shell command invokes `swarmh` directly and the OS sandbox blocks `connect()` on
`swarmhd.sock` with `EPERM`/`EACCES`, `swarmh` exits immediately with code `2` and reports:

```text
swarmh: cannot connect to swarmhd at …/swarmhd.sock: permission denied (Operation not permitted); your sandbox may be blocking Unix domain sockets (use swarmh MCP tools or permission_profile=full_access)
```

It will never misreport the daemon as stopped or attempt to spawn a nested `swarmhd`.
