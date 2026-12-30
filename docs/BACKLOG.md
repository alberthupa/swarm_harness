# Swarm Harness Backlog

Tracked upcoming improvements and feature work for `swarmh`.

---

## Pre-Run Agent Responsiveness Probe (MCP Tool + Front Agent + Web UI Greenlights)

- **Status**: Implemented (`feat/agents-probe-core-01`)
- **Area**: Daemon RPC, `swarmh-front-mcp` (Front Agent), Web Cockpit UI, CLI (`swarmh doctor --roster / --run`)

### Problem
Before launching a multi-agent run—especially with heterogeneous harnesses and provider-prefixed models (e.g., `opencode` with `openrouter/...`, `agy`, `claude`, `codex`, `pi`)—there is no fast, structured pre-flight probe to verify that every configured agent pairing is actually responsive. Today, the Front Agent has to fall back to ad-hoc shell commands or risk launching a run with an invalid model prefix or unresponsive harness, and synchronous probes can stall other daemon RPCs.

### Proposed Design
1. **Non-blocking Daemon Probe RPC (e.g. `agents.probe`)**
   - Accepts a proposed roster of `(agent_id, harness, model, effort)` specs (or a `run_id` / `preview_id`) and probes each distinct `(harness, model, effort)` pairing **in parallel** with a bounded per-probe timeout.
   - Must execute **outside** `ControlGateway._lock` so concurrent RPCs (`front.read`, `run.events`, Web UI polling) never stall while probes run.
   - Returns structured per-agent verdicts: `ready` / `degraded` / `unreachable`, resolved model/prefix, latency (ms), and actionable error details (missing binary, bad provider prefix, auth/quota error, timeout).
2. **Front Agent MCP Tool (`swarmh-front-mcp`)**
   - Expose a read-only probe tool (e.g. `agents_probe`) in the bundled `front_concierge` pack so the Front Agent can validate every agent in a proposed configuration before calling `confirm_preview`.
3. **Web UI Pre-Run Greenlights**
   - Add a **Probe Agents** action and per-agent readiness indicators (green / amber / red status lights with tooltip/detail on latency or failure reason) in the run launch / configuration view and Front Agent setup flow.

### Acceptance Criteria
- [x] Parallel, bounded-timeout probe RPC wired through `LocalSwarmd` and `SwarmClient` without blocking other gateway calls.
- [x] Read-only MCP tool exposed in `swarmh-front-mcp` (`front_concierge` pack) and usable by the Front Agent during intake/preview.
- [x] Web UI displays live per-agent greenlight status before starting a run (CSP-clean, using the same SDK/gateway RPC).
- [x] Unit, architecture (`test_web_client.py`, `test_front_agent_boundaries.py`), and integration tests covering healthy, slow/timed-out, and invalid-prefix agents.
