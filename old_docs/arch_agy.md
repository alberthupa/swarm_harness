# Swarm Harness Architecture & V1 Specification (`arch_agy`)

> **Status:** Proposed Architecture & V1 Technical Specification  
> **Target Domain:** `swarmharness.dev` (Open-Source, Cross-Platform: Linux, macOS, Windows)  
> **Sources:** [init_description.md](init_description.md) · [notes_on_implementation.md](notes_on_implementation.md) · [swarm-harness-project.md](swarm-harness-project.md) · [swarm-debate.sh](swarm-debate.sh)

---

## 1. System Vision, Architectural Invariants, & Runtime Boundaries

### 1.1 Purpose

Mainstream coding-agent harnesses (`claude`, `codex`, `agy`, `opencode`, `pi`) optimize an **inner loop** for a single primary agent equipped with tools and optional subagents. **Swarm Harness** builds the **adaptive outer loop** for a collective of heterogeneous agents pursuing an objective—governing *who can communicate with whom* (topology), *how they collaborate* (interaction protocol), *how competing proposals become decisions* (decision protocol), *how progress and collective health are independently verified* (evaluation protocol), and *when the swarm adapts or stops* (swarm control policy).

Swarm Harness serves two coupled goals:
1. **An ergonomic standalone product**—CLI and multi-pane terminal cockpit first, web client second—that feels as immediate to launch as `claude` or `codex`, while allowing a human operator, a small operator agent, and the swarm itself to steer execution through a shared grammar of swarm primitives.
2. **An empirical research & Recursive Self-Improvement (RSI) instrument** where the primary object of optimization is **the sequence of collective-intelligence mechanisms applied across problem-solving**, alongside controlled evaluation of `(LLM model × individual harness)` pairings across task categories.

### 1.2 Normalized Terminology

| Term | Definition |
|---|---|
| **Individual Harness** | An external single-agent runtime (`claude`, `codex`, `agy`, `opencode`, `pi`) managing one agent's local prompt/tool loop and session state. |
| **Agent** | A named runtime instance of `(LLM model × individual harness × launch options)` bound to a working directory view and a capability token inside a swarm run. Roles are optional and may emerge mid-run. |
| **Session Substrate (`hc`)** | **Herdc Core** (`hc`), used strictly as the persistent cross-platform PTY, OSC 7501 status, and process-lifecycle manager for individual agent sessions. |
| **Swarm Harness Core (`swarmd`)** | The authoritative headless daemon owned by this project. Maintains run state, enforces topologies and workspaces, executes the Primitive Bus, runs Control and Evaluation planes, and persists the Run Ledger & RSI store. |
| **Small Operator Agent** | A lightweight translator agent attached to the operator surface that converts natural-language user intent into canonical Swarm Primitives (never bypassing the Primitive Bus). |
| **Charter Cell** | The Phase 0 bootstrap agent(s) spawned when a user supplies a terse aim; inspects context read-only, hardens the objective, and proposes initial evaluation, budget, and swarm primitives. |
| **Candidate Slot** | An isolated workspace + branch + metadata container representing a competing or collaborative solution line (`cand-a`, `cand-b`, `integration`). |

### 1.3 Six Non-Negotiable Architectural Invariants

Derived directly from the owner's architectural decisions in [swarm-harness-project.md](swarm-harness-project.md):

1. **`swarmd` Owns the Swarm Runtime; `hc` Owns Individual PTYs.** The outer loop, durable run state, control API, event stream, topology enforcement, and evaluation orchestration live inside Swarm Harness (`swarmd`). `hc` (`herdr-core`) is invoked by `swarmd` over `hc connect` solely to spawn, monitor, steer, attach to, and clean up individual agent terminals.
2. **Primitives Are the Sole Input to All Three Planes.** Neither the human, the Small Operator Agent, a swarm peer, nor an automated control rule mutates Execution, Control, or Evaluation state directly. Every mutation enters through one typed, schema-validated, auditable **Primitive Bus**.
3. **Runtime-Enforced Boundaries (Never Prompt-Only Honor Systems).** Coding agents run shell commands and read files. Therefore, communication topologies (`Isolated`, `Star`, `Sparse`, `Hierarchy`, `Mesh`, `Blackboard`) and workspace boundaries are enforced at the OS/filesystem/capability layer via per-agent `SWARM_CAPABILITY_TOKEN` credentials and isolated Git worktrees/sandboxes.
4. **Producer $\neq$ Evaluator.** An agent or swarm phase that produces a candidate is never the sole authority verifying it. Artifact verification executes in clean, independent sandboxes against pinned evaluation criteria; collective process diagnostics run out-of-band on traces and artifacts.
5. **Stateless Clients Over an Authoritative Stream.** The CLI, multi-pane Cockpit TUI, Small Operator Agent, and future HTML UI are sibling clients of `swarmd`. Crashing or detaching a UI never interrupts a run.
6. **Mechanism Trajectories & Pairings Are First-Class Data.** Every run records an immutable causal log of resolved `(model, harness)` launch settings, protocol transitions, triggers, evaluation vectors, and budgets so subsequent swarms and researchers can optimize *sequences of collective behavior*.

### 1.4 System Architecture Overview

```mermaid
flowchart TB
    Human["Human Operator"]
    CLI_TUI["CLI & Cockpit TUI Client (swarm)"]
    WebUI["Future Web Sibling (swarmharness.dev)"]
    OpAgent["Small Operator Agent (NL -> Primitives)"]

    subgraph Daemon["Swarm Harness Core Daemon (swarmd)"]
        API["Control & Event RPC Server (UDS / Named Pipe / Loopback WS)"]
        Gate["Primitive Registry, Validator & Authorization Gate"]

        subgraph ControlPlane["Control Plane"]
            Lifecycle["Run Lifecycle & Phase State Machine"]
            Policy["Adaptive Control Policy Engine & Guardrails"]
            Decision["Pluggable Decision Protocol Engine"]
            Budget["Token, Cost, Time & Concurrency Governor"]
        end

        subgraph ExecPlane["Execution Plane"]
            Topo["Topology Graph & Capability Router"]
            Inter["Interaction Protocol Coordinator"]
            BB["Structured Blackboard, Hypotheses & Message Store"]
            WSMgr["Workspace Isolator (Git Worktrees / CoW Sandboxes)"]
            Adapters["Individual Harness Adapters (claude, codex, agy, opencode, pi)"]
        end

        subgraph EvalPlane["Evaluation Plane"]
            ArtEval["Clean-Room Artifact Evaluators (Tests, Bench, Judges)"]
            ProcEval["Collective Process Diagnostics (Convergence, Stagnation)"]
        end

        subgraph Storage["Observability, Ledger & RSI"]
            EventLog["Immutable Run Log (events.jsonl + Git Bundles)"]
            SQLite["Analytical Ledger & RSI Priors (ledger.db)"]
            Distiller["Post-Run Trajectory Distiller"]
        end
    end

    subgraph Substrate["Per-Agent Session & Capability Substrate"]
        HC["Herdc Core (hc connect Framed JSON-RPC + events.subscribe)"]
        Shim["Agent Capability Shim (swarm agent CLI + MCP Server)"]
        Sessions["Live Agent PTYs (claude | codex | agy | opencode | pi)"]
    end

    Human --> CLI_TUI
    Human -.-> WebUI
    CLI_TUI <-->|"JSON-RPC + Cursor Event Stream"| API
    WebUI <-->|"Loopback / Tunneled WS"| API
    CLI_TUI -->|"Plain-Language Steering"| OpAgent
    OpAgent -->|"Primitive Proposals / Commands"| API
    API --> Gate
    Gate --> ControlPlane
    Gate --> ExecPlane
    Gate --> EvalPlane
    ControlPlane <--> ExecPlane
    EvalPlane -->|"Structured EvaluationResult"| ControlPlane
    ControlPlane & ExecPlane & EvalPlane --> EventLog
    EventLog --> SQLite
    SQLite <--> Distiller
    Distiller -.->|"Policy & Pairing Priors"| ControlPlane
    ExecPlane --> WSMgr
    ExecPlane --> Adapters
    Adapters <-->|"terminal.run / send / interrupt / kill"| HC
    HC <-->|"PTY + OSC 7501 Status"| Sessions
    Sessions -->|"SWARM_CAPABILITY_TOKEN"| Shim
    Shim -->|"Authenticated PrimitiveEnvelopes"| API
    Human -.->|"1-Key Jump-In (hc attach)"| HC
```

### 1.5 Component Responsibility Matrix

| Layer | Component | Owns | Explicitly Does NOT Own |
|---|---|---|---|
| **Session Substrate** | `hc` (`herdr-core`) | Persistent PTYs, terminal screen buffer, OSC 7501 agent status (`idle`, `working`, `done`, `blocked`, `error`), human `hc attach`, cross-OS process survival | Swarm state, topologies, blackboards, routing, budgets, evaluation |
| **Core Runtime** | `swarmd` | Authoritative run state, Primitive Bus, topology ACLs, git worktree isolation, adapter orchestration, control loop, evaluator dispatch, `events.jsonl` + `ledger.db` | Rendering terminal widgets, running inside an LLM context window |
| **Agent Surface** | `swarm agent` (CLI + MCP) | Exposing topology-permitted messaging, blackboard, candidate submission, state inspection, and control proposals to individual agents | Direct peer-to-peer sockets, unauthenticated filesystem writes outside assigned worktree |
| **Operator Surface** | `swarm` TUI / CLI / Web | Multi-pane cockpit rendering, command palette, `/primitive` slash dispatch, `hc attach` handoff, replay scrubber | Holding authoritative state or polling `hc` directly |
| **Steering Helper** | Small Operator Agent | Translating conversational operator requests + current run snapshot into valid `PrimitiveEnvelope` calls | Autonomous hidden mutations outside the Primitive Bus |

---

## 2. Stack Trade-Off Analysis & Technical Foundation

### 2.1 Candidate Stack Evaluation

Swarm Harness requires: (1) a long-lived local daemon managing concurrent async streams (`hc` RPC events, UI clients, evaluator subprocesses, git worktrees), (2) a flicker-free multi-pane TUI, (3) an agent-invoked CLI/MCP shim called dozens of times per minute from shell tools, and (4) frictionless installation across Linux, macOS, and Windows via GitHub and `swarmharness.dev`.

