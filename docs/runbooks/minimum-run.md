# Minimum Real-Agent Run

The shortest tested path to launch a real multi-agent `swarmh` run from any project directory,
watch it work, customize agent count / harnesses / models / tool packs, and stop it cleanly.

For installation and prerequisites (`hc`, logged-in harness CLIs), see [install.md](install.md)
and [credentials.md](credentials.md). For MCP tools, `swarmh_brief`, and tool packs (`pack.yaml`),
see [mcp-and-tool-packs.md](../guides/mcp-and-tool-packs.md).

## Defaults

Running `swarmh start <run-id>` with no roster flags launches:

- **Count:** `3` agents (`opencode-1`, `opencode-2`, `opencode-3`)
- **Harness:** `opencode`
- **Model:** `openrouter/~deepseek/deepseek-flash-latest`
- **Topology:** `mesh` · **Interaction:** `independent_exploration` · **Decision:** `majority` *(switches to `best_of_n` automatically when `evaluators` are configured)*
- **Control policy:** `rule_table` *(evaluator-free adaptive transitions when no evaluators are configured; pass `--control-policy none` for pure manual control)*
- **Permission profile:** `auto_workspace` (`--auto` on OpenCode; `--sandbox workspace-write --ask-for-approval never` on Codex; `--mode auto` on Agy)
- **Agent surface:** built-in `participant` pack (`swarmh-mcp` + `swarmh_brief` + run-scoped guidance) automatically rendered per harness (`Tier A` MCP for `codex`, `agy`, `claude`, `opencode`; `Tier B` skill file + CLI for `pi`).

Every agent runs inside the directory where `swarmh new` was called and receives per-agent
`SWARMH_STATE_DIR` + `SWARMH_AUTH_FILE` (`0600` token bound to `swarm_agent:<agent_id>`) so
`swarmh-mcp` (and `swarmh` CLI in Tier B/C) authenticates automatically.

---

## Tested basic command (3× OpenCode + DeepSeek Flash Latest)

Make sure your installed `swarmh` / `swarmhd` / `swarmh-mcp` wheel matches this branch:

```bash
cd /path/to/swarm_harness
rm -rf dist && uv build --out-dir dist
uv tool install --force dist/swarmh-*.whl
```

From any project directory (e.g. `/path/to/your-run-dir`):

```bash
# 1. Start swarmhd with hc (default) and the loopback web cockpit
swarmh daemon start --web-port 0

# 2. Create a draft run with a pure objective (no swarmh CLI plumbing needed in the aim!)
swarmh new "Solve advent of code day 2 which is described in input.txt" --run-id run_min

# 3. Launch the default 3x OpenCode + openrouter/~deepseek/deepseek-flash-latest run
swarmh start run_min

# 4. Observe live (pick any)
swarmh events run_min --follow    # hides 30s health_watch ticks (pass --all to include them)
swarmh web --run run_min          # browser cockpit
swarmh tui run_min                # terminal cockpit (j attaches to selected agent via hc)
swarmh run.status --run run_min   # policy, post/hypothesis/candidate & pending-approval counts
swarmh approvals run_min          # pending policy proposals in supervised mode
swarmh snapshot run_min           # full JSON projections (roster, blackboard, candidates)

# 5. Accept the run, stop all 3 hc sessions, and write the final report
swarmh run.terminate --run run_min --outcome accepted --reason "done"
# (use `--outcome aborted` instead when cancelling/abandoning a run)
```

Expected output from `swarmh start run_min`:

```text
run_min  status=running  agents=3  topology=mesh  interaction=independent_exploration  decision=majority  policy=rule_table
  opencode-1     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15m
  opencode-2     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15n
  opencode-3     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15p
observe: swarmh web --run run_min   |   swarmh tui run_min
events:  swarmh events run_min --follow
```

In `swarmh events run_min`, each agent's callback appears authenticated under its own actor
(`swarm_agent:opencode-1`, `swarm_agent:opencode-2`, `swarm_agent:opencode-3`).

---

## The same from the browser

`swarmh web` (no `--run`) opens the cockpit on its **New run** form, which does what `swarmh new` +
`swarmh start` do:

