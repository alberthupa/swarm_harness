# Minimum Real-Agent Run

The shortest tested path to launch a real multi-agent swarm from any project directory, watch it
work, customize agent count / harnesses / models, and stop it cleanly.

For installation and prerequisites (`hc`, logged-in harness CLIs), see [install.md](install.md)
and [credentials.md](credentials.md).

## Defaults

Running `swarm start <run-id>` with no roster flags launches:

- **Count:** `3` agents (`opencode-1`, `opencode-2`, `opencode-3`)
- **Harness:** `opencode`
- **Model:** `openrouter/~deepseek/deepseek-flash-latest`
- **Topology:** `mesh` · **Interaction:** `independent_exploration` · **Decision:** `majority` *(switches to `best_of_n` automatically when `evaluators` are configured)*
- **Control policy:** `rule_table` *(evaluator-free adaptive transitions when no evaluators are configured; pass `--control-policy none` for pure manual control)*
- **Permission profile:** `auto_workspace` (`--auto` on OpenCode)

Every agent runs inside the directory where `swarm new` was called and receives per-agent
`SWARM_STATE_DIR` + `SWARM_AUTH_FILE` (`0600` token bound to `swarm_agent:<agent_id>`) so it can
post findings, hypotheses, and candidates straight into `swarmd`.

---

## Tested basic command (3× OpenCode + DeepSeek Flash Latest)

Make sure your installed `swarm` / `swarmd` matches this branch (reinstall if needed):

```bash
uv tool install --force -e /home/albert/Projects/swarm_harness
```

From any project directory (e.g. `~/Projects/sth`):

```bash
# 1. Start swarmd with hc (default) and the loopback web cockpit
swarm daemon start --web-port 0

# 2. Create a draft run capturing the current working directory
swarm new "Read input.txt, multiply the 3 most common integer IDs, and post the answer via: swarm blackboard.post --run run_min --topic answer --body <NUMBER>" --run-id run_min
swarm new "Solve advent of code day 2 which is described in input.txt" --run-id run_4


# 3. Launch the default 3x OpenCode + openrouter/~deepseek/deepseek-flash-latest swarm
swarm start run_min

# 4. Observe live (pick any)
swarm events run_min --follow    # hides 30s health_watch ticks (pass --all to include them)
swarm web --run run_min          # browser cockpit
swarm tui run_min                # terminal cockpit (j attaches to selected agent via hc)
swarm run.status --run run_min   # policy, post/hypothesis/candidate & pending-approval counts
swarm approvals run_min          # pending policy proposals in supervised mode
swarm snapshot run_min           # full JSON projections (roster, blackboard, candidates)

# 5. Accept the run, stop all 3 hc sessions, and write the final report
swarm run.terminate --run run_min --outcome accepted --reason "done"
# (use `--outcome aborted` instead when cancelling/abandoning a run)
```

Expected output from `swarm start run_min`:

```text
run_min  status=running  agents=3  topology=mesh  interaction=independent_exploration  decision=majority  policy=rule_table
  opencode-1     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15m
  opencode-2     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15n
  opencode-3     opencode/openrouter/~deepseek/deepseek-flash-latest  state=idle  session=t15p
observe: swarm web --run run_min   |   swarm tui run_min
events:  swarm events run_min --follow
```

In `swarm events run_min`, each agent's callback appears authenticated under its own actor
(`swarm_agent:opencode-1`, `swarm_agent:opencode-2`, `swarm_agent:opencode-3`).

*(Verified live end-to-end against `hc 0.1.22` + `opencode 1.19.6` + `openrouter/~deepseek/deepseek-flash-latest` on 2026-12-08: all 3 agents spawned, synced live `hc` session IDs, solved the input in ~14s, posted `186276` as `swarm_agent:opencode-{1,2,3}`, and were cleanly stopped/removed on `run.terminate`.)*

---

## The same from the browser

`swarm web` (no `--run`) opens the cockpit on its **New run** form, which does what `swarm new` +
`swarm start` do:

- **Aim, run id, approval mode, working directory** — the `swarm new` arguments. The working
  directory defaults to the directory holding the daemon's `.swarm` state.
- **Agents** — a count with one harness / model / effort, or one row per agent (`--agent`).
- **Protocols** — topology, interaction, decision, control policy (`none` = manual control) and
  permission profile. An empty field keeps the default shown in grey.
- **Config file** — paste or load a `swarm.yaml` / `swarm.json` exactly as for
  `swarm start --config` (every example in [termination.md](../guides/termination.md) works);
  fields filled in above override it, as CLI flags do.