| Criterion | Rust (`tokio` + `ratatui` + `axum` + `rusqlite`) | Python (`asyncio` + `Textual` + `sqlite3`) | TypeScript / Bun (`bun --compile` + `ink`/`opentui`) |
|---|---|---|---|
| **Single-Binary Cross-OS Distribution** | **Excellent.** One static/self-contained ~15 MB binary (`swarm`) for Linux, macOS, Windows; zero runtime prerequisites. | **Weak.** Requires Python/uv/PyInstaller bundling (~60–120 MB); Windows named pipes & packaging add friction. | **Moderate.** `bun build --compile` produces ~90 MB binaries; native addon & Windows PTY edge cases remain. |
| **Agent Shim Startup Latency (`swarm agent ...`)** | **< 5 ms.** Crucial when 5–20 agents invoke blackboard/message CLI commands repeatedly inside tool loops. | **80–250 ms** per Python interpreter cold start unless mitigated with a C/Rust thin client. | **25–60 ms** on Bun. |
| **Multi-Pane Streaming TUI Performance** | **Excellent.** `ratatui` double-buffered diff rendering handles high-frequency token/event streams without layout thrash. | **Good.** `Textual` has rich CSS/widgets out of the box, though many live panes require manual dirty-flag caching. | **Fair.** Terminal layout engines in JS are less mature for dense IDE-like cockpits. |
| **Single-Source Primitive Schema** | **Excellent.** `serde` + `schemars` + `clap` generate CLI args, TUI palette specs, OpenRPC/JSON Schema, and MCP tool definitions from one Rust type tree. | **Excellent.** `Pydantic` + `Typer` give fast dynamic schema generation. | **Good.** `zod` generates JSON Schema and TS types cleanly. |
| **Research & Evaluator Extensibility** | **High via JSON-stdio plugins.** Core stays rock-solid while custom evaluators/policies can still be 20-line Python or shell scripts. | **Native** for Python ML/stats libraries, though core daemon stability suffers from dynamic typing at scale. | **Moderate** for Python-heavy research notebooks. |
| **V1 Engineering Velocity** | **Moderate-High** (more upfront type modeling, far fewer runtime concurrency/state bugs). | **Very High** for week-1 UI mockup, slower once hardening cross-OS packaging and concurrency. | **High** for web sharing, weaker for TUI cockpit. |

### 2.2 Recommended Architecture: Modular Rust Single Binary + Polyglot JSON-Stdio Plugins

Swarm Harness should be built as a **single Rust binary (`swarm`)** organized as a 5-crate Cargo workspace, paired with a **language-agnostic JSON-over-stdio plugin contract** for evaluators, custom control policies, and offline Python research notebooks reading `ledger.db` directly:

```text
swarm_harness/
├── Cargo.toml
├── crates/
│   ├── swarm-proto/      # Canonical Primitive Registry, Event types, Pairing & Eval schemas (serde + schemars)
│   ├── swarm-hc/         # Framed JSON-RPC 2.0 client for `hc connect`, OSC 7501 state tracker, machine/file helpers
│   ├── swarm-core/       # `swarmd` engine: Execution, Control, Evaluation planes, Git worktrees, SQLite + JSONL ledger
│   ├── swarm-tui/        # Stateless 5-pane Ratatui Cockpit client, Command Palette, Replay Scrubber
│   └── swarm-cli/        # Unified `swarm` binary: auto-starts `swarmd`, dispatches `run`, `tui`, `ctl`, `agent`, `mcp`, `bench`
└── evaluators/           # Built-in + user-extensible evaluators (deterministic test/bench, LLM judge, process metrics)
```

**Why one binary (`swarm`) matters operationally:**
- `swarm "optimize X"` auto-starts `swarmd` in the background (if not already running) and opens the Cockpit TUI.
- Inside every spawned agent terminal, `swarmd` prepends the directory of the running `swarm` executable to `PATH`. Agents call `swarm agent bb post ...` or connect via `swarm agent mcp`—zero version skew between daemon, TUI, and agent shim.
- Researchers analyzing runs in Python (`polars`, `duckdb`, `pandas`, `matplotlib`) query `~/.local/share/swarm-harness/ledger.db` and `events.jsonl` directly with zero Rust compilation required.

> [!NOTE]
> Because `swarmd` exposes a clean JSON-RPC + streaming event socket defined by `swarm-proto`'s JSON Schema, a rapid Python/Textual or HTML prototype can also attach as a client at any time without touching `swarm-core`.

---

## 3. Canonical Primitive Grammar, Registry, & Governance Model

### 3.1 The "Primitives Only" Law

Every action that creates, alters, evaluates, or terminates swarm state is represented as a **`PrimitiveEnvelope`**. There are no backdoor RPCs for the TUI, no special internal shortcuts for the Small Operator Agent, and no hidden prompt-only state transitions.

```json
{
  "envelope_id": "env_01JMV9K2P8Q4R",
  "run_id": "run_20261206_114500_a7f3",
  "seq": 42,
  "timestamp_ms": 1796553900123,
  "actor": {
    "kind": "swarm_agent",
    "id": "bo",
    "pairing_ref": "pair_bo_01"
  },
  "mode": "proposal",
  "primitive": "interaction.switch",
  "params": {
    "protocol": "adversarial_reasoning",
    "target_hypotheses": ["hyp_1", "hyp_3"],
    "preserve_competing": true
  },
  "justification": "Drafts from ada and di converged on caching without benchmarking lock contention.",
  "causal_parent_ids": ["ev_eval_009", "env_01JMV9F001"],
  "idempotency_key": "bo-turn-4-adv-switch"
}
```

### 3.2 Complete Primitive Registry

One declarative Rust registry in `swarm-proto` generates:
1. CLI subcommands (`swarm ctl <primitive> --flag ...`)
2. Cockpit TUI slash commands (`/interaction.switch ...`) and `Ctrl+P` fuzzy Command Palette entries
3. MCP & tool-calling JSON Schemas for the **Small Operator Agent** and **Charter Cell**
4. Proposal schemas exposed to participating **Swarm Agents** (`swarm agent propose ...`)

#### Category A — Objective, Charter, & Budget Primitives

| Primitive | Maps To | Parameters | Scope & Semantics |
|---|---|---|---|
| `objective.set` | Aim intake | `raw_aim`, `workspace_root`, `constraints[]` | Records initial user aim before or without hardening. |
| `objective.harden` | Aim enrichment | `summary`, `acceptance_criteria[]`, `hard_constraints[]`, `non_goals[]`, `task_tags[]` | Versioned Charter update; triggers confirmation gate if HITL is active. |
| `budget.set` | Resource governance | `max_wall_sec`, `max_tokens`, `max_cost_usd`, `max_concurrent_agents`, `eval_budget_usd` | Hard ceilings enforced preemptively by Control Plane. |

#### Category B — Lifecycle & Roster Primitives

| Primitive | Control Action | Parameters | Scope & Semantics |
|---|---|---|---|
| `run.create` | Bootstrap | `aim`, `control_model`, `approval_mode`, `initial_config?` | Allocates `run_id`, event log, and base git snapshot; enters Phase 0 if `initial_config` is omitted. |
| `agent.spawn` | `EXPAND` (and initial spawn) | `name`, `harness`, `model`, `effort?`, `role_hint?`, `slot`, `count?` | Launches 1..N agent sessions via `hc` `terminal.run` into target workspace slot(s). Valid at Phase 1 start and mid-run. |
| `agent.retire` | `REDUCE` | `agent_ids[]`, `reason`, `preserve_worktree` | Gracefully stops specific agent session(s) (`hc kill` + `hc rm`), preserving their candidate branch/artifacts. **Ends single sessions, never the whole run.** |
| `run.pause` / `run.resume` | Operator hold | `interrupt_working: bool`, `reason` | Freezes outer-loop scheduling and optionally sends `hc interrupt` to active turns. |
| `run.fork` | `FORK` | `at_seq?`, `branches[]: { name, config_patch }` | Spawns parallel sub-trajectories (in-run strategy branches or counterfactual fork from historical `seq`). |
| `run.escalate` | `ESCALATE` | `question`, `options[]?`, `blocking: bool`, `context_refs[]` | Pauses affected scope and surfaces an explicit decision card to the human operator. |
| `run.terminate` | `TERMINATE` | `outcome` (`accepted` \| `aborted` \| `budget_exhausted`), `winning_candidate_ids[]`, `summary` | **Ends the entire run**, exports winning artifacts/patches, kills remaining `hc` sessions, and runs the RSI Distiller. |

#### Category C — Execution Plane Primitives (Topology, Workspace, Interaction, State)

| Primitive | Control Action | Parameters | Scope & Semantics |
|---|---|---|---|
| `topology.reconfigure` | `RECONFIGURE` | `kind` (`singleton` \| `isolated` \| `star` \| `hierarchy` \| `linear` \| `sparse` \| `mesh` \| `blackboard` \| `hybrid`), `edges[]?`, `hub?` | Atomically swaps the active communication adjacency matrix in `swarmd` and notifies affected agents. |
| `workspace.reconfigure` | Workspace isolation | `mode` (`per_agent_worktree` \| `per_candidate_worktree` \| `shared_integration` \| `readonly_peer_mounts`), `base_ref?` | Creates, forks, mounts, or merges git worktrees/sandboxes to match the active collaboration mode. |
| `interaction.switch` | `SWITCH_INTERACTION` | `protocol`, `phase_label`, `turn_policy`, `completion_trigger` | Transitions collective behavior rules on top of the current (or newly reconfigured) topology. |
| `msg.send` | Topology-gated comms | `to` (`agent_id` \| `channel` \| `broadcast`), `kind`, `body`, `refs[]` | Checked against `TopologyGraph`; rejected with `TopologyDenied` if edge is disallowed. |
| `bb.post` / `bb.claim` | Blackboard ops | `namespace` (`findings` \| `questions` \| `tasks` \| `objections`), `content`, `refs[]` | Appends provenance-stamped entry to structured blackboard; `claim` acquires advisory/lease lock on a work item. |
| `hypothesis.open` | Hypothesis tracking | `id?`, `statement`, `assumptions[]`, `proposed_by` | Registers an explicit hypothesis (`open` \| `challenged` \| `supported` \| `discarded`). |
| `hypothesis.reopen` | `REOPEN` | `hypothesis_id`, `new_evidence_refs[]`, `assign_slot?` | Revives a `discarded` hypothesis into active exploration, optionally provisioning a fresh candidate worktree. |
| `candidate.submit` | Solution registration | `candidate_id`, `slot`, `summary`, `git_head?`, `artifacts[]`, `supports_hypothesis?` | Freezes an immutable git commit/snapshot for evaluation and decision protocols. |