- **Aim, run id, approval mode, working directory** — the `swarmh new` arguments. The working
  directory defaults to the directory holding the daemon's `.swarmh` state.
- **Agents** — a count with one harness / model / effort, or one row per agent (`--agent`).
- **Protocols** — topology, interaction, decision, control policy (`none` = manual control) and
  permission profile. An empty field keeps the default shown in grey.
- **Config file** — paste or load a `swarm.yaml` / `swarm.json` exactly as for
  `swarmh start --config` (every example in [termination.md](../guides/termination.md) works);
  fields filled in above override it, as CLI flags do.
- **What will be launched** — the resolved roster, protocols and policy rules, updated as you
  type. **Create & start** launches; **Create draft only** stops after `run.create`. A draft
  (also one made by `swarmh new`) shows **Configure & start** on its run page.

A running run has **Pause** / **Resume** and **Stop run…** in its header. Stop asks for the
outcome (`aborted`, `accepted`, `budget_exhausted`), the candidate to record and a reason, and
submits `run.terminate`. In the Results view every candidate has **Accept & finish…**.

**Clone run…** in the Overview view (Objective card) opens the New run form filled in with that
run's aim, approval mode, working directory and configuration (roster, protocols, policy rules,
evaluators) as a JSON config; give it a run id or leave it empty, adjust anything, and start.

---

## Reviewing output & approving phase transitions (supervised mode)

With the default `approval_mode: supervised` and `control_policy: rule_table`, once all agents
publish candidates in Phase 1 (`independent_exploration`), `phase.exit_condition_met` fires and
`rule_table` queues structural transitions (such as `topology.reconfigure` → `blackboard` and
`interaction.switch` → `peer_review`) for your approval.

### 1. Read what the agents produced

```bash
# Full candidate summaries, authors, revisions, approvals/objections
swarmh replay run_min --projection candidates

# Blackboard posts & hypotheses
swarmh replay run_min --projection shared_state

# List pending policy proposals awaiting approval
swarmh approvals run_min
```

*(In `swarmh web --run run_min` the same is in the **Results** view — candidates with approvals,
objections and reviewer notes, decisions, evaluations — and the **Blackboard** view; `swarmh tui
run_min` shows it in the terminal.)*

### 2. Approve or deny pending proposals

- **CLI — approve** (grant each pending command ID reported by `swarmh approvals`):
  ```bash
  swarmh approval.grant --run run_min --command-id <CMD_ID_1>
  swarmh approval.grant --run run_min --command-id <CMD_ID_2>
  ```
- **CLI — deny** a proposal:
  ```bash
  swarmh approval.deny --run run_min --command-id <CMD_ID> --reason "skip peer review"
  ```