- **What will be launched** — the resolved roster, protocols and policy rules, updated as you
  type. **Create & start** launches; **Create draft only** stops after `run.create`. A draft
  (also one made by `swarm new`) shows **Configure & start** on its run page.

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
swarm replay run_min --projection candidates

# Blackboard posts & hypotheses
swarm replay run_min --projection shared_state

# List pending policy proposals awaiting approval
swarm approvals run_min
```

*(In `swarm web --run run_min` the same is in the **Results** view — candidates with approvals,
objections and reviewer notes, decisions, evaluations — and the **Blackboard** view; `swarm tui
run_min` shows it in the terminal.)*

### 2. Approve or deny pending proposals

- **CLI — approve** (grant each pending command ID reported by `swarm approvals`):
  ```bash
  swarm approval.grant --run run_min --command-id <CMD_ID_1>
  swarm approval.grant --run run_min --command-id <CMD_ID_2>
  ```
- **CLI — deny** a proposal:
  ```bash
  swarm approval.deny --run run_min --command-id <CMD_ID> --reason "skip peer review"
  ```
- **TUI (`swarm tui run_min`):** press `a` to approve the top pending item, or `d` to deny it.
- **Web (`swarm web --run run_min`):** click **Approve** / **Deny** under *Pending approvals* in
  the **Overview** view (the run's tab shows a count while something waits).

### 3. What happens next

- **If you approve the transition into `peer_review`:** the swarm switches topology to `blackboard`
  and interaction to `peer_review`; agents cross-check each other's candidates via
  `candidate.approve` / `candidate.object`. When peer review completes, `rule_table` next queues
  `decision.request` and then `run.terminate(outcome="accepted", selected_candidate_id=...)` in
  `swarm approvals run_min`.
- **If you already see consensus in `candidates` and want to stop now** (skipping peer review):
  ```bash
  swarm run.terminate --run run_min --outcome accepted \
    --selected-candidate-id cand-opencode-1-1 --reason "verified"
  ```

---

## Customizing count, harnesses, and models

### 1. Via CLI run parameters

Change agent count (keeps the default OpenCode + DeepSeek Flash Latest):

```bash
swarm start run_min --count 5
# shorthand: -n 2
```

Change harness, model, and count homogeneously:

```bash
swarm start run_min --count 2 --harness opencode --model openrouter/~deepseek/deepseek-pro-latest
swarm start run_min --count 2 --harness codex --model gpt-6.2-sol --effort low
swarm start run_min --count 2 --harness claude --model claude-sonnet-4-6 --effort medium
```

Mix heterogeneous harnesses and models with repeatable `--agent` specs
(`HARNESS`, `ID:HARNESS`, `ID:HARNESS:MODEL`, or `ID:HARNESS:MODEL:EFFORT`):

```bash
swarm start run_min \
  --agent ds1:opencode:openrouter/~deepseek/deepseek-flash-latest \
  --agent bo:codex:gpt-6.2-sol:low \
  --agent ada:claude:claude-sonnet-4-6:medium
```

Pass an inline JSON array with `--agents-json`:

```bash
swarm start run_min --agents-json '[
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

**YAML example (`swarm-mixed.yaml`) — heterogeneous roster:**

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
    effort: low
  - agent_id: ada
    harness: claude
    model: claude-sonnet-4-6
    effort: medium
  - agent_id: di
    harness: agy
    model: gemini-4-neon-high