#### Category D — Control, Decision, & Evaluation Primitives

| Primitive | Control Action | Parameters | Scope & Semantics |
|---|---|---|---|
| `decision.switch` | `SWITCH_DECISION` | `mechanism`, `implementation` (`deterministic` \| `sub_swarm` \| `emergent`), `params` | Sets how competing candidates/arguments will be resolved in the current or upcoming phase. |
| `decision.vote` / `decision.resolve` | Collective choice | `candidate_id`, `weight?`, `rationale`, `evidence_refs[]` | Records structured sign-offs, rankings, or synthesis outputs; triggers resolution check. |
| `eval.configure` | Verification spec | `artifact_evaluators[]`, `process_evaluators[]`, `required_for_termination: bool` | Registers clean-room tests, benchmarks, rubrics, and process health detectors. |
| `eval.request` | `EVALUATE` | `scope` (`artifact` \| `process` \| `both`), `candidate_ids[]`, `evaluator_ids[]?` | Dispatches asynchronous independent evaluation and emits `EvaluationCompleted` on finish. |
| `policy.continue` | `CONTINUE` | `nudge_idle_agents: bool`, `note?` | Explicitly records continuation of the current `(topology, interaction, decision)` phase after a checkpoint. |
| `gov.override` | Human last-word | `action` (`approve` \| `veto` \| `lock_dimension` \| `unlock_dimension`), `target` | Enforces human supremacy over any pending proposal or locks a dimension (e.g. topology/budget) against autonomous change. |

### 3.3 Authority, Proposals, & "Human Has the Last Word"

Both the swarm and the human can initiate changes, governed by a 4-tier authorization matrix configured per run (`--approval charter` by default):

| Actor | `mode` | How `swarmd` Processes the Envelope |
|---|---|---|
| **Human Operator** (CLI / TUI / Web) | `direct` | Executes immediately unless structurally invalid (e.g., unknown agent ID). Can preempt/veto any queued action and lock dimensions (`gov.override`). |
| **Small Operator Agent** | `translated` | Translates user natural language into `PrimitiveEnvelope`s. Read-only/low-risk actions (`eval.request`, `bb.post`) execute directly; structural/destructive actions (`run.terminate`, `budget.set`, `agent.retire`) show an inline 1-key confirmation chip in the TUI (or auto-execute if the user prefixed `!` / enabled autonomous steering). |
| **Charter Cell / Policy Engine** | `governed` | Validated against hard budget ceilings, cooldown timers, and locked dimensions. In `--approval charter`, Phase 0 Charter + Config awaits `Enter` from the user (or `--yes` to auto-accept). |
| **Swarm Peer Agents** | `proposal` | Agents submit `PrimitiveEnvelope { mode: "proposal" }` via `swarm agent propose`. Under `Hybrid` control (default), `swarmd`'s Policy Guard auto-authorizes safe adaptive proposals (e.g. `eval.request`, `hypothesis.reopen` within budget, phase transition once completion trigger is satisfied), queues contested structural changes for quorum/supervisor or a configurable **Human Veto Window** (e.g. 10s toast in TUI when attached, 0s headless), and logs every approval/rejection reason. |

### 3.4 Small Operator Agent Design

Per owner specification, the Small Operator Agent **only translates into primitives**; it is never a shadow runtime:
- **Context Input:** Compact JSON snapshot (`RunSummary`: objective, current phase/topology/interaction/decision, live agent statuses, budget usage, latest `EvaluationResult`, last 15 event headlines) + the generated JSON Schema of the Primitive Registry.
- **Output Contract:** Strict structured tool call `emit_primitives(envelopes: PrimitiveEnvelope[], explanation: string)`.
- **Model Footprint:** Runs a fast, low-cost model (e.g., `gemini-4-flash` / `claude-haiku` / `gpt-6-mini` or local model) statelessly per operator query so steering adds near-zero latency and cost.

---

## 4. End-to-End V1 Run Lifecycle & Aim Hardening

### 4.1 Zero-Ceremony Launch to Verified Outcome

V1 fulfills the minimal workflow:
```bash
swarm "Speed up the JSONL event parser in src/parser.py by >=2.5x without changing public API or failing edge-case tests"
```

1. **Intake (`run.create` + `objective.set`):** `swarm` CLI connects to `swarmd` (spawning it if absent), registers the workspace root, snapshots the clean base git commit (`base_sha`), and attaches the Cockpit TUI.
2. **Phase 0 — Aim Hardening & Configuration Synthesis:**
   - If the user did not already specify explicit primitives (`--config` or interactive `/swarm.configure`), `swarmd` queries `ledger.db` for RSI priors matching the workspace stack and task shape, then spawns a single read-only **Charter Agent** via `hc`.
   - The Charter Agent inspects repository structure, existing test suites, and benchmarks, and emits a batch of primitives:
     - `objective.harden` (measurable target, invariant tests, out-of-scope files, task taxonomy `["performance_optimization", "python"]`)
     - `eval.configure` (clean-room `pytest` correctness gate + multi-trial benchmark harness command + premature-convergence process check)
     - `budget.set` (proposed token/time/agent caps if unset by user)
     - Initial Phase 1 batch: `topology.reconfigure`, `workspace.reconfigure`, `interaction.switch`, `decision.switch`, and `agent.spawn` pairings (informed by RSI pairing priors).
3. **Optional HITL Charter Gate:** In interactive mode (`--approval charter`), the Cockpit displays the hardened Charter, Evaluation Contract, and Phase 1 Plan. The user presses `Enter` to launch, edits any field via slash primitives or natural language through the Small Operator Agent, or passes `--yes` on the CLI for fully autonomous operation.
4. **Adaptive Outer Loop (Phases $1 \dots K$):** `swarmd` drives phase execution reactively from `hc` `events.subscribe` streams, agent primitive proposals, and independent `EvaluationPlane` results—transitioning topologies, worktrees, interactions, and decision protocols dynamically until `run.terminate` passes verification gates.
5. **Delivery & RSI Distillation:** `swarmd` exports the verified winning diff/worktree (optionally staging or creating branch `swarm/<run_id>/winner`), shuts down remaining `hc` terminals cleanly, finalizes `events.jsonl` and `ledger.db`, and runs the **Trajectory Distiller** to extract structured priors for future runs.

### 4.2 End-to-End Sequence Diagram

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant TUI as Cockpit TUI / OpAgent
    participant Core as swarmd (Control + Exec)
    participant Eval as Evaluation Plane
    participant HC as Herdc Core (hc)
    participant Agents as Individual Harnesses
    participant DB as Ledger & RSI Store

    User->>TUI: swarm "Optimize parser >= 2.5x..."
    TUI->>Core: run.create + objective.set
    Core->>DB: Query PolicyPriors & PairingPriors(task_hints)
    DB-->>Core: Top historical mechanism sequences & pairings
    Core->>HC: terminal.run(charter-agent, readonly view)
    HC->>Agents: Launch Charter session
    Agents->>Core: swarm agent propose [objective.harden, eval.configure, Phase 1 plan]
    Core-->>TUI: Stream CharterProposal event
    User->>TUI: Confirm (or steer via OpAgent -> primitives)
    TUI->>Core: gov.override(approve, charter_batch)

    loop Adaptive Outer Loop (Phases 1..K)
        Core->>Core: Apply topology.reconfigure + workspace.reconfigure
        Core->>HC: terminal.run / terminal.send (<swarm-turn>)
        HC-->>Core: events.subscribe (status: working -> idle/done, turn++)
        Agents->>Core: swarm agent (msg.send / bb.post / candidate.submit / propose)
        Core->>Eval: eval.request(candidates, process_trace)
        Eval-->>Core: Structured EvaluationResult (scores, gaps, process_flags)
        Core->>Core: Policy Engine + Decision Protocol -> next PrimitiveEnvelope
        Core-->>TUI: Stream typed state deltas (seq++)
    end

    Core->>HC: terminal.kill & terminal.rm (live run sessions)
    Core->>DB: Persist final RunRecord + run Trajectory Distiller
    Core-->>TUI: RunTerminated(winner_branch, patch_path, eval_summary)
