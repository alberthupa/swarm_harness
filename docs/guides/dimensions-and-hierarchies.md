# Dimensions, Hierarchies & Compatibility Matrix

`swarmh` organizes every run along four configurable dimensions:

1. **Topology** (`singleton`, `isolated`, `star`, `hierarchy`, `linear`, `sparse`, `mesh`, `blackboard`, `hybrid`) — who may message whom, read/write/claim which blackboard namespaces, and read/review which candidates.
2. **Interaction protocol** (`independent_exploration`, `deliberation`, `peer_review`, `delegation`, `competition`, `blackboard_collaboration`, `negotiation`, `adversarial_reasoning`, `synthesis`, `emergent`) — required MCP outputs and phase completion triggers.
3. **Decision protocol** (`delegated`, `majority`, `unanimity`, `weighted`, `best_of_n`, `truth_wins`, `pareto`, `satisficing`, `argument_based`, `agentic_subrun`, `none`) — how a final candidate is selected.
4. **Control policy** (`rule_table`, `static`, `hybrid`, or `none`) — what transitions phases, invokes decisions, and terminates the run.

---

## Choosing the Orchestrator / Lead

Whenever `topology` is `hierarchy` or `star`, `interaction` is `delegation`, or `decision` is `delegated`, `swarmh` resolves a **single authoritative lead** and synchronizes it across:

- `topology_config` (`parents` root in `hierarchy`, `hub` in `star`),
- `interaction_config.delegator` (for `delegation`),
- `decision_config.delegate` (for `delegated`),
- `rule_table` lead-synthesis config (`synthesizer`), and
- per-agent system prompts (`Role: orchestrator (root)` vs `Role: worker. Manager (parent): <lead>`).

How to choose the orchestrator:

| Interface | How to select |
|---|---|
| **Web cockpit** | Use the **Orchestrator / Lead** dropdown in the Protocols card (automatically populated with every resolved agent ID from your roster or uploaded `swarm.yaml`). |
| **CLI** | Pass `--lead <agent_id>` to `swarmh start` (e.g. `swarmh start <run_id> --config swarm.yaml --topology hierarchy --interaction delegation --lead neon`). |
| **Config file** | Set top-level `lead: <agent_id>` (or `role: lead` on one agent), or define a multi-level tree with per-agent `parent: <manager_id>` / `topology_config.parents`. |

If unspecified, the default lead is the **first agent declared in your config** (never alphabetical).

---

## Hierarchical Delegation Flow

In `delegation`, workers produce **complementary subtask deliverables** rather than competing whole answers. The default `rule_table` therefore runs a two-stage hierarchical workflow:

```mermaid
flowchart LR
    A["Phase 1: delegation (hierarchy/star)"] -->|"all_delegated_tasks_resolved"| B["Phase 2: lead synthesis (synthesizer=lead)"]
    B -->|"decision=delegated"| C["decision.request (accept_delegate_authored=true)"]
    B -->|"evaluators configured"| D["evaluation.request -> decision.request"]
    B -->|"decision=majority/unanimity/weighted"| E["blackboard + peer_review -> decision.request"]
    B -->|"decision=agentic_subrun"| F["Fork bounded child sub-run (fresh judge) -> subrun.report"]
    C --> G["run.terminate (outcome=accepted)"]
    D --> G
    E --> G
    F --> G
```

Key runtime mechanics:
- **Reactive worker wakeups:** When the orchestrator posts a task (`blackboard_post` with `topic="task"`, `tags=["<task_id>"]`), `DelegationPlugin` immediately wakes eligible workers with a directive naming the new task ID.
- **Ancestor/hub task claiming:** In `hierarchy` and `star`, workers/spokes are permitted to call `blackboard_claim(item_id=<task_id>)` for any task posted by their parent/ancestor/hub, while sibling DMs and sibling private boards remain strictly blocked.
- **Multi-level trees:** Set `parent: <manager_id>` per agent (or `topology_config: {parents: {...}}`) for arbitrary depth (`root -> sub_lead -> workers`). Set `interaction_config: {allow_subdelegation: true}` to let intermediate sub-leads post subtasks for their direct reports.

