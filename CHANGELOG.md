# Changelog

All notable changes to Swarm Harness. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/) (0.x: the wire protocol and primitive registry
are versioned separately and may still change between minor versions).

## [0.1.0] — unreleased (M11 release candidate)

First public release. Full notes: [docs/releases/v0.1.0.md](docs/releases/v0.1.0.md).

### Added
- Hexagonal, event-sourced core (`swarmd`) with a single command bus, primitive registry,
  authority model and approval gates (M0–M2, M8).
- `hc` session port with real harness drivers (`claude`, `codex`, `opencode`, `pi`, `agy`)
  and a deterministic fake (M3).
- Execution, control and evaluation planes: topologies, interaction protocols, decision
  protocols with a truth-wins firewall, independent evaluators (M4–M5, M9).
- Health preflight, runtime staleness, provider-limit fallback, crash recovery (M6).
- Git multi-tree workspace model (M7).
- Clients over one API: `swarm` CLI, cockpit TUI, operator agent + MCP mapping (M8);
  replay, counterfactual fork, process diagnostics (M9).
- Run ledger, evidence-gated RSI and `swarm bench` (M10).
- Loopback WebSocket endpoint (`swarmd --web-port`) and the web cockpit (`swarm web`), a
  sibling of the TUI over the same JSON-RPC messages (M11).
- Packaging: wheel + sdist with the web cockpit as package data, install smoke test, Linux +
  macOS CI, install/credentials runbooks, `swarmharness.dev` hub stub (M11).

- Web cockpit: tabbed runs with results, control-plane, blackboard, foldable event log; a
  **New run** form that launches like `swarm new` + `swarm start` (including pasted
  `swarm.yaml` / `swarm.json`) through the read-only `run.plan` method; pause / resume / stop
  buttons.

### Changed
- The `swarm start` launch resolver moved from `clients/cli/config.py` to `sdk/run_config.py`
  (the old module re-exports it); `runs.list` entries carry `working_dir`.
- After a restart `swarmd` terminates (outcome `aborted`) a run none of whose agent sessions
  survived, instead of leaving it `running` or re-spawning its roster (`run.abandon`).

[0.1.0]: https://github.com/alberthupa/swarm_harness/releases/tag/v0.1.0