```

---

## 5. Execution Plane: Runtime-Enforced Topologies, Interactions, & Workspaces

### 5.1 How `swarmd` Enforces Boundaries Against Shell-Capable Agents

In the bash prototype ([swarm-debate.sh](swarm-debate.sh)), all four agents ran in the same `$HERE` directory with `--dangerously-skip-permissions` / `--auto`; isolation relied solely on prompt politeness. In Swarm Harness, **every communication edge and filesystem boundary is runtime-enforced**:

1. **Per-Agent Capability Tokens (`SWARM_CAPABILITY_TOKEN`):** When `swarmd` spawns an agent via `hc`'s `terminal.run`, it passes a cryptographically random HMAC token in `env: { SWARM_CAPABILITY_TOKEN, SWARM_SOCKET, SWARM_RUN_ID, SWARM_AGENT_ID }`. All calls to `swarm agent ...` (CLI or MCP) authenticate with this token; `swarmd` derives the caller's identity from the token, never from a spoofable CLI argument like `bb ada ...`.
2. **Hiding Raw `hc` Cross-Talk:** `swarmd` strips `HC_TERMINAL_ID` and overrides `HC_SOCKET` inside spawned agent `env` (or sets a non-existent dummy socket path) so individual agents cannot invoke `hc ls`, `hc read <peer>`, or `hc send <peer>` to bypass the swarm topology.
3. **Filesystem Worktree & Directory Permissions (`0700` Run Vault):** The run's internal state vault (`~/.local/share/swarm-harness/runs/<run_id>/internal/`) is inaccessible to agent sandboxes where OS sandboxing (`bwrap` on Linux, `sandbox-exec` on macOS, restricted ACLs/worktrees on Windows) is active, and even under permissive flags, agents are placed in dedicated **Git Worktrees** (`worktrees/<slot>/`) that contain *only* repository files—never other agents' worktrees or raw blackboard files.

### 5.2 Runtime Topology Enforcement Matrix

`TopologyGraph` inside `swarmd` evaluates `(caller, operation, target)` in $O(1)$ before executing any Execution Plane primitive:

| Topology | Direct `msg.send` | `bb.read` / `bb.post` | `candidate.read_peer` | `hypothesis` Access | Typical Use Case |
|---|---|---|---|---|---|
| **Singleton** | N/A | Self scratchpad | N/A | Full | Baseline single-agent control runs; Phase 0 Charter |
| **Isolated** | **Blocked** (`TopologyDenied`) | **Blocked** (Charter read-only only) | **Blocked** | Create own (`open`); cannot view peers' | Phase 1 independent exploration; blind Best-of-N competition |
| **Star** | Hub $\leftrightarrow$ Spoke only; Spoke $\leftrightarrow$ Spoke **Blocked** | Hub R/W; Spokes read-assigned slice only | Hub reads all; Spokes own only | Hub curates; Spokes propose to Hub | Coordinator/specialist delegation |
| **Hierarchy** | Parent $\leftrightarrow$ Child edges only | Scoped subtree boards | Parent reads children | Aggregated upward | Divide-and-conquer module decomposition |
| **Linear** | Stage $i \rightarrow i+1$ handoff only | Stage $i$ writes artifact $i$; $i+1$ reads $i$ | Upstream predecessor only | Passed forward | Staged pipeline (spec $\rightarrow$ code $\rightarrow$ critique $\rightarrow$ fix) |
| **Sparse** | Explicit directed edge list $E \subseteq A \times A$ | Edge-scoped channels | Permitted neighbors only | Edge-scoped | Ring/expander graphs preventing instant groupthink |
| **Mesh (Fully Connected)** | Any peer $\leftrightarrow$ any peer + broadcast | Shared discussion channels | Configurable (read-only peer diffs) | Shared R/W | Deliberation, peer review, adversarial challenge |
| **Blackboard-Mediated** | **Blocked** (no private DMs) | Full structured namespaces (`findings`, `questions`, `claims`, `drafts`) | Shared integration or indexed candidate refs | Full shared R/W | Incremental collective synthesis, stigmergic implementation |
| **Hybrid** | Per-subgraph overlay rules (e.g., two isolated `Star` teams competing, or `Mesh` reviewers over `Blackboard` builders) | Scoped by subgraph membership | Scoped by subgraph | Scoped + global escalated | Multi-team red/blue or sub-swarm decision arbitration |

### 5.3 Interaction Protocols (Collective Behavior Over Any Topology)

Topology defines *what edges exist*; the **Interaction Protocol** defines *turn structure, required schemas, and completion triggers* over those edges:

| Interaction Protocol | Required Agent Outputs | Turn & Scheduling Semantics | Default Completion Trigger |
|---|---|---|---|
| `independent_exploration` | `hypothesis.open` + `candidate.submit` | Parallel single/multi-turn; zero cross-visibility | $N$ distinct proposals submitted or timeout |
| `delegation` | `bb.post(tasks)` $\rightarrow$ `bb.claim` $\rightarrow$ `candidate.submit` | Hub/lead decomposes; workers execute claimed slices | All delegated tasks resolved |
| `deliberation` | Critique + counter-argument `msg.send` / `bb.post` referencing peer proposals | Round-based or asynchronous clocked turns | All active proposals critiqued & provisional synthesis posted |
| `peer_review` | Structured `review` (`approve` \| `objection` + file:line refs) per candidate | Every peer reviews assigned/all current candidates | Quorum of reviews recorded on latest revision |
| `competition` | Runnable `candidate.submit` in isolated worktrees against shared benchmark | Parallel isolated implementation cycles with private local test feedback | Benchmark deadline or $K$ runnable candidates ready |
| `blackboard_collaboration` | Atomic `bb.claim(module)` + commits to shared integration worktree + `bb.post(findings)` | Lease-locked file/module claims to prevent edit collisions | Integration target builds and passes smoke checks |
| `negotiation` | Trade-off proposals + Pareto/constraint concession vectors | Iterative offer/counter-offer rounds | Mutually acceptable pareto/compromise candidate reached |
| `adversarial_reasoning` | Red-team falsification tests, counterexamples, `objection`s (`signoff` disabled until challenge answered) | Explicit Prosecutor / Defender or mutual falsification assignment | Every surviving hypothesis withstands falsification suite |
| `synthesis` | Combined `candidate.submit` citing parent candidate diffs/strengths | Designated synthesizer(s) or collaborative merge | Synthesized candidate incorporates cited elements |
| `emergent_coordination` | Agents self-organize roles, claims, and `propose` protocol refinements | Free-form within active topology & budget guardrails | Swarm proposes `eval.request` / `decision.resolve` |

### 5.4 Workspace Isolation & Dynamic Remapping Mechanics

To let a swarm switch smoothly between **isolated competing edits** and **collaborative shared edits** mid-run without losing session continuity:

1. **Stable Agent Workspace Path via Symlink Indirection:**
   - Every agent $a$ is launched via `hc` with `cwd` set to `~/.local/share/swarm-harness/runs/<run_id>/views/<a>/workspace`.
   - `workspace` is a directory symlink (junction on Windows) managed atomically by `swarmd`'s `WorkspaceManager`.
2. **Git Worktree Backing Store:**
   - **Isolated / Competition Mode:** `views/ada/workspace` $\rightarrow$ `worktrees/cand-ada/` (`git worktree add -b swarm/<run_id>/cand-ada`). Each agent edits, commits, and runs local commands in complete isolation without touching the user's primary working tree!
   - **Mesh Deliberation / Peer Review Mode:** Each agent keeps its own `workspace`, and `swarmd` populates `views/<a>/peers/<peer_name>` (read-only bind mount or read-only snapshot/worktree checkout) + unified `.patch` summaries so peers can inspect and critique competing code without overwriting each other.
   - **Blackboard Collaborative Implementation Mode:** `swarmd` creates `worktrees/integration/` (branched from the selected base/provisional synthesis), repoints participating agents' `views/<a>/workspace` symlinks to `worktrees/integration/`, and activates `bb.claim` path-lease checks (`git` pre-commit hook installed by `swarmd` rejects edits outside claimed paths if strict leasing is enabled).
   - **Non-Git Fallback:** If the target directory is not a git repo, `swarmd` initializes an ephemeral shadow git repo inside `runs/<run_id>/shadow.git` (honoring `.gitignore`), giving non-git folders identical branching, diffing, and worktree superpowers!

> [!TIP]
> **Handling Harnesses That Cache Realpath CWDs:** Some individual harnesses resolve symlinks once at startup (`realpath(cwd)`). Each `HarnessAdapter` declares `cwd_rebind_strategy: SymlinkLive | RespawnWithHandoff`. When a harness caches realpath and a workspace switch changes the underlying worktree, `swarmd` saves a compact structured handoff (`SESSION_CONTINUATION.md` + transcript summary), cleanly restarts that `hc` session in the new worktree in ~2 seconds, and injects the continuation automatically.

### 5.5 Walkthrough: Executing the 7-Phase Emergent Python Optimization Trajectory

Here is how the exact 7-phase adaptive sequence from [swarm-harness-project.md](swarm-harness-project.md) executes mechanistically on `swarmd` without pre-baking a static workflow:

| Phase | Active Primitives Applied by `swarmd` | Runtime Enforcement (`Topology` + `Workspace`) | Trigger Emitted to Advance |
|---|---|---|---|
| **1. Independent Exploration** | `topology.reconfigure(isolated)`<br>`workspace.reconfigure(per_agent_worktree)`<br>`interaction.switch(independent_exploration)`<br>`decision.switch(no_decision)` | 5 agents (`a1..a5`) in 5 isolated git worktrees. `msg.send` & `bb.read` return `TopologyDenied`. Each profiles the Python app independently and calls `swarm agent candidate submit` + `hypothesis.open`. | `5` candidates submitted $\rightarrow$ `InteractionTrigger(proposals_ready=5)` fires. Policy Engine transitions to Phase 2. |
| **2. Deliberation** | `topology.reconfigure(mesh)`<br>`workspace.reconfigure(readonly_peer_mounts)`<br>`interaction.switch(deliberation)`<br>`decision.switch(synthesis, provisional=true)` | `msg.send` (peer & broadcast) unlocked; `peers/a1..a5` mounted read-only. Agents receive `<swarm-turn phase="2">` via `hc send`, critique proposals, and post a provisional synthesis (`hyp_vectorize` + `hyp_cache`). | `EvalPlane` (Process Evaluator) runs automatically on Phase 2 deliberation trace and flags `premature_convergence: 0.84` (`hyp_async_io` from `a4` was dropped without falsification!). |
| **3. Adversarial Review** | `hypothesis.reopen(hyp_async_io)`<br>`interaction.switch(adversarial_reasoning)`<br>`decision.switch(no_decision, preserve_competing=true)` | Same `mesh` topology, but `signoff` disabled; agents assigned adversarial roles must post concrete counter-benchmarks or edge-case proofs against `hyp_vectorize`, `hyp_cache`, and `hyp_async_io`. | 3 surviving orthogonal hypotheses (`H1`, `H2`, `H3`) withstand falsification; agents propose `SWITCH_INTERACTION -> blackboard_collaboration` to build runnable prototypes. |
| **4. Collaborative Implementation** | `topology.reconfigure(blackboard)`<br>`workspace.reconfigure(per_candidate_worktree, slots=[H1,H2,H3])`<br>`interaction.switch(blackboard_collaboration)`<br>`decision.switch(no_decision)` | Direct DMs disabled; structured blackboard active (`claims`, `findings`). Agents claim implementation tasks across candidate branches `H1`, `H2`, `H3` and submit runnable commits. | All 3 candidate branches build cleanly (`candidate.submit` × 3). Policy dispatches Phase 5 competition + external benchmark. |
| **5. Competition + Benchmarks** | `topology.reconfigure(isolated)`<br>`workspace.reconfigure(per_candidate_worktree)`<br>`interaction.switch(competition)`<br>`decision.switch(best_of_n)`<br>`eval.request(artifact, [H1,H2,H3])` | Candidate teams isolated in `H1`, `H2`, `H3` worktrees for final tuning; Clean-Room Benchmark Evaluator checks out each commit into an untouched `eval-sandbox` and runs `pytest` + `pyperf` benchmarks. | `EvaluationResult` returns: `H1: 3.1x (pass)`, `H2: 1.8x (pass)`, `H3: 3.4x (fails memory cap)`. `BestOfN` ranks `H1` first, `H2` second; Policy switches to final verification review before accepting. |
| **6. Peer Review (Truth Wins)** | `topology.reconfigure(mesh)`<br>`workspace.reconfigure(readonly_peer_mounts, focus=H1)`<br>`interaction.switch(peer_review)`<br>`decision.switch(truth_wins)` | All agents inspect `H1`'s diff and benchmark trace in `mesh` mode attempting to find correctness bugs (race conditions, edge inputs); any newly proposed regression test is executed by `EvalPlane`. | `EvalPlane` confirms `constraints_satisfied: true`, `regression_tests: 100% pass`, `unresolved_issues: []`. `TruthWins` invariant is satisfied! |
| **7. Accept & Terminate** | `workspace.promote_candidate(H1)`<br>`run.terminate(accepted, winning=[H1])` | `H1` branch/patch exported to workspace; `hc` sessions terminated; `events.jsonl`, `ledger.db`, and 7-step trajectory distilled into RSI store. | Run complete. |

---

## 6. Session Substrate (`hc`) & Individual Harness Adapter Layer

### 6.1 `hc` (`herdr-core`) Integration Contract

Inspection of `hc schema` and `hc --skill` confirms that `herdr-core` exposes a complete **OpenRPC JSON-RPC 2.0** interface over `hc connect` (`hello { framed: true }`). `swarm-hc` integrates with `hc` using four mechanisms:

1. **Persistent Framed Control Channel:** `swarmd` opens one long-lived `hc connect` child stream at startup, sends `hello { framed: true }`, and multiplexes all RPC requests (`terminal.run`, `terminal.send`, `terminal.interrupt`, `terminal.kill`, `terminal.rm`, `terminal.read`, `terminal.list`).
2. **Zero-Polling Push Telemetry (`events.subscribe`):**
   - Every agent terminal is launched with `labels: { "swarm": "1", "swarm_run": "<run_id>", "swarm_agent": "<name>", "swarm_harness": "<kind>" }`, `no_parent: true`, and `outlive_parent: true` (so a `swarmd` hot-restart never orphans or kills live agents!).
   - `swarmd` calls `events.subscribe({ labels: { "swarm_run": "<run_id>" } })`, receiving an initial snapshot plus real-time ordered events (`created`, `status`, `turn`, `lost`, `restarted`, `finished`, `removed`) and 15-second heartbeats (`missed` triggers automatic re-snapshot).
3. **OSC 7501 Native State Machine (Never Screen-Scraping):**
   - `hc` tracks each coding agent's OSC 7501 terminal state: `idle`, `working`, `done`, `blocked`, `error`, plus monotonic `turn` counters and `first_message: { sent, reason }`.
   - If `first_message.sent == false` (e.g., workspace trust dialog or slow boot), `swarmd` inspects `terminal.read --lines 0` immediately rather than dropping the initial prompt.
   - If status transitions to `blocked` (permission prompt or interactive question), `swarmd` **never uses `--force` to blind-bypass permissions**; it emits an `AgentBlocked` event to the Cockpit TUI so the human can press `a` (`hc attach <addr>`) or answer via escalation.
4. **Safe Turn-Gated Steering Delivery:**
   - `swarmd` queues incoming `<swarm-turn>` notifications per agent and calls `terminal.send` only when the agent's status is `idle` or `done`.
   - When an urgent control primitive (`topology.reconfigure`, `run.pause`, `agent.retire`) requires immediate preemption of a `working` turn, `swarmd` calls `terminal.interrupt` (which sends `Esc` for status-reporting harnesses or `Ctrl+C`), waits for `idle`, and then delivers the new phase envelope.

### 6.2 Five-Harness Empirical Adapter Matrix

Verified against locally installed versions (`claude 2.1.337`, `codex 0.174.0`, `agy 1.5.25`, `opencode 1.19.6`, `pi 0.87.1`):

| Harness | Launch `argv` Pattern (Interactive Mode Required by `hc`) | Effort / Thinking Mapping | System Prompt & Capability Injection | Permission & Trust Handling | Token / Session Telemetry Source |
|---|---|---|---|---|---|
| **Claude Code** (`claude`) | `claude --model <M> --effort <low\|medium\|high\|max> --append-system-prompt <SWARM_PROMPT> --mcp-config <RUN_MCP_JSON> [PERM_FLAGS] <INIT_TASK>` | Native `--effort` (`low`, `medium`, `high`, `max`) | Native `--append-system-prompt` + per-run `--mcp-config` pointing to `swarm agent mcp` + `swarm` on `PATH` | `auto_worktree`: `--dangerously-skip-permissions` inside isolated worktree; `interactive`: standard prompts surfaced via `blocked` | `~/.claude/projects/.../<session>.jsonl` usage parser |
| **Codex** (`codex`) | `codex --no-daemon --model <M> -c model_reasoning_effort=<low\|medium\|high\|xhigh> -c mcp_servers.swarm=... [PERM_FLAGS] <INIT_TASK>` | `-c model_reasoning_effort=...` (**Note:** `--no-daemon` is mandatory per `hc --skill` so commands stay inside `hc`!) | `-c` inline MCP config + preamble in `<INIT_TASK>` + `swarm` on `PATH` | `auto_worktree`: `--dangerously-bypass-approvals-and-sandbox` (or `--full-auto` workspace-write sandbox!) | `~/.codex/sessions/.../rollout-*.jsonl` token usage parser |
| **Antigravity CLI** (`agy`) | `agy --model <M> --effort <low\|medium\|high\|xhigh\|max> --prompt-interactive <INIT_TASK>` | Native `--effort` (`low`, `medium`, `high`, `xhigh`, `max`) | Scoped `.gemini/` / MCP registration in isolated config/worktree + `<INIT_TASK>` preamble + `swarm` on `PATH` | `auto_worktree`: `--dangerously-skip-permissions`; workspace pre-trust managed via atomic file lock with crash-safe journal (fixing `swarm-debate.sh`'s race condition!) | `~/.gemini/antigravity-cli/brain/<conv>/.../transcript.jsonl` |
| **OpenCode** (`opencode`) | `opencode --mini --model <provider/M> [--auto] --prompt <INIT_TASK>` | Model suffix / config JSON (`OPENCODE_CONFIG`) | `OPENCODE_CONFIG` dynamic MCP injection (`swarm agent mcp`) + `<INIT_TASK>` preamble + `swarm` on `PATH` | `auto_worktree`: `--auto` | `opencode export <sessionID>` JSON usage extractor |
| **pi** (`pi`) | `pi --model <provider/M[:thinking]> --append-system-prompt <SWARM_PROMPT> --session-dir <RUN_AGENT_SESSION_DIR> <INIT_TASK>` | Native `:thinking` suffix (`minimal`, `low`, `medium`, `high`, `xhigh`) | Native `--append-system-prompt` + `--session-dir` inside run vault + `swarm` on `PATH` | Configurable tool flags + isolated git worktree | Direct JSONL session file in `<RUN_AGENT_SESSION_DIR>` |

### 6.3 Dual Capability Surface: MCP + Universal CLI Fallback

Every spawned agent receives **both**:
1. **MCP Server (`swarm agent mcp`):** Exposes typed tools (`swarm_status`, `swarm_msg_send`, `swarm_bb_read`, `swarm_bb_post`, `swarm_bb_claim`, `swarm_hypothesis_open`, `swarm_candidate_submit`, `swarm_propose_primitive`) with dynamic tool descriptions reflecting the *current* topology and interaction protocol.
2. **CLI Subcommands (`swarm agent <cmd>`):** Identical 1-to-1 commands (`swarm agent bb read`, `swarm agent candidate submit --summary "..."`, etc.) for harnesses or models that prefer bash tool calls or lack per-session MCP flags.

### 6.4 Normalized Pairing Record (`AgentPairingSpec`)

To support rigorous experiments holding the model fixed across harnesses—or varying the model inside one harness—`swarmd` resolves and logs every agent launch in two layers:

```json
{
  "pairing_id": "pair_01JMV9_bo",
  "agent_name": "bo",
  "harness": {
    "id": "codex",
    "binary_path": "/home/albert/.nvm/versions/node/v24.18.0/bin/codex",
    "version": "0.174.0"
  },
  "model": {
    "provider": "openai",
    "model_id": "gpt-6.2-sol",
    "family": "gpt-6.2"
  },
  "normalized_knobs": {
    "effort_tier": "xhigh",
    "permission_profile": "auto_worktree",
    "workspace_isolation": "git_worktree",
    "capability_surface": ["mcp", "cli"]
  },
  "harness_specific": {
    "argv_flags": ["--no-daemon", "-c", "model_reasoning_effort=xhigh", "--full-auto"],
    "cwd_rebind_strategy": "symlink_live"
  }
}
```

### 6.5 Mid-Run Protocol Switch Envelope (`<swarm-turn>`)

When `swarmd` switches topology, interaction, or decision protocol mid-run, live sessions receive a concise, deterministic XML/Markdown delta via `hc` `terminal.send`:

```xml
<swarm-turn run="run_20261206_a7f3" seq="88" phase="3" trigger="premature_convergence_detected">
  PROTOCOL CHANGE:
  - Topology: mesh (peer messaging enabled)
  - Interaction: adversarial_reasoning (sign-offs disabled; falsify competing hypotheses)
  - Decision: no_decision (preserve competing hypotheses)
  - Reopened Hypothesis: hyp_async_io (see `swarm agent bb read`)
  REQUIRED NEXT OUTPUT:
  Run falsification checks against at least one peer hypothesis and post evidence via `swarm_bb_post` or `swarm agent bb post findings "..."`.
