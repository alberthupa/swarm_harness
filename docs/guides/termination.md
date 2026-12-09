# Run Termination, Acceptance, and Control Policies

How to know **when** a swarm run should finish, **which** result was accepted, how the **Control
dimension** (`control_policy`) drives termination automatically vs. manually, and every stop
command available in Swarm Harness.

Related docs:
- [Minimum real-agent run](../runbooks/minimum-run.md) — quickest way to launch and stop 3× OpenCode DeepSeek.
- [Control & evaluation planes](../architecture/control-and-evaluation-planes.md) — `ControlPolicyEngine`, `DecisionEngine`, `LifecycleManager`, and the truth-wins firewall.
- [Primitive reference](../reference/primitives.md#run) — generated schema for `run.terminate`, `run.pause`, `run.resume`, and `run.status`.

---

## 1. How termination & acceptance relate to the Control dimension

In Swarm Harness's five-dimension architecture, deciding *when* to switch phases, evaluate
candidates, pick a winner, and terminate the run belongs to the **Control dimension**:

- **`ControlPolicyEngine`** (`core/planes/control/policy_engine.py`) runs the active
  `CONTROL_POLICY` plugin (`rule_table`, `static`, or `hybrid`).
- Policy plugins never mutate state directly — they only emit `ProposedPrimitive` envelopes through
  `CommandBus`, where **`AuthorityGuard`** applies the run's **Approval Mode** (`supervised`,
  `autonomous`, or `manual`).

The full closed loop (as implemented by `rule_table`'s `DEFAULT_ADAPTIVE_RULES` in
`plugins/policy/rule_table.py`):

```text
1. Interaction plugin (e.g. independent_exploration)
     all N agents publish hypothesis + candidate (or phase deadline fires)
     ──► emits `phase.exit_condition_met`

2. Control policy plugin reacts to `phase.exit_condition_met`
     ──► proposes `topology.reconfigure(blackboard)` + `interaction.switch(peer_review)`
     ──► on peer_review exit, proposes `evaluation.request(category="artifact")`
     ──► on `evaluation.completed`, proposes `decision.request`
     ──► on `decision.completed` with `accepted == true`,
         proposes `run.terminate(outcome="accepted", selected_candidate_id=$selected_candidate_id)`

3. Approval mode gates every structural proposal
     • autonomous: executes automatically — the run finishes on its own
     • supervised (default): pauses as `primitive.pending_approval` for you to approve/deny
     • manual: waits for explicit human approval or manual commands
```

### The `truth_wins` invariant on `outcome="accepted"`

`LifecycleManager` (`core/planes/control/lifecycle_manager.py`) enforces a hard invariant from
`arch_summary.md` §9:

- When `decision_protocol` is **truth-based** (`truth_wins` or `satisficing`),
  `run.terminate --outcome accepted` is **rejected** (`truth_invariant_violation`) unless the
  selected candidate's current revision has an **independent artifact evaluation** with
  `constraints_satisfied == true`.
- Under non-truth protocols (`best_of_n`, `unanimity`, `majority`, `weighted`, `pareto`,
  `argument_based`, `delegated`, `none`), `run.terminate --outcome accepted` is allowed immediately
  (optionally recording `--selected-candidate-id`).

---

## 2. All stop options and parameters

| Goal | Command | Parameters | What it does |
| --- | --- | --- | --- |
| **End a run & stop all its agents** | `swarm run.terminate` | `--run RUN_ID` *(req)*<br>`--outcome accepted\|aborted\|budget_exhausted` *(req)*<br>`--reason STRING` *(opt)*<br>`--selected-candidate-id STRING` *(opt)* | Permanently terminates the run, stops & removes all active `hc` sessions (`session.stop`), releases trust leases, and writes `artifacts/final_report.json`.<br>• `accepted`: normal completion (truth-gated only under `truth_wins` / `satisficing`).<br>• `aborted`: cancelled / abandoned.<br>• `budget_exhausted`: stopped due to budget limits. |
| **Pause a run (resumable)** | `swarm run.pause` | `--run RUN_ID` *(req)*<br>`--reason STRING` *(opt)* | Transitions run to `paused` (does **not** kill `hc` sessions). Resume with `swarm run.resume --run RUN_ID [--reason STRING]`. |
| **Stop one agent** | `swarm agent.kill` | `--run RUN_ID` *(req)*<br>`--agent-id STRING` *(req)*<br>`--reason STRING` *(opt)* | Stops & removes that single agent's `hc` session and releases its trust lease; the run stays active. |
| **Stop multiple agents** | `swarm agents.reduce` | `--run RUN_ID` *(req)*<br>`--agent-ids '["id1","id2"]'` *(req)*<br>`--reason STRING` *(opt)* | Batch version of `agent.kill`. |
| **Stop `swarmd` daemon** | `swarm daemon stop` | *(none; uses `--state-dir`)* | Shuts down `swarmd`. Active `hc` sessions have `outlive_parent=True`, so stopping `swarmd` does **not** terminate runs or kill agents. |