### Example `swarm.yaml` (1-level hierarchy + orchestrator decision)

```yaml
topology: hierarchy
lead: neon
interaction: delegation
decision: delegated
agents:
  - agent_id: neon
    harness: agy
    model: neon
  - agent_id: codex
    harness: codex
    model: gpt-6.2-sol
    effort: medium
  - agent_id: kimi
    harness: opencode
    model: openrouter/moonshotai/kimi-k3.1-pro
```

### Example `swarm.yaml` (multi-level hierarchy + independent judge sub-run)

```yaml
topology: hierarchy
interaction: delegation
interaction_config:
  allow_subdelegation: true
decision: agentic_subrun
agents:
  - agent_id: ceo
    harness: agy
    model: neon
  - agent_id: research_lead
    harness: codex
    model: gpt-6.2-sol
    parent: ceo
  - agent_id: analyst_1
    harness: opencode
    model: openrouter/moonshotai/kimi-k3.1-pro
    parent: research_lead
```

When `decision: agentic_subrun` is selected without a custom `decision_config`, `swarmh` forks a bounded child run (`purpose=decision`), spawns an independent judge (`judge-1`, using a distinct model from the lead when available), lets the judge review the candidate(s) on a `blackboard` under `peer_review`, adopts the verdict via `subrun.report`, and cleanly terminates the child session.

---

## Compatibility Matrix (`run.plan` Diagnostics)

`run.plan` (used by both the Web Cockpit preview and `swarmh start`) validates every combination before launching:

| Severity | Code | Condition | Action |
|---|---|---|---|
| **error** | `singleton_agent_count` | `topology: singleton` with agent count != 1 | Blocked until count is 1 or topology changes. |
| **error** | `hybrid_missing_subgraphs` | `topology: hybrid` without `topology_config.subgraphs` | Blocked until subgraphs are declared. |
| **error** | `hierarchy_invalid_tree` | Cycle or unknown agent ID in `parents` | Blocked until tree is acyclic and valid. |
| **error** | `evaluator_required_for_decision` | `best_of_n`, `truth_wins`, `pareto`, or `satisficing` with 0 evaluators (under active policy) | Blocked until evaluators are added or decision changes. |
| **error** | `isolated_incompatible_interaction` | `topology: isolated` with peer-dependent interaction | Blocked; use `independent_exploration` or `competition`. |
| **error** | `blackboard_collab_needs_shared_board` | `blackboard_collaboration` on `isolated` or `singleton` | Blocked; use `blackboard` or `mesh`. |
| **warning** | `delegation_with_vote_decision` | `delegation` + `majority` / `unanimity` / `weighted` | Allowed; `rule_table` bridges via lead synthesis → `blackboard` + `peer_review`. |
| **warning** | `sparse_default_ring` | `sparse` without explicit `topology_config.edges` | Allowed; builds a default directed ring in agent order. |
| **warning** | `argument_based_without_argumentation` | `argument_based` without `deliberation` / `adversarial_reasoning` | Allowed with reminder that agents must post `topic=argument` posts. |
| **warning** | `weighted_missing_weights` | `weighted` without `decision_config.weights` | Allowed (all voters default to weight 1.0). |
| **warning** | `none_decision_with_policy` | `decision: none` under `rule_table` | Allowed; preserves all candidates without selecting a winner. |

---

## Packaging Dimensions as a 6-Layer `SwarmGenome` (M14)

Multi-phase trajectories, multi-slot rosters (`workspace_mode: shared | isolated_forest`),
control policy + per-run diagnostic configs, surface packs/denylists/brief overrides, intake
category cues, and Layer 6 early-pruning thresholds can be bundled into a single content-addressed
`SwarmGenome` (`core/domain/genome.py`, ADR 0026). `SwarmGenome.validate_genome_compatibility`
enforces the same dimension compatibility matrix above (including rejecting `isolated` paired with
peer-dependent interactions, `blackboard_collaboration` on `isolated`/`singleton`, `singleton`
with >1 slot, and any `PluginKind.EVALUATOR` code overlay) and compiles cleanly via
`to_config_propose_params()` into schema-valid `config.propose` payloads.