</swarm-turn>
```

---

## 7. Control Plane: Decision Protocols, Policy Engine, & Resource Governance

### 7.1 Pluggable Decision Protocol Engine

Decision-making is decoupled from interaction and implemented as a trait `DecisionEngine` supporting all **3 implementation classes** and **12 selection mechanisms**:

| Implementation Class | How `swarmd` Executes It | Supported Selection Mechanisms |
|---|---|---|
| **1. Deterministic Function** | Pure Rust state reducer over structured votes, evaluator score vectors, and constraint flags | `majority_voting`, `unanimity`, `weighted_voting` (weights from historical RSI `PairingPrior` competence scores!), `truth_wins`, `best_of_n`, `satisficing`, `pareto_selection` (non-dominated frontier over multi-metric eval vectors), `no_decision` |
| **2. Agentic Sub-Swarm** | `swarmd` instantiates a bounded **child run** (`parent_run_id = run_id`, slice of parent budget) with its own topology, interaction, and termination rule to adjudicate or combine candidates | `argument_based_selection`, `synthesis`, `delegated_authority`, `external_arbitration` |
| **3. Emergent Process** | Peers propose a `decision.switch` + resolution rule via `swarm agent propose` once candidate landscape is understood; Policy Guard verifies hard invariants before ratifying | Any mechanism proposed & ratified by quorum within policy constraints |

> [!IMPORTANT]
> **Hard Invariant on `truth_wins` and `satisficing`:** Neither protocol can resolve to `accepted` based solely on agent self-assertion or peer applause. `swarmd` enforces `eval.constraints_satisfied == true` from an independent `ArtifactEvaluation` run before unlocking `run.terminate(accepted)`.

### 7.2 Five Control Loci Under One Engine

`run.create` selects one of five control models (`hybrid` by default):

1. **`static`**: Executes a declarative phase DAG/list supplied in a run recipe (`recipe.toml` / primitives), useful for controlled A/B research baselines.
2. **`deterministic_adaptive`**: Built-in rule table maps `(PhaseMetrics, EvaluationResult)` $\rightarrow$ `PrimitiveEnvelope[]` (e.g., *"if `premature_convergence > 0.75`, switch interaction to `adversarial_reasoning` and reopen top minority hypothesis"*).
3. **`centralized_agentic`**: A dedicated Supervisor Agent receives `EvaluationResult` and process telemetry at phase boundaries and emits control primitives.
4. **`decentralized_agentic`**: Swarm peers propose and ratify control transitions via quorum; runtime enforces only budget/safety bounds.
5. **`hybrid` (Default)**: Any peer or evaluator can propose control actions (`EVALUATE`, `REOPEN`, `SWITCH_INTERACTION`, `EXPAND`, `FORK`, `TERMINATE`); deterministic adaptive triggers handle process pathologies automatically; `swarmd` enforces hard constraints, anti-thrash cooldowns, and optional human veto windows.

### 7.3 Resource Governance, Failure Handling, & Daemon Recovery

- **Preemptive Budget Accounting:** Tracks elapsed wall time, active `hc` sessions, cumulative tokens/USD (polled from harness transcripts + evaluator API calls). At 80% budget, injects `<swarm-budget-warning>`; at 95%, locks `EXPAND`/`FORK` and transitions to wrap-up decision + final evaluation; at 100%, executes `run.terminate(budget_exhausted)` preserving best verified candidate.
- **Stalled / Crashed Agent Handling:**
  - `hc` `lost`/`finished` unexpected exit $\rightarrow$ policy marks agent failed, retains its worktree commits, and either respawns (`agent.spawn`) or continues with $N-1$ peers (never silently bricking the run on unanimity: unanimity dynamically scopes to *live healthy roster* or escalates if quorum drops below minimum).
  - Turn timeout without tool/blackboard progress $\rightarrow$ `terminal.interrupt` + diagnostic prompt; second consecutive stall $\rightarrow$ retire & replace pairing.
- **Crash-Only `swarmd` Recovery:** On startup, `swarmd` replays uncommitted `events.jsonl` tails to rebuild exact in-memory state and queries `hc` `terminal.list({ labels: { "swarm": "1" } })` to rebind all surviving agent PTYs seamlessly.

---

## 8. Evaluation Plane: Independent Verification & Process Diagnostics

### 8.1 Producer–Evaluator Firewall

To prevent reward hacking (such as an agent deleting a failing assertion in `tests/test_parser.py` to make `pytest` pass!):
1. **Clean-Room Verification Worktree (`eval-sandbox`):** When `eval.request(artifact, candidate_ids)` runs, `swarmd` checks out `base_sha` into an untouched temporary directory, applies *only* allowed source paths from the candidate commit, and overlays **protected evaluation paths** (`tests/`, `benches/`, Charter evaluation scripts) straight from `base_sha` (any candidate modifications to `tests/` are reported separately as `proposed_test_additions` for explicit review!).
2. **Subprocess Isolation:** Deterministic evaluators execute via `hc`'s `machine.exec` (clean process group, strict timeout, exact stdout/stderr capture, zero TTY/agent state).

### 8.2 Structured Evaluation Contract

```json
{
  "eval_id": "eval_01JMVA882",
  "run_id": "run_20261206_114500_a7f3",
  "at_seq": 114,
  "category": "both",
  "artifact": {
    "scores": {
      "cand-H1": { "composite": 0.94, "speedup_x": 3.12, "tests_pass_rate": 1.0 },
      "cand-H2": { "composite": 0.71, "speedup_x": 1.81, "tests_pass_rate": 1.0 },
      "cand-H3": { "composite": 0.20, "speedup_x": 3.44, "tests_pass_rate": 0.88 }
    },
    "confidence": 0.93,
    "constraints_satisfied": { "cand-H1": true, "cand-H2": false, "cand-H3": false },
    "unresolved_issues": [
      { "candidate": "cand-H3", "severity": "high", "detail": "Exceeds 256MB RSS limit on 10M-row fixture" }
    ],
    "information_gaps": ["Concurrent reader thread-safety not yet stressed"]
  },
  "process": {
    "diversity_index": 0.68,
    "premature_convergence_risk": 0.19,
    "stagnation_turns": 0,
    "comm_to_artifact_ratio": 0.27,
    "minority_hypothesis_supported": false,
    "unaddressed_objections": []
  },
  "recommended_action": "SWITCH_INTERACTION:peer_review"
}
```

### 8.3 Built-In Collective Process Diagnostics

Process diagnostics run continuously in `swarmd` at low cost (mostly deterministic graph/diff/text metrics, escalating to a lightweight judge model only on ambiguity):

| Pathology | Computable Signal in `EvalPlane` | Adaptive Control Trigger |
|---|---|---|
| **Premature Convergence / Groupthink** | High pairwise AST/diff Jaccard similarity ($>0.80$) across candidates early in budget, OR unanimous `signoff`s with zero `objection`/counter-evidence events | `SWITCH_INTERACTION(adversarial_reasoning)` or `EXPAND` with an orthogonal model family |
| **Minority Hypothesis Neglect** | A `hypothesis` with non-empty supporting evidence (`refs[]`) transitions to `discarded` or is omitted from `synthesis` without any falsifying `EvaluationResult` or `objection` | `hypothesis.reopen` + `minority_hypothesis_supported: true` |
| **Agent / Collective Stagnation** | $K$ consecutive turns where best verified score $\Delta < \epsilon$ and candidate diffs repeat prior AST hashes | `FORK` new strategy, `RECONFIGURE` topology, or `ESCALATE` |
| **Excessive Communication Overhead** | Ratio of `msg.send`/`bb.post` tokens to `candidate.submit` diff + verification events exceeds threshold ($>4:1$ after initial deliberation) | `RECONFIGURE(isolated)` or `SWITCH_INTERACTION(competition)` to force concrete artifacts |

---

## 9. Client Protocol & Multi-Surface Operator Experience

### 9.1 Reconciling "Feels Like `claude` / `codex`" With "Multi-Pane Cockpit"

There is no contradiction between CLI simplicity and cockpit observability when **entry is progressive**:
- `swarm "fix flaky auth race condition"` — Launches just like `claude` or `codex`, immediately opening the Cockpit TUI focused on theUnified Input Bar while Phase 0 Aim Hardening streams live in the upper panes.
- `swarm run --headless --yes "..."` — Streams structured NDJSON or concise progress lines to stdout and exits with `0`/`1` for CI scripts and `swarm bench`.
- `swarm ctl <primitive> ...` — Scriptable one-shot CLI primitive calls against a live `run_id`.

### 9.2 Five-Pane Ratatui Cockpit Layout

```text
┌─ Swarm Harness ─ run_a7f3 ─ [Mesh · Adversarial Review · NoDecision] ── Phase 3 ── $1.42 / $5.00 ─ 04:18 ─┐
│ [1] ROSTER & TOPOLOGY                         │ [2] BLACKBOARD · HYPOTHESES · CANDIDATES                  │
│ ● ada  claude/opus-5.5 (max)   working  t3    │ [Hypotheses*] [Findings (12)] [Messages (9)] [Diffs (3)]  │
│ ● bo   codex/gpt-6.2   (xhigh) idle     t4    │ ★ H1 Vectorized batch tokenizer   [SUPPORTED] score: 0.94 │
│ ● di   agy/gemini-4    (high)  working  t5    │ ↻ H3 Async mmap prefetcher        [REOPENED]  testing...  │
│ ○ ev   pi/deepseek-r2  (high)  done     t6    │ ✗ H2 Naive regex LRU cache        [FALSIFIED] lock Stall  │
│ Edges: Mesh (all<->all) | Isolation: ReadPeer │ Latest: bo challenged H2 with 8-thread contention trace   │
├───────────────────────────────────────────────┼───────────────────────────────────────────────────────────┤
│ [3] EVALUATION & RSI INSTRUMENT               │ [4] LIVE EVENT & TRANSCRIPT STREAM          [Filter: All] │
│ Best Verified: cand-H1 (3.12x, pytest 48/48)  │ 11:42:08 [EVAL] Premature convergence 0.84 -> reopened H3 │
│ Gaps: Concurrent reader stress test pending   │ 11:42:11 [CTRL] interaction.switch -> adversarial         │
│ Process: Diversity 0.68 [OK] | Stag: 0 turns  │ 11:42:19 [ada]  Posted benchmark counterexample on H2     │
│ RSI Match: Iso->Mesh->Adv->Comp (+24% winrate)│ 11:42:31 [di]   Submitted stress fixture in cand-H3       │
├───────────────────────────────────────────────┴───────────────────────────────────────────────────────────┤
│ [5] STEER / PRIMITIVES (Tab: panes | Ctrl+P: palette | a: hc attach selected | /: primitives | Enter: NL) │
│ > focus di on thread-safety benchmark for H1, then run evaluation                                         │
│   └─ Operator Preview: [msg.send -> di] then [eval.request(artifact, cand-H1)]   (Enter: apply, Esc: edit)│
└───────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**Key Ergonomic Details:**
- **1-Key Raw Terminal Takeover (`a`):** Selecting `ada` in Pane 1 and pressing `a` suspends Ratatui's alternate screen and invokes `hc attach <ada_addr>`, putting the human directly inside Claude Code's live PTY. Pressing `Ctrl+\` detaches cleanly back into the Cockpit with zero state loss.
- **Flicker-Free Rendering:** Ratatui maintains a local view-model updated solely from `swarmd`'s `seq`-ordered delta stream, coalescing high-rate events at 30 FPS (33 ms frame ticks) and skipping layout passes on clean panes.
- **Unified Command Surface:** Typing `/` autocompletes canonical primitives from the `swarm-proto` registry; `Ctrl+P` opens a fuzzy Command Palette; typing plain English invokes the **Small Operator Agent** and renders an inline preview of the translated `PrimitiveEnvelope`s before execution.

### 9.3 Client Control & Event Wire Protocol

- **Local Primary Transport:** Framed JSON-RPC 2.0 over `$XDG_RUNTIME_DIR/swarm/swarmd.sock` (`0600` permissions) on Linux/macOS and `\\.\pipe\swarmd-<username>` on Windows.
- **Web-Ready Secondary Transport:** Optional `127.0.0.1:<port>` HTTP + WebSocket endpoint authenticated with a per-session bearer token, speaking the exact same JSON-RPC 2.0 messages so the future HTML frontend is a zero-translation sibling of the TUI.
- **Reconnect & State Sync (`run.subscribe`):**
  - Client sends `run.subscribe({ run_id, after_seq: last_seen_seq })`.
  - If `after_seq == 0` (fresh attach), `swarmd` returns `{ snapshot: FullRunView, snapshot_seq: S }` followed by live `RunEvent { seq > S }` notifications.
  - If `after_seq > 0` (reconnect after TUI restart or network blip), `swarmd` streams exact missed events `after_seq + 1 .. current_seq` directly from `events.jsonl` and seamlessly resumes live push.

---

## 10. Event-Sourced Run Ledger, Replay, & Recursive Self-Improvement (RSI)

### 10.1 Storage Layout

```text
~/.local/share/swarm-harness/
├── ledger.db                        # Cross-run analytical SQLite database (WAL mode)
└── runs/
    └── run_20261206_114500_a7f3/
        ├── manifest.json            # Objective, resolved AgentPairingSpecs, initial & final hashes
        ├── events.jsonl             # Strictly monotonic seq=1..N log of every envelope, msg, status, eval
        ├── repo.bundle              # Git bundle containing base_sha + all candidate/phase commit refs
        └── artifacts/               # Benchmark JSONs, patches, distilled lesson cards
