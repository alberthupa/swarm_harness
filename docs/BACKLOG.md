# Swarm Harness — Backlog

Tracked follow-up improvements surfaced from real-agent runs and architecture reviews.

---

## 1. Per-harness Swarm skills & MCP tool integration (remove meta-directives from user aims)

- **Problem:** Today, `swarm start` injects a short inline text prompt telling agents which `swarm` CLI commands exist (`blackboard.post`, `hypothesis.add`, `candidate.publish`, `message.send`), and minimal examples still hint at `swarm blackboard.post` inside the user's aim. Two issues follow:
  1. Users should only write pure domain objectives (e.g. `"Read input.txt and multiply the 3 most common integer IDs"`), never swarm plumbing commands or `--run <id>` flags.
  2. Putting a specific command in the aim (e.g. `blackboard.post`) causes fast/cheap models to obey the aim literally and skip the active interaction protocol's required primitives (`hypothesis.add` / `candidate.publish`), preventing `phase.exit_condition_met` from firing.
- **Direction:**
  1. **Installable / injected Swarm skill per harness** (`claude`, `codex`, `opencode`, `agy`, `pi`): package a concise `swarm-participant` skill describing the active phase's protocol contract (what to submit in `independent_exploration` vs `peer_review` vs `deliberation`, how to check peers' work, and how to use `SWARM_RUN_ID` / `SWARM_AGENT_ID` without hard-coding IDs in the user prompt).
  2. **MCP server wiring in harness drivers:** expose `swarmd`'s existing `McpMapping` (`core/api/mcp.py`) to harnesses that support MCP (`codex`, `claude`, `opencode`, `agy`) via a lightweight stdio-to-socket MCP bridge authenticated with the agent's `SWARM_AUTH_FILE` token, so agents see typed first-class tools (`hypothesis_add`, `candidate_publish`, `blackboard_post`, `message_send`) instead of shelling out to `swarm`.
  3. **Protocol-owned directive templates:** move interaction-specific output instructions into the interaction plugins / skill layer so `sdk/run_config.py` (`agent_system_prompt` / `agent_task_prompt`, used by `swarm start` and the web launch form) does not carry ad-hoc prompt strings.
- **Verification:** Running `swarm new "Read input.txt and multiply the 3 most common integer IDs"` + `swarm start <run>` (with zero `swarm` commands mentioned in the aim) reliably produces `hypothesis.add` + `candidate.publish` events from every agent across `opencode`, `codex`, and `claude`, triggering `phase.exit_condition_met` cleanly.


-- 

## 2. Add Apify

-- 

## 3. add resume run, work further