```

**JSON example (`swarm.json`):**

```json
{
  "topology": "mesh",
  "interaction": "independent_exploration",
  "decision": "best_of_n",
  "permission_profile": "auto_workspace",
  "agents": [
    {"agent_id": "opencode-1", "harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"},
    {"agent_id": "opencode-2", "harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"},
    {"agent_id": "opencode-3", "harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"}
  ]
}
```

Run with `--config` (any CLI flag like `--count`, `--topology`, or `--permission-profile` overrides the file):

```bash
swarm start run_min --config swarm.yaml
swarm start run_min -c swarm.json --permission-profile full_access
```

### Supported harnesses & default models

| Harness | Default model (when omitted / `default`) | Notes |
| --- | --- | --- |
| `opencode` *(default)* | `openrouter/~deepseek/deepseek-flash-latest` | Launches `opencode --mini --model ...` (`--auto` under `auto_workspace`/`full_access`) |
| `codex` | `gpt-6.2-sol` | Journaled workspace trust in `CODEX_HOME/config.toml` |
| `claude` | `claude-opus-5-5` | Supports `--effort` (`low`/`medium`/`high`/`max`) |
| `agy` | `gemini-4-neon-high` | Journaled workspace trust in `~/.gemini/antigravity-cli/settings.json` |
| `pi` | `default` (Pi's configured default) | Supports `--thinking` (`off`..`max`) |

---

## Stop options and parameters

| Goal | Command | Parameters | What it does |
| --- | --- | --- | --- |
| **End a run & stop all its agents** | `swarm run.terminate` | `--run RUN_ID` *(req)*<br>`--outcome accepted\|aborted\|budget_exhausted` *(req)*<br>`--reason STRING` *(opt)*<br>`--selected-candidate-id STRING` *(opt)* | Permanently terminates the run, stops & removes all active `hc` sessions (`session.stop`), releases trust leases, and writes `final_report.json`.<br>• `accepted`: normal completion (gated on independent `constraints_satisfied == true` eval *only* under `truth_wins` or `satisficing`).<br>• `aborted`: cancelled / abandoned.<br>• `budget_exhausted`: stopped due to budget limits. |
| **Pause a run (resumable)** | `swarm run.pause` | `--run RUN_ID` *(req)*<br>`--reason STRING` *(opt)* | Transitions run to `paused` (does **not** kill `hc` sessions). Resume with `swarm run.resume --run RUN_ID [--reason STRING]`. |
| **Stop one agent** | `swarm agent.kill` | `--run RUN_ID` *(req)*<br>`--agent-id STRING` *(req)*<br>`--reason STRING` *(opt)* | Stops & removes that single agent's `hc` session and releases its trust lease; the run stays active. |
| **Stop multiple agents** | `swarm agents.reduce` | `--run RUN_ID` *(req)*<br>`--agent-ids '["id1","id2"]'` *(req)*<br>`--reason STRING` *(opt)* | Batch version of `agent.kill`. |
| **Stop `swarmd` daemon** | `swarm daemon stop` | *(none; uses `--state-dir`)* | Shuts down `swarmd`. Active `hc` sessions have `outlive_parent=True`, so stopping `swarmd` does **not** terminate runs or kill agents. |

**After a `swarmd` restart:** `hc` sessions outlive the daemon, so a run whose sessions are still
there is rebound and continues. A run with agents but **no** surviving session (a reboot, sessions
killed by hand) is ended automatically with outcome `aborted` and reason
`no agent session survived the swarmd restart`; it no longer stays `running`, and its agents are
not re-spawned. Draft runs without agents are left as they are.

*(For how `run.terminate`, decision acceptance, and control policies like `rule_table`, `static`,
and `hybrid` work together — including full YAML/JSON examples — see
[docs/guides/termination.md](../guides/termination.md).)*

---

## Accessing results after `run.terminate`

Run data stays persisted after `run.terminate` (and after `swarm daemon stop`).

**Important:** `artifacts/final_report.json` stores run-level metadata (`outcome`, `phases`,
`roster_summary`, `budget_summary`, `evaluation_ids`, `decisions`, and `selected_candidate_id`).
It does **not** embed blackboard posts, hypotheses, or candidate bodies — and
`selected_candidate_id` stays `null` unless a decision accepted a candidate or you passed
`--selected-candidate-id` to `run.terminate`.

To read what the agents actually produced:

```bash
# Blackboard posts & hypotheses (where `swarm blackboard.post` and `hypothesis.add` land)
swarm replay run_min --projection shared_state

# Published candidates (summaries, artifact refs, commits)
swarm replay run_min --projection candidates

# Final report & control state
swarm replay run_min --projection control

# Full snapshot (all projections as JSON)
swarm snapshot run_min

# Full chronological event log (or landmarks only)
swarm events run_min
swarm replay run_min --timeline

# Cross-run summary ledger
swarm ledger runs

# Browser: Results / Control plane / Blackboard / Events views and the replay scrubber
# (also for terminated runs; every run is listed in the sidebar)
swarm web --run run_min
```

### Directly on disk (under `$SWARM_STATE_DIR`, default `./.swarm`)

- **Full event log (contains every post, hypothesis, and candidate):**
  `.swarm/store/runs/<RUN_ID>/events.jsonl`
- **Run-level summary report:**
  `.swarm/store/runs/<RUN_ID>/artifacts/final_report.json`
- **Files created/edited by agents:** directly in the run's working directory.

Quick shell filter over `events.jsonl` without needing `swarmd` running:

```bash
grep -E '"(blackboard\.posted|hypothesis\.added|candidate\.published)"' \
  .swarm/store/runs/run_min/events.jsonl
```