```

### 10.2 Analytical SQLite Schema (`ledger.db`)

Designed explicitly so researchers and the RSI engine can query **mechanism sequences** and **model/harness pairings** independently or jointly:

```sql
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT REFERENCES runs(run_id), -- Non-null for decision sub-swarms & counterfactual forks
    created_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    task_category TEXT NOT NULL,                -- e.g. 'perf_opt', 'bugfix', 'arch_design', 'research'
    repo_fingerprint TEXT,
    raw_aim TEXT NOT NULL,
    hardened_charter_json TEXT NOT NULL,
    control_model TEXT NOT NULL,
    outcome TEXT,                               -- 'accepted', 'aborted', 'budget_exhausted', 'failed'
    final_best_score REAL,
    constraints_satisfied INTEGER,
    total_wall_ms INTEGER,
    total_tokens INTEGER,
    total_cost_usd REAL,
    trajectory_signature TEXT NOT NULL          -- Canonical sequence key, e.g. 'iso:indep:none->mesh:delib:synth->...'
);

CREATE TABLE agent_pairings (
    pairing_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    agent_name TEXT NOT NULL,
    harness_id TEXT NOT NULL,                   -- 'claude', 'codex', 'agy', 'opencode', 'pi'
    harness_version TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    effort_tier TEXT,
    permission_profile TEXT NOT NULL,
    harness_specific_json TEXT NOT NULL,
    turns_completed INTEGER DEFAULT 0,
    tokens_used INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0.0,
    candidates_submitted INTEGER DEFAULT 0,
    contributed_to_winner INTEGER DEFAULT 0     -- 1 if authored or co-authored accepted candidate
);

