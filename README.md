# Swarm Harness

Swarm Harness gives a group of heterogeneous coding agents an objective, lets a
human observe and steer their work, and carries lessons from one run to the next.
It adds an outer loop around individual agent harnesses (`claude`, `codex`,
`agy`, `opencode`, `pi`) so a swarm can communicate, collaborate, decide,
evaluate, and adapt through a common set of primitives.

Open source (Apache-2.0), free to use. Linux and macOS; Windows via WSL 2.

## Install

```bash
uv tool install "git+https://github.com/alberthupa/swarm_harness@v0.1.0"
swarm --session fake daemon start --web-port 0   # try it without any agent harness
swarm new "try swarm harness"
swarm web                                        # web cockpit (define, start, watch, stop runs); or `swarm tui <run-id>`
```

Real runs need [`hc`](docs/runbooks/install.md#prerequisites) and the agent harness CLIs you
want in the swarm, each logged in natively. See the [install guide](docs/runbooks/install.md),
[credentials](docs/runbooks/credentials.md) and the [changelog](CHANGELOG.md).

## Start here

- [swarm-harness-project.md](swarm-harness-project.md) — product brief and aims.
- [arch_summary.md](arch_summary.md) — final architecture (authoritative design).
- [project.md](project.md) — implementation plan, milestones, and agent handoff.

## Documentation

- [docs/architecture/module-map.md](docs/architecture/module-map.md) — package layout, ports, and enforced hexagonal boundaries.
- [docs/architecture/command-bus.md](docs/architecture/command-bus.md) — primitive registry, authority guard, command bus pipeline, and event log.
- [docs/architecture/persistence-and-replay.md](docs/architecture/persistence-and-replay.md) — `StoragePort` adapters (in-memory & SQLite/`events.jsonl`), rebuildable projections, replay/reconnect, and restart reconciliation.
- [docs/architecture/sessions-and-harnesses.md](docs/architecture/sessions-and-harnesses.md) — `SessionPort`, `FakeSessionAdapter`, `hc` framed JSON-RPC adapter, resolved launch settings recording, and `CodexHarnessDriver`.
- [docs/architecture/execution-plane.md](docs/architecture/execution-plane.md) — `AgentManager`, `TopologyService` (9 topologies), `MessageRouter`, `SharedStateService`, `InteractionProtocolEngine` + plugins, and `SwarmExecutionDaemon` trust lifecycle.
- [docs/architecture/control-and-evaluation-planes.md](docs/architecture/control-and-evaluation-planes.md) — `KernelScheduler`, `ObjectiveManager` (D6 intake), `ControlPolicyEngine` + plugins, `DecisionEngine` + plugins (`truth_wins` invariant), `EvaluationGateway` + fake/shell clean-room evaluators, `LifecycleManager`, and `SwarmDaemon`.
- [docs/architecture/control-api.md](docs/architecture/control-api.md) — control API (framed JSON-RPC over a local socket or a loopback WebSocket, reconnect), `swarm` CLI, cockpit TUI, web cockpit, operator agent, approval gates; generated [primitive reference](docs/reference/primitives.md).
- [docs/architecture/learning-and-rsi.md](docs/architecture/learning-and-rsi.md) — run ledger, evidence-gated RSI, `swarm bench`.
- [docs/architecture/health-limits-recovery.md](docs/architecture/health-limits-recovery.md) — preflight health, staleness and recovery ladder, provider limits, crash recovery and what happens to runs after a `swarmd` restart.
- [docs/architecture/workspace-and-git-forest.md](docs/architecture/workspace-and-git-forest.md) — per-run git forest and agent worktrees.
- [docs/runbooks/install.md](docs/runbooks/install.md) — install, verify, first run, web cockpit; [minimum-run.md](docs/runbooks/minimum-run.md) — shortest real-agent run from the CLI or the browser, reviewing results, stopping; [credentials.md](docs/runbooks/credentials.md).
- [docs/guides/termination.md](docs/guides/termination.md) — when to stop a run, how acceptance works, stop options, and control-policy examples (`rule_table`, `static`, `hybrid`).
- [docs/BACKLOG.md](docs/BACKLOG.md) — tracked follow-up improvements from real-agent runs.
- [docs/adr/0001-record-architecture-decisions.md](docs/adr/0001-record-architecture-decisions.md) — Architecture Decision Records (`docs/adr/`).
- [docs/runbooks/dev.md](docs/runbooks/dev.md) — local setup, `task check` usage, and contributor workflow.

## For contributors and agents

Work is organized into milestones M0–M11 in [project.md](project.md). Before
starting, read the locked decisions and the "How to work" sections. A fresh agent
can be pointed directly at [project.md](project.md) at any milestone boundary.

The single quality gate is:

```bash
task check
```

It must be green before any milestone is closed. See [project.md](project.md) §3.

## Status

v0.1.0 release candidate: M0–M10 complete and reviewed; M11 (web sibling, packaging, release)
implemented and checker-approved, with the `v0.1.0` tag still to be cut. Since M11: the real-agent
runtime (`swarm start`, all five harness drivers, [ADR 0022](docs/adr/0022-real-agent-runtime-and-harness-drivers.md)),
the default adaptive `rule_table` control policy, and the web cockpit as a full front end (run
tabs, results, control plane, blackboard, launch form, stop buttons). See the status board in
[project.md](project.md) §2, the [changelog](CHANGELOG.md) and
[docs/releases/v0.1.0.md](docs/releases/v0.1.0.md).

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
