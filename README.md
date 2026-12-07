# Swarm Harness

Swarm Harness gives a group of heterogeneous coding agents an objective, lets a
human observe and steer their work, and carries lessons from one run to the next.
It adds an outer loop around individual agent harnesses (`claude`, `codex`,
`agy`, `opencode`, `pi`) so a swarm can communicate, collaborate, decide,
evaluate, and adapt through a common set of primitives.

Open source, cross-platform (Linux, macOS, Windows), free to use.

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
- [docs/architecture/control-api.md](docs/architecture/control-api.md) — M8 control API (framed JSON-RPC over a local socket, reconnect), `swarm` CLI, cockpit TUI, operator agent, approval gates; generated [primitive reference](docs/reference/primitives.md).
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

Active development: M0–M5 complete and reviewed (`M5` reviewed `PASS-WITH-NITS` in [M5-check.md](progress/checks/M5-check.md), with all nits #1/#3/#4/#5 fixed and #2 decided in [ADR 0008](docs/adr/0008-supervised-mode-gating-and-lock-semantics.md)). Ready for M6.

## License

Apache-2.0.