CREATE TABLE phase_trajectories (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    phase_index INTEGER NOT NULL,
    start_seq INTEGER NOT NULL,
    end_seq INTEGER,
    topology TEXT NOT NULL,
    interaction_protocol TEXT NOT NULL,
    decision_protocol TEXT NOT NULL,
    entry_trigger TEXT NOT NULL,                -- What caused entry into this phase
    score_before REAL,
    score_after REAL,
    score_delta REAL,                           -- Marginal verified value added by this mechanism step!
    diversity_after REAL,
    cost_delta_usd REAL,
    wall_delta_ms INTEGER,
    PRIMARY KEY (run_id, phase_index)
);

CREATE TABLE evaluations (
    eval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    at_seq INTEGER NOT NULL,
    phase_index INTEGER NOT NULL,
    evaluator_kind TEXT NOT NULL,
    result_json TEXT NOT NULL
);

CREATE TABLE rsi_policy_priors (
    prior_id TEXT PRIMARY KEY,
    task_category TEXT NOT NULL,
    context_condition TEXT NOT NULL,            -- e.g. 'phase=deliberation & premature_convergence>0.75'
    recommended_transition TEXT NOT NULL,       -- e.g. 'mesh:adversarial_reasoning:no_decision'
    supporting_runs_count INTEGER NOT NULL,
    mean_score_delta REAL NOT NULL,
    mean_cost_usd REAL NOT NULL,
    confidence_interval REAL NOT NULL,
    evidence_run_ids_json TEXT NOT NULL
);

CREATE TABLE rsi_lessons (
    lesson_id TEXT PRIMARY KEY,
    source_run_id TEXT NOT NULL REFERENCES runs(run_id),
    scope TEXT NOT NULL,                        -- 'global', 'task_category:<x>', 'repo:<fingerprint>', 'pairing:<h>:<m>'
    statement TEXT NOT NULL,
    verification_basis TEXT NOT NULL,           -- Must cite verified eval delta, never unverified agent opinion
    times_retrieved INTEGER DEFAULT 0,
    empirical_lift REAL DEFAULT 0.0             -- Updated across subsequent runs that used vs. omitted lesson
);
```

**Example Research Queries Enabled Immediately:**
- *Compare models holding harness fixed:* `SELECT model_id, AVG(contributed_to_winner), AVG(cost_usd) FROM agent_pairings JOIN runs USING(run_id) WHERE harness_id = 'codex' AND task_category = 'perf_opt' GROUP BY model_id;`
- *Compare harnesses holding model fixed:* `SELECT harness_id, AVG(final_best_score), AVG(total_wall_ms) FROM agent_pairings JOIN runs USING(run_id) WHERE model_id = 'claude-opus-5-5' GROUP BY harness_id;`
- *Optimize collective-intelligence sequences:* `SELECT trajectory_signature, COUNT(*), AVG(final_best_score), AVG(total_cost_usd) FROM runs WHERE task_category = 'perf_opt' GROUP BY trajectory_signature;`

### 10.3 Two-Tier Replay & Counterfactual Experimentation

1. **Deterministic State & Scrubber Replay (Zero LLM Calls):**
   - `swarm replay <run_id>` opens the Cockpit TUI in timeline-scrubber mode. Stepping backward/forward across `seq = 1..N` reconstructs the exact roster, topology graph, blackboard state, candidate diffs (from `repo.bundle`), and evaluation cards at that instant.
2. **Counterfactual Branch Replay (Live Reruns From Checkpoints):**
   - Because every `candidate.submit` and phase boundary records git refs in `repo.bundle` plus structured blackboard state in `events.jsonl`, a researcher can run:
     ```bash
     swarm fork run_20261206_a7f3 --at-seq 55 --apply 'interaction.switch(competition)'
     ```
   - `swarmd` restores the exact git worktrees and blackboard as of `seq 55`, links `parent_run_id`, and executes the alternative policy sequence—enabling **causal A/B testing of control decisions** from identical mid-run states!

### 10.4 Evidence-Gated Recursive Self-Improvement (RSI) Loop

To ensure RSI produces **measurable improvement rather than accumulated prompt folklore**:
1. **Post-Run Trajectory Distiller:** Runs after `run.terminate`. It computes per-phase marginal `score_delta / cost_delta` across `phase_trajectories`, updates Bayesian/UCB statistics in `rsi_policy_priors` and `(model × harness)` competence tables, and extracts at most 1–3 concise `rsi_lessons` **only when backed by an `EvaluationResult` transition** (e.g., *"On Python perf tasks, inserting `adversarial_reasoning` when convergence > 0.75 recovered a 3.1x candidate after synthesis stalled at 1.8x"*).
2. **Phase 0 Retrieval With Exploration Floor ($\epsilon$-Bandit):** During Aim Hardening, `swarmd` retrieves top `rsi_policy_priors` and `PairingPriors` for the inferred `task_category`, while reserving configurable exploration probability (e.g. 15% in research mode) to test under-sampled pairings or transitions.
3. **Validation via `swarm bench`:** Built-in benchmark runner executes task suites across `(Policy A vs. Policy B)` or `(RSI-enabled vs. Cold-start)` with fixed random seeds/base commits, promoting lessons/priors to defaults only when verified pass-rate or score-per-dollar improves.

---

## 11. Cross-Platform Support, Credentials, Licensing, & Web Architecture

### 11.1 Cross-Platform Execution Matrix (Linux, macOS, Windows)

| Concern | Linux | macOS | Windows |
|---|---|---|---|
| **Session Substrate** | `hc` daemon + systemd linger detection | `hc` `.app` bundle + `launchd` survival | `hc` + Win32 ConPTY & Job Object cleanup |
| **`swarmd` IPC** | Unix Domain Socket (`$XDG_RUNTIME_DIR/swarm/swarmd.sock`) | Unix Domain Socket (`~/Library/Application Support/swarm/swarmd.sock`) | Named Pipe (`\\.\pipe\swarmd-<user>`) via `tokio::net::windows::named_pipe` |
| **Workspace View Link** | POSIX symlink (`ln -sfn`) | POSIX symlink (`ln -sfn`) | Directory Junction (`CreateSymbolicLinkW` / junction—requires no admin elevation!) |
| **Distribution** | Static musl/gnu tarball, Cargo, AUR/deb, `curl \| sh` on `swarmharness.dev` | Signed universal binary, Homebrew tap (`brew install swarmharness/tap/swarm`) | Signed `.exe` zip, `winget`, `cargo install` |

### 11.2 Credentials & Permission Safety

- **Zero Credential Hoarding:** Swarm Harness does **not** ask users to paste OAuth tokens or duplicate API keys into a separate vault. Because `hc` spawns terminals inside the user's authenticated login environment, `claude`, `codex`, `agy`, `opencode`, and `pi` automatically use their native keyring/login sessions (`~/.claude`, `~/.codex`, `~/.gemini`, env vars).
- **Evaluator Keys:** Optional LLM-judge evaluators reuse standard provider env vars (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`) or run through a clean single-shot `hc` harness invocation so subscription-authenticated users don't even need separate raw API keys!
- **Replacing Ad-Hoc Config Mutation:** Unlike [swarm-debate.sh](swarm-debate.sh)'s direct rewrite of `~/.gemini/antigravity-cli/settings.json`, `swarmd` manages any harness trust entries via an advisory-locked, reference-counted state journal (`trust_leases.json`) reconciled on every `swarmd` startup, ensuring crashed runs never leave dangling trust entries or clobber concurrent runs.