- **TUI (`swarmh tui run_min`):** press `a` to approve the top pending item, or `d` to deny it.
- **Web (`swarmh web --run run_min`):** click **Approve** / **Deny** under *Pending approvals* in
  the **Overview** view (the run's tab shows a count while something waits).

### 3. What happens next

- **If you approve the transition into `peer_review`:** the run switches topology to `blackboard`
  and interaction to `peer_review`; agents receive a concise nudge, pull `swarmh_brief`, and
  cross-check each other's candidates via `candidate_approve` / `candidate_object`. When peer
  review completes, `rule_table` queues `decision.request` and then
  `run.terminate(outcome="accepted", selected_candidate_id=...)` in `swarmh approvals run_min`.
- **If you already see consensus in `candidates` and want to stop now** (skipping peer review):
  ```bash
  swarmh run.terminate --run run_min --outcome accepted \
    --selected-candidate-id cand-opencode-1-1 --reason "verified"
  ```

---

## Customizing count, harnesses, models, and tool packs

### 1. Via CLI run parameters

Change agent count (keeps the default OpenCode + DeepSeek Flash Latest):

```bash
swarmh start run_min --count 5
# shorthand: -n 2
```

Change harness, model, and count homogeneously:

```bash
swarmh start run_min --count 2 --harness opencode --model openrouter/~deepseek/deepseek-pro-latest
swarmh start run_min --count 2 --harness codex --model gpt-6.2-sol --effort low
swarmh start run_min --count 2 --harness claude --model claude-sonnet-4-6 --effort medium
```

Mix heterogeneous harnesses and models with repeatable `--agent` specs
(`HARNESS`, `ID:HARNESS`, `ID:HARNESS:MODEL`, or `ID:HARNESS:MODEL:EFFORT`):

```bash
swarmh start run_min \
  --agent ds1:opencode:openrouter/~deepseek/deepseek-flash-latest \
  --agent bo:codex:gpt-6.2-sol:low \
  --agent ada:claude:claude-sonnet-4-6:medium \
  --agent neon:agy:gemini-4-neon-high:high
```

Pass an inline JSON array with `--agents-json`:

```bash
swarmh start run_min --agents-json '[
  {"agent_id": "ds1", "harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"},
  {"agent_id": "ds2", "harness": "opencode", "model": "openrouter/~deepseek/deepseek-pro-latest"},
  {"agent_id": "bo",  "harness": "codex",    "model": "gpt-6.2-sol", "effort": "low"}
]'
```

### 2. Via a YAML or JSON config file (`--config` / `-c`)

**YAML example (`swarm.yaml`) — homogeneous with count:**

```yaml
count: 3
harness: opencode
model: openrouter/~deepseek/deepseek-flash-latest
topology: mesh
interaction: independent_exploration
decision: best_of_n
permission_profile: auto_workspace
```

**YAML example (`swarm-mixed.yaml`) — heterogeneous roster with optional inline tool pack:**

```yaml
topology: mesh
interaction: independent_exploration
decision: best_of_n
permission_profile: auto_workspace
agents:
  - agent_id: ds-1
    harness: opencode
    model: openrouter/~deepseek/deepseek-flash-latest
  - agent_id: bo
    harness: codex
    model: gpt-6.2-sol
    effort: medium
  - agent_id: ada
    harness: claude
    model: claude-sonnet-4-6
    effort: medium
  - agent_id: neon
    harness: agy
    model: gemini-4-neon-high
# Optional inline tool pack (overrides state_dir and bundled packs):
# tools:
#   apify:
#     version: "1"
#     mcp_servers:
#       apify:
#         command: npx
#         args: ["-y", "@apify/actors-mcp-server"]
#         env:
#           APIFY_TOKEN: { from_env: APIFY_TOKEN }
#     requires:
#       env: [APIFY_TOKEN]
```

To bypass harness permission prompts for every agent at launch, use
`swarmh start run_min --config swarm.yaml --bypass-permissions`. In a draft TUI
run, press `:` and enter `start --config swarm.yaml --bypass-permissions`.
In the web launch form, select **Bypass harness permissions for all agents**.
The equivalent YAML setting is `bypass_permissions: true`.

This selects `full_access` even for roster entries with their own permission
profile. Codex also disables its sandbox. OpenCode allows access outside the
working directory. Pi uses its standard unrestricted tools. `swarmh`'s own
approval mode is configured separately. Note that with `swarmh-mcp` (Tier A),
Codex and Agy already work cleanly under the default `auto_workspace` profile
without needing `--bypass-permissions`.

Run with `--config` (any CLI flag like `--count`, `--topology`, or `--permission-profile` overrides the file):

```bash
swarmh start run_min --config swarm.yaml
swarmh start run_min -c swarm.json --permission-profile full_access
```

### Supported harnesses & default models

| Harness | Default model (when omitted / `default`) | Surface tier | Notes |
| --- | --- | --- | --- |
| `opencode` *(default)* | `openrouter/~deepseek/deepseek-flash-latest` | Tier A (MCP) | Launches `opencode --mini --model ...` with run-scoped `OPENCODE_CONFIG` |
| `codex` | `gpt-6.2-sol` | Tier A (MCP) | `-c mcp_servers.*` runs `swarmh-mcp` outside Codex's `workspace-write` sandbox; journaled workspace trust |
| `claude` | `claude-opus-5-5` | Tier A (MCP) | `--mcp-config <surface/mcp.json> --strict-mcp-config`; supports `--effort` (`low`/`medium`/`high`/`max`) |
| `agy` | `gemini-4-neon-high` | Tier A (MCP) | Run-scoped `.agents/plugins/swarmh/` via `--add-dir` + `--settings` (`permissions.allow`); journaled trust |
| `pi` | `default` (Pi's configured default) | Tier B (Skill + CLI) | `--skill` + `--append-system-prompt`; supports `--thinking` (`off`..`max`) |

---

## Stop options and parameters

| Goal | Command | Parameters | What it does |
| --- | --- | --- | --- |
| **End a run & stop all its agents** | `swarmh run.terminate` | `--run RUN_ID` *(req)*<br>`--outcome accepted\|aborted\|budget_exhausted` *(req)*<br>`--reason STRING` *(opt)*<br>`--selected-candidate-id STRING` *(opt)* | Permanently terminates the run, stops & removes all active `hc` sessions (`session.stop`), releases trust leases, deletes run-scoped `surface/` dirs, and writes `final_report.json`. |
| **Pause a run (resumable)** | `swarmh run.pause` | `--run RUN_ID` *(req)*<br>`--reason STRING` *(opt)* | Transitions run to `paused` (does **not** kill `hc` sessions). Resume with `swarmh run.resume --run RUN_ID [--reason STRING]`. |
| **Stop one agent** | `swarmh agent.kill` | `--run RUN_ID` *(req)*<br>`--agent-id STRING` *(req)*<br>`--reason STRING` *(opt)* | Stops & removes that single agent's `hc` session, releases its trust lease, and deletes its `surface/` dir; the run stays active. |
| **Stop multiple agents** | `swarmh agents.reduce` | `--run RUN_ID` *(req)*<br>`--agent-ids '["id1","id2"]'` *(req)*<br>`--reason STRING` *(opt)* | Batch version of `agent.kill`. |
| **Stop `swarmhd` daemon** | `swarmh daemon stop` | *(none; uses `--state-dir`)* | Shuts down `swarmhd`. Active `hc` sessions have `outlive_parent=True`, so stopping `swarmhd` does **not** terminate runs or kill agents. |

**After a `swarmhd` restart:** `hc` sessions outlive the daemon, so a run whose sessions are still
there is rebound and continues. A run with agents but **no** surviving session (a reboot, sessions
killed by hand) is ended automatically with outcome `aborted` and reason
`no agent session survived the swarmhd restart`. Draft runs without agents are left as they are.

*(For how `run.terminate`, decision acceptance, and control policies like `rule_table`, `static`,
and `hybrid` work together — including full YAML/JSON examples — see
[docs/guides/termination.md](../guides/termination.md).)*

---

## Accessing results after `run.terminate`

Run data stays persisted after `run.terminate` (and after `swarmh daemon stop`).

**Important:** `artifacts/final_report.json` stores run-level metadata (`outcome`, `phases`,
`roster_summary`, `budget_summary`, `evaluation_ids`, `decisions`, and `selected_candidate_id`).
It does **not** embed blackboard posts, hypotheses, or candidate bodies — and
`selected_candidate_id` stays `null` unless a decision accepted a candidate or you passed
`--selected-candidate-id` to `run.terminate`.

To read what the agents actually produced:

```bash
# Blackboard posts & hypotheses
swarmh replay run_min --projection shared_state

# Published candidates (summaries, artifact refs, commits)
swarmh replay run_min --projection candidates

# Final report & control state
swarmh replay run_min --projection control

# Full snapshot (all projections as JSON)
swarmh snapshot run_min

# Full chronological event log (or landmarks only)
swarmh events run_min
swarmh replay run_min --timeline

# Cross-run summary ledger
swarmh ledger runs

# Browser: Results / Control plane / Blackboard / Events views and the replay scrubber
swarmh web --run run_min
```

### Directly on disk (under `$SWARMH_STATE_DIR`, default `./.swarmh`)

- **Full event log (contains every post, hypothesis, and candidate):**
  `.swarmh/store/runs/<RUN_ID>/events.jsonl`
- **Run-level summary report:**
  `.swarmh/store/runs/<RUN_ID>/artifacts/final_report.json`
- **Files created/edited by agents:** directly in the run's working directory.

Quick shell filter over `events.jsonl` without needing `swarmhd` running:

```bash
grep -E '"(blackboard\.posted|hypothesis\.added|candidate\.published)"' \
  .swarmh/store/runs/run_min/events.jsonl
```
