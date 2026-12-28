# Swarm Harness (`swarmh`)

[![CI](https://github.com/alberthupa/swarm_harness/actions/workflows/ci.yml/badge.svg)](https://github.com/alberthupa/swarm_harness/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green.svg)](LICENSE)

**Swarm Harness (`swarmh`)** is a local-first, hexagonal outer-loop runtime for coordinating
swarms of heterogeneous coding agents (`claude`, `codex`, `agy`, `opencode`, `pi`).

It gives a group of agents a shared objective, enforces communication topologies and authority
boundaries through a single event-sourced command bus, evaluates results with a deterministic
clean-room verifier, lets a human observe and steer live from the CLI, TUI, or web cockpit, and
carries evidence-backed lessons across runs.

Open source (Apache-2.0). Linux and macOS; Windows via WSL 2.

---

## Key Capabilities

- **One core, one audited write path:** `swarmhd` owns the outer loop. Every action — from a
  human, operator agent, control policy, or swarm participant — passes through `CommandBus`
  (validation, authority guard, approval gates, atomic SQLite + `events.jsonl` commit).
- **Five pluggable swarm dimensions:** Topology (`isolated`, `star`, `hierarchy`, `mesh`,
  `blackboard`, `linear`, `sparse`, `hybrid`), interaction protocol, decision protocol,
  evaluation, and control policy (`rule_table`, `static`, `hybrid`) — reconfigurable mid-run.
- **Unified MCP agent surface:** Spawned agents receive authority-projected tools over
  `swarmh-mcp` (auto-reconnecting, idempotently retrying stdio bridge), pulled phase briefs
  (`swarmh_brief`), and data-driven tool packs (`pack.yaml`).
- **Deterministic verifier & truth-wins firewall:** Clean-room, snapshot-pinned verification
  checks (`file`, `json`, `csv`, `markdown`, `text`, `script.run`) with mid-run progress
  checkpoints and authoritative decision gating.
- **Replay, fork, and closed-loop RSI:** Scrub any run to any sequence number, auto-snapshot
  landmark git bundles into the global XDG learning home (`~/.local/share/swarmh/`), evolve
  6-layer `SwarmGenome` configurations (plus sandboxed pure Python Option-B overlays), verify
  candidates across a 3-tier Frozen Meta-Verifier (`forks`, `anchors_core_v1`, quarantined
  `holdouts`) with 5D Pareto + paired bootstrap gating, 4-stage promotion, and automatic version
  / live performance drift expiration (`swarmh rsi`, `swarmh bench`).
- **Live dual-mode RSI intake & `hc` Front Agent:** `swarmh start --intake fast|agent|off`
  applies promoted defaults to unset fields with provenance tags or hands setup and monitoring
  to an operator-scoped `hc`-hosted Front Agent (`swarmh front`, `swarmh-front-mcp`).
- **Switchable zero-dependency Neon telemetry:** Off by default with zero outbound network
  calls; opt in globally via `swarmh telemetry enable` with `~/.config/swarmh/.env`.
- **Three sibling clients over one JSON-RPC API:** `swarmh` CLI, terminal cockpit (`swarmh tui`),
  and loopback web cockpit (`swarmh web`, including the **Front Agent** drawer and **RSI
  Frontier** view).

---

## Quickstart

Install `swarmh`, `swarmhd`, `swarmh-mcp`, and `swarmh-front-mcp` using [`uv`](https://docs.astral.sh/uv/):

```bash
uv tool install "git+https://github.com/alberthupa/swarm_harness"
```

Try it immediately in deterministic fake mode (no agent harnesses required):

```bash
swarmh --session fake daemon start --web-port 0
swarmh new "try swarmh"
swarmh web    # opens the web cockpit (or run `swarmh tui <run-id>`)
```

For real multi-agent runs, install [`hc`](docs/runbooks/install.md#prerequisites) and the agent
harness CLIs you want in your swarm (each logged in natively), then verify wiring with:

```bash
swarmh doctor --surface codex
swarmh doctor --surface agy
```

See the [install guide](docs/runbooks/install.md), [minimum runbook](docs/runbooks/minimum-run.md),
and [credentials guide](docs/runbooks/credentials.md).

---

## Architecture at a Glance

```mermaid
flowchart LR
  subgraph Clients["Clients (one JSON-RPC API)"]
    CLI["swarmh CLI"]
    TUI["Cockpit TUI"]
    WEB["Web Cockpit (127.0.0.1)"]
    MCP["swarmh-mcp (per agent)"]
  end

  subgraph Core["swarmhd (Hexagonal Event-Sourced Core)"]
    GW["ControlGateway"]
    BUS["CommandBus + AuthorityGuard"]
    LOG["SQLite + events.jsonl"]
    PLANES["Execution / Control / Evaluation Planes"]
  end

  subgraph Ports["Driven Adapters"]
    HC["hc SessionPort (claude, codex, agy, opencode, pi)"]
    GIT["Git Forest Workspace"]
    VER["Deterministic Verifier"]
  end

  CLI & TUI & WEB & MCP --> GW --> BUS --> LOG
  BUS <--> PLANES
  PLANES --> HC & GIT & VER
```

---

## Documentation

### Guides & Runbooks
- [Install Guide](docs/runbooks/install.md) — prerequisites, installation, verification, web cockpit
- [Project & Global Telemetry Setup](docs/guides/project-and-telemetry-setup.md) — GitHub install/reinstall, new local project setup, `~/.config/swarmh/.env` & multi-machine Neon sync
- [Minimum Runbook](docs/runbooks/minimum-run.md) — shortest real-agent run from CLI or browser
- [Credentials](docs/runbooks/credentials.md) — how native harness authentication works
- [MCP & Tool Packs](docs/guides/mcp-and-tool-packs.md) — `swarmh-mcp`, `swarmh_brief`, `pack.yaml`, `swarmh doctor --surface`
- [Dimensions & Hierarchies](docs/guides/dimensions-and-hierarchies.md) — orchestrators/leads, hierarchical delegation, compatibility matrix
- [Termination & Control Policies](docs/guides/termination.md) — stopping runs, acceptance, `rule_table` / `static` / `hybrid`
- [Swarm Explorer](docs/guides/swarm-explorer.html) — offline interactive HTML explorer for configurations, permissions, and architecture
- [Website & Cloudflare Management](docs/runbooks/website.md) — `site/` layout, local preview, and Cloudflare Pages deployment for `swarmharness.dev`

### Architecture & Reference
- [Architecture Overview](docs/architecture/overview.md) — authoritative system design
- [Module Map](docs/architecture/module-map.md) — package layout, ports, and `.importlinter` boundaries
- [Command Bus](docs/architecture/command-bus.md) — primitive registry, authority guard, event log
- [Primitive Reference](docs/reference/primitives.md) — generated from `primitives.yaml`
- [Persistence & Replay](docs/architecture/persistence-and-replay.md) — SQLite + `events.jsonl`, projections, crash recovery
- [Sessions & Harnesses](docs/architecture/sessions-and-harnesses.md) — `SessionPort`, `hc` framed JSON-RPC, harness drivers
- [Agent Surface](docs/architecture/agent-surface.md) — authority-projected MCP menus and 3-slot `SurfaceRenderer`
- [Execution Plane](docs/architecture/execution-plane.md) — topologies, routing, shared state, interaction protocols
- [Control & Evaluation Planes](docs/architecture/control-and-evaluation-planes.md) — scheduler, policies, decisions, truth firewall
- [Deterministic Verifier](docs/architecture/deterministic-verifier.md) — pure check engine, checkpoints, decision gating
- [Control API](docs/architecture/control-api.md) — wire protocol, CLI, TUI, web cockpit, operator agent
- [Health, Limits & Recovery](docs/architecture/health-limits-recovery.md) — preflight checks, staleness watchdog, fallback ladders
- [Workspace & Git Forest](docs/architecture/workspace-and-git-forest.md) — per-run git worktrees and bundling
- [Learning & RSI](docs/architecture/learning-and-rsi.md) — run ledger, evidence-gated RSI, `swarmh bench`
- [Architecture Decision Records](docs/adr/0001-record-architecture-decisions.md) (`docs/adr/`)

---

## Contributing & Community

- [Contributing Guide](CONTRIBUTING.md) and [Developer Runbook](docs/runbooks/dev.md)
- [Changelog](CHANGELOG.md) and [Release Notes](docs/releases/v0.1.0.md)
- [Security Policy](SECURITY.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