### 11.3 Recommended Open-Source License

- **Apache License 2.0** (or dual `MIT OR Apache-2.0`, standard in the Rust ecosystem): fulfills the owner's explicit requirement for **free, unrestricted personal, academic, and commercial use with zero monetization**, while providing an explicit contributor patent grant and trademark clarity for `swarmharness.dev`.

### 11.4 Web Sibling & `swarmharness.dev` Hosting Architecture

To avoid hosting user code or provider credentials on a central cloud server (keeping `swarmharness.dev` free to run and privacy-preserving):
1. **Local Runtime + Loopback Web UI (`swarm web`):** `swarmd` serves a static HTML/TypeScript SPA on `http://127.0.0.1:7420` connected over WebSocket to the exact same Primitive Bus and `run.subscribe` event stream as the Ratatui TUI.
2. **Static `swarmharness.dev` Hub:** Hosted as a zero-backend static site (Cloudflare Pages / GitHub Pages) providing:
   - Cross-platform installers & documentation
   - Public **Research Leaderboard & Trajectory Explorer** (interactive viewer for exported `.swarmrun.json` / `ledger.db` benchmark bundles showing which mechanism sequences and `(model, harness)` pairings excel per task class)
   - Browser Cockpit client capable of connecting to a user's `localhost` `swarmd` (or an authenticated SSH/Tailscale tunnel; remote machines are already supported natively by `hc machine add`!).

---

## 12. Resolution of Project Open Questions & Phased Build Roadmap

### 12.1 Traceability Matrix to `swarm-harness-project.md` Open Questions

| Open Question in `swarm-harness-project.md` | Resolution in `arch_agy` | Key Trade-Off Flagged |
|---|---|---|
| **Runtime ownership (`hc` vs. Swarm Harness)** | *Owner decided:* `swarmd` owns outer loop, planes, state, API, and evaluation; `hc` runs individual PTY sessions via `hc connect`. | Requires maintaining thin `swarm-hc` RPC client alongside `hc` updates (mitigated by `hc schema` OpenRPC stability). |
| **Smallest useful V1 terminal release** | *Owner decided:* Minimal user aim $\rightarrow$ Phase 0 Aim Hardening + Config proposal $\rightarrow$ adaptive run $\rightarrow$ verified result + full run ledger. | Phase 0 adds 10–25s startup latency; bypassed instantly when user supplies explicit config/primitives. |
| **Objective, constraints, budget, stop criteria** | *Owner decided:* Charter Cell proposes via `objective.harden` / `eval.configure` / `budget.set` (HITL or autonomous); user can also specify directly via primitives. | Bad Phase 0 test synthesis can mis-score runs; mitigated by `--approval charter` default in interactive TUI. |
| **Small operator agent role** | *Owner decided:* Pure translator (`NL -> PrimitiveEnvelope`); primitives are the sole input to Execution, Control, and Evaluation planes. | Keeps authority crisp and auditable; complex autonomous supervision lives inside Control Plane policies, not the UI helper. |
| **Authorization & last word** | *Owner decided:* Both swarm and user can initiate changes; `gov.override` (`approve`/`veto`/`lock`) guarantees human supremacy. | Veto windows add slight delay if interactive; defaults to 0s headless and instant toast in TUI. |
| **Communication boundaries & workspace isolation** | *Owner decided:* Runtime enforces all topologies + dynamic transitions via `SWARM_CAPABILITY_TOKEN`, scrubbed `HC_SOCKET`, and Git worktrees + symlink views. | Git worktrees use extra disk for build caches (`target/`/`node_modules`); mitigated via optional shared read-only dependency cache mounts. |
| **Control API primitives, snapshots, reconnect, `/terminate` vs `/spawn`** | Framed JSON-RPC 2.0 + `run.subscribe(after_seq)`. `agent.retire` ends one session; `run.terminate` ends the whole run; `agent.spawn` works identically at Phase 1 and mid-run (`EXPAND`). | UDS + Named Pipe covers all 3 OSes cleanly; WS shares identical JSON payloads for Web. |
| **Individual harness settings, mid-run steering, usage** | Verified 5-harness adapter matrix (`claude`, `codex --no-daemon`, `agy`, `opencode`, `pi`), normalized `AgentPairingSpec`, OSC 7501 turn-gated `<swarm-turn>` sends, native session-log token parsers. | Token/cost parsing depends on harness local transcript formats; normalized behind per-harness parser modules with graceful fallback. |
| **Terminal stack & concurrency across Linux/macOS/Windows** | Single Rust binary (`swarm`) + `ratatui` + `hc`. Easily handles 20+ concurrent agent PTYs on one developer workstation (CPU/RAM bound only by builds/tests inside worktrees, throttled by `max_concurrent_agents` + `eval` worker pool). | Higher initial Rust type-modeling effort vs. Python, paid back immediately in shim speed and cross-OS binary distribution. |
| **Minimum run record & evaluator contract** | `manifest.json` + `events.jsonl` + `repo.bundle` + `ledger.db` + clean-room `EvaluationResult` JSON contract. | `repo.bundle` grows with binary build artifacts if `.gitignore` is missing; `swarmd` enforces max blob size guardrails. |
| **Benchmarks, process diagnostics, replay, RSI lessons** | Computable convergence/stagnation/minority-hypothesis diagnostics; 2-tier replay (scrubber + counterfactual `swarm fork --at-seq`); evidence-gated `rsi_policy_priors` & `swarm bench`. | Prevents RSI hallucination drift by requiring verified `score_delta` provenance for every stored lesson/prior. |
| **License, credentials, web hosting** | **Apache-2.0**; zero-copy login inheritance via `hc`; local-first `swarm web` + static `swarmharness.dev` explorer. | Keeps `swarmharness.dev` 100% free to host with zero server liability or user secret exposure. |

### 12.2 Dependency-Ordered Implementation Roadmap

| Milestone | Deliverable | Key Components Built & Verified |
|---|---|---|
| **M1 — Headless Core Spine & V1 Loop** | `swarm "aim"` runs end-to-end in CLI stream mode, hardens aim, runs multi-phase adaptive swarm across isolated/shared worktrees, verifies via clean-room evaluator, and logs to `events.jsonl` + `ledger.db`. | `swarm-proto` Primitive Registry; `swarm-hc` (`hc connect` + `events.subscribe`); `swarmd` Execution/Control/Evaluation spine; Git worktree + capability shim (`swarm agent` CLI + MCP); 5 harness adapters (`claude`, `codex`, `agy`, `opencode`, `pi`); Phase 0 Charter Planner; deterministic test/benchmark evaluator. |
| **M2 — Multi-Pane Cockpit TUI & Operator Agent** | Full interactive terminal cockpit with human steering, primitive command palette, `hc attach` jump-in, and Small Operator Agent. | `swarm-tui` 5-pane Ratatui interface; `run.subscribe(after_seq)` reconnectable UDS/Named-Pipe stream; Small Operator Agent (`NL -> PrimitiveEnvelope` preview); HITL Charter & veto gates. |
| **M3 — Full 5-Dimension Matrix & Process Diagnostics** | Complete execution of emergent trajectories like the 7-phase Python optimization workflow, sub-swarm decisions, and counterfactual forking. | All 9 topologies + 10 interactions + 12 decision protocols (including child decision swarms); Process Evaluator (convergence, stagnation, minority-hypothesis neglect); `swarm replay` scrubber & `swarm fork --at-seq`. |
| **M4 — RSI Engine & Research Benchmark Suite** | Closed-loop cross-run learning and controlled `(model × harness)` / trajectory experiments. | Post-run Trajectory Distiller; Phase 0 Bayesian/UCB prior & lesson retrieval; `swarm bench` reproducible experiment runner; Cockpit RSI & historical comparison pane; Python/SQL analysis templates. |
| **M5 — Web Sibling & Cross-Platform Release (`swarmharness.dev`)** | Public OSS v0.1 release across Linux, macOS, and Windows plus browser interface. | Loopback/tunneled WebSocket server + HTML/TS Cockpit sibling (`swarm web`); static trace/leaderboard explorer for `swarmharness.dev`; signed CI release binaries (GitHub Releases, Homebrew, Winget, Cargo). |