---

**From the web cockpit:** the run header has **Pause** / **Resume** and **Stop run…** (outcome,
selected candidate, reason → `run.terminate`), and each candidate in the Results view has
**Accept & finish…**. Every configuration in this guide can also be launched from the cockpit's
**New run** form by pasting the YAML/JSON into its config box (see
[minimum-run.md](../runbooks/minimum-run.md#the-same-from-the-browser)).

**After a `swarmd` restart:** a run that has agents but no surviving `hc` session is terminated
by the daemon itself (`outcome: aborted`, reason `no agent session survived the swarmd restart`).
Runs whose sessions survived are rebound and continue.

---

## 3. Case A — Human-controlled run (`--control-policy none`)

To disable automatic policy proposals completely and act as the control plane yourself, opt out
with `--control-policy none` (or `control_policy: null` in YAML/JSON):

```bash
swarm start <RUN_ID> --control-policy none
```

With no control policy active, `swarmd` will not propose phase transitions, evaluations, decisions,
or termination on its own (`swarm approvals <RUN_ID>` will note that manual control is active, and
`swarm run.status --run <RUN_ID>` reports `"control_policy": null` /
`"control_mode": "manual (no control policy)"`).

### How to know when to stop

Watch progress with any of:

```bash
swarm events <RUN_ID> --follow
swarm run.status --run <RUN_ID>   # shows blackboard_post_count, hypothesis_count, candidate_count
swarm web --run <RUN_ID>
swarm snapshot <RUN_ID>
```

Check:
- `projections.shared_state.posts` — blackboard answers/findings posted by agents
- `projections.candidates.candidates` — published candidate IDs and summaries
- `projections.roster.agents` — agent states returning to `idle`

### How to finish

Optionally run the decision protocol first, or terminate directly:

```bash
# Accept the run (normal finish)
swarm run.terminate --run <RUN_ID> --outcome accepted --reason "done"

# Accept and record a specific winning candidate in final_report.json
swarm run.terminate --run <RUN_ID> --outcome accepted \
  --selected-candidate-id cand-opencode-1-1 --reason "verified answer"

# Cancel / abandon a run without accepting results
swarm run.terminate --run <RUN_ID> --outcome aborted --reason "cancelled by user"
```

---

## 4. Case B — Policy-controlled runs (`control_policy` active, default)

By default, `swarm start <run-id>` activates `control_policy: rule_table`:

- **Without `evaluators` configured:** `swarm start` defaults `decision` to `majority` and loads
  evaluator-free adaptive rules:
  1. `independent_exploration` → `blackboard` + `peer_review` → `decision.request` → `run.terminate(outcome="accepted")`.
  2. **Adaptive tie-breaker:** if `decision.completed` returns `accepted == false` (e.g. a tie or unmet quorum in Phase 2), `rule_table` automatically transforms the swarm into a **`synthesis`** phase (directing agents to merge the tied candidates into one canonical candidate citing `parent_candidate_ids`), then switches to a targeted **`unanimity`** `peer_review` on that synthesized candidate.
  3. **Human escalation fallback:** if consensus still fails after the adaptive synthesis retry (`phase_count >= 3`), `rule_table` emits **`escalate`** (`run.escalated`) instead of idling silently.
- **With `evaluators` configured:** `swarm start` defaults `decision` to `best_of_n` and uses
  `rule_table`'s full `DEFAULT_ADAPTIVE_RULES` (inserting `evaluation.request(category="artifact")`
  before `decision.request`).

When any `control_policy` (`rule_table`, `static`, or `hybrid`) is set, `ControlPolicyEngine`
activates the plugin automatically on `phase.started` and drives transitions, evaluation, decision,
and termination through `CommandBus`.

### How to know if and which result was accepted

Run `swarm run.status --run <RUN_ID>` (or `swarm events <RUN_ID>`; in `swarm web --run <RUN_ID>`
the banner under the run header names the outcome and selected candidate, **Results** shows the
decisions and **Control plane** the phases and policy rules):

- `control_policy` / `control_mode` — confirms which control policy is driving the run
- `blackboard_post_count`, `hypothesis_count`, `candidate_count`, `pending_approval_count` — live progress counters
- `latest_decision.accepted == true` — the decision protocol accepted a candidate
- `latest_decision.selected_candidate_id` (and top-level `selected_candidate_id`) — **which** candidate won
- `status == "terminated"` & `outcome == "accepted"` — the run has already finished and written `artifacts/final_report.json`
- Under `supervised` mode, check `swarm approvals <RUN_ID>` to see a pending `run.terminate` (or phase transition) waiting for your approval:
  ```bash
  swarm approvals <RUN_ID>
  swarm approval.grant --run <RUN_ID> --command-id <CMD_ID>
  # or press `a` in `swarm tui <RUN_ID>` / click Approve in `swarm web --run <RUN_ID>`
  ```

*(Note: `swarm start` defaults `interaction_config.require_hypothesis` to `false` for
`independent_exploration` so the phase advances as soon as all `min_proposals` candidates are
published — even if one agent skipped `hypothesis.add`. Set `require_hypothesis: true` in
`interaction_config` to require both hypotheses and candidates. Idle agents that have satisfied
their required phase contribution — or are waiting on pending human approvals — are exempted from
idle-stall alerts by `StalenessMonitor`, and `swarm events` hides 30s `health_watch` ticks by
default unless `--all` is passed.)*

---

### Example 1 — `rule_table` (default adaptive rules) in `supervised` mode

Transitions `independent_exploration` → `blackboard` + `peer_review` → `decision.request` →
`run.terminate(outcome="accepted")`, pausing for your approval at every structural step.

Save as `policy-supervised.yaml`:

```yaml
count: 3
harness: opencode
model: openrouter/~deepseek/deepseek-flash-latest
topology: mesh
interaction: independent_exploration
interaction_config:
  min_proposals: 3
  require_hypothesis: true
decision: majority
control_policy: rule_table
permission_profile: auto_workspace
```

Run:

```bash
swarm daemon start --web-port 0
swarm new "Solve input.txt; each agent must submit a hypothesis via swarm hypothesis.add and a candidate via swarm candidate.publish." \
  --run-id run_pol_sup --approval-mode supervised
swarm start run_pol_sup --config policy-supervised.yaml

# Watch and approve policy proposals as they arrive (phase switch, eval, decision, terminate):
swarm web --run run_pol_sup             # or: swarm tui run_pol_sup
swarm approvals run_pol_sup
swarm approval.grant --run run_pol_sup --command-id <CMD_ID>
```

---

### Example 2 — `rule_table` in `autonomous` mode (self-terminating)

Same adaptive rule table, but with `--approval-mode autonomous` so the policy's phase transitions,
decision, and final `run.terminate(outcome="accepted")` execute without waiting for human approval.

```bash
swarm new "Solve input.txt; each agent must submit hypothesis.add and candidate.publish." \
  --run-id run_pol_auto --approval-mode autonomous
swarm start run_pol_auto --config policy-supervised.yaml

# Wait / watch until `run.terminated` appears:
swarm events run_pol_auto --follow
swarm run.status --run run_pol_auto
```

---

### Example 3 — `rule_table` with custom rules (1-phase explore → decide → auto-terminate, no evaluator)

If you don't have a separate evaluator configured and want a fast single-phase run where 3 agents
propose candidates, `best_of_n` picks a winner as soon as 2 candidates arrive, and the run
auto-terminates with `outcome="accepted"`:

Save as `policy-fast-custom.yaml`:

```yaml
count: 3
harness: opencode
model: openrouter/~deepseek/deepseek-flash-latest
topology: mesh
interaction: independent_exploration
interaction_config:
  min_proposals: 2
  require_hypothesis: false
decision: best_of_n
control_policy: rule_table
control_policy_config:
  rules:
    - name: explore_to_decide
      event_type: phase.exit_condition_met
      when:
        interaction_protocol: independent_exploration
      actions:
        - primitive: decision.request
          params:
            reason: exploration_complete
      once: true
      justification: Enough distinct candidates published; request decision
    - name: accepted_to_terminate
      event_type: decision.completed
      when:
        decision_accepted: true
      actions:
        - primitive: run.terminate
          params:
            outcome: accepted
            selected_candidate_id: "$selected_candidate_id"
            reason: Decision accepted winning candidate
      once: true
      justification: Terminate run cleanly with accepted candidate
permission_profile: auto_workspace
```

Run:

```bash
swarm new "Solve input.txt and publish your solution via swarm candidate.publish --run run_fast --candidate-id cand-$SWARM_AGENT_ID --summary '<answer>'." \
  --run-id run_fast --approval-mode autonomous
swarm start run_fast --config policy-fast-custom.yaml
swarm events run_fast --follow
```

---

### Example 4 — `static` phase-script policy (fixed multi-phase schedule)

`static` (`plugins/policy/static.py`) runs an explicit ordered list of phases and controls
`evaluate_on_exit`, `decide_on_exit`, and `terminate_on_decision` per step — useful for
reproducible workflows or A/B comparisons.

Save as `policy-static.yaml`:

```yaml
topology: mesh
interaction: independent_exploration
interaction_config:
  min_proposals: 2
  require_hypothesis: true
decision: best_of_n
control_policy: static
control_policy_config:
  phases:
    - topology: mesh
      interaction: independent_exploration
      decision: best_of_n
      evaluate_on_exit: false
      decide_on_exit: false
    - topology: blackboard
      interaction: peer_review
      decision: unanimity
      evaluate_on_exit: false
      decide_on_exit: true
      terminate_on_decision: true
agents:
  - agent_id: ds-1
    harness: opencode
    model: openrouter/~deepseek/deepseek-flash-latest
  - agent_id: ds-2
    harness: opencode
    model: openrouter/~deepseek/deepseek-flash-latest
  - agent_id: bo
    harness: codex
    model: gpt-6.2-sol
    effort: low
permission_profile: auto_workspace
```

Run:

```bash
swarm new "Draft and peer-review the design spec in spec.md." \
  --run-id run_static --approval-mode supervised
swarm start run_static --config policy-static.yaml
```

*(Note: in `static`, if the final phase's decision does **not** accept a candidate, the final step
automatically re-arms so the next revision triggers evaluation/decision again instead of stalling.)*

---

### Example 5 — `hybrid` policy + `truth_wins` with an independent document evaluator

`hybrid` (`plugins/policy/hybrid.py`) runs deterministic rules first, falls back to vetted agent
proposals from `agent_proposal_allowlist`, and honors evaluator `recommended_action` hints. Paired
with `decision: truth_wins` and an independent evaluator (`eval:document`, wired by default in
`swarmd`), `run.terminate(outcome="accepted")` is unlocked **only** when the evaluator verifies
`constraints_satisfied == true`.

Save as `policy-hybrid-truth.json`:

```json
{
  "topology": "blackboard",
  "interaction": "peer_review",
  "decision": "truth_wins",
  "control_policy": "hybrid",
  "control_policy_config": {
    "agent_proposal_allowlist": [
      "interaction.switch",
      "topology.reconfigure",
      "evaluation.request",
      "decision.request",
      "escalate"
    ]
  },
  "evaluators": [
    {
      "evaluator_id": "eval:document",
      "category": "artifact"
    }
  ],
  "agents": [
    {
      "agent_id": "ds-1",
      "harness": "opencode",
      "model": "openrouter/~deepseek/deepseek-flash-latest"
    },
    {
      "agent_id": "ada",
      "harness": "claude",
      "model": "claude-sonnet-4-6",
      "effort": "medium"
    }
  ],
  "permission_profile": "auto_workspace"
}
```

Run:

```bash
swarm new "Write brief.md including a '## Open questions' section and publish it via candidate.publish --artifact-ref brief.md." \
  --run-id run_truth --approval-mode supervised
swarm start run_truth --config policy-hybrid-truth.json

# Inspect evaluation + accepted decision before granting termination:
swarm run.status --run run_truth
swarm approvals run_truth
```

### Quick CLI override without a config file

You can switch control policies or opt into manual control directly from the CLI:

```bash
swarm start <RUN_ID>                                          # default: rule_table + majority
swarm start <RUN_ID> --control-policy none                    # pure manual human control
swarm start <RUN_ID> --control-policy hybrid --decision truth_wins
```
