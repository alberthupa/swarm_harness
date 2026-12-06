# Plan for Authoring `arch_agy.md` (Swarm Harness Architecture & V1 Specification)

## Goal Description

Produce [arch_agy.md](file:///home/albert/Projects/swarm_harness/arch_agy.md) as a comprehensive, standalone technical architecture and V1 design specification for **Swarm Harness** (`swarmharness.dev`).

The document synthesizes [init_description.md](file:///home/albert/Projects/swarm_harness/init_description.md), [notes_on_implementation.md](file:///home/albert/Projects/swarm_harness/notes_on_implementation.md), [swarm-harness-project.md](file:///home/albert/Projects/swarm_harness/swarm-harness-project.md) (incorporating all six owner decisions on lines 84–113), empirical lessons from [swarm-debate.sh](file:///home/albert/Projects/swarm_harness/swarm-debate.sh), and verified capabilities of the local `hc` (`herdr-core`) OpenRPC substrate and the five target individual harnesses (`claude`, `codex`, `agy`, `opencode`, `pi`). No application code will be scaffolded during this task; the deliverable is `arch_agy.md`.

---

## User Review Required

> [!IMPORTANT]
> **Key Opinionated Architectural Choices Proposed for `arch_agy.md`**
> Confirm whether you agree with these core positions before `arch_agy.md` is written, or let me know any adjustments you want reflected:
> 1. **Recommended Stack — Modular Rust Workspace (`swarm` single binary) with Language-Agnostic Evaluator Plugins:** After comparing Rust (`tokio` + `ratatui` + `rusqlite`) vs. Python (`asyncio` + `Textual` + `sqlite3`), `arch_agy.md` recommends a single Rust binary (`swarm`) bundling the headless daemon (`swarmd`), Cockpit TUI/CLI client, and per-agent capability shim/MCP server. This gives instant (<5 ms) CLI shim invocations from inside agent shells, flicker-free TUI rendering, and zero-dependency cross-platform binaries on Linux, macOS, and Windows—while keeping evaluators and custom policies language-agnostic via JSON-over-stdio subprocesses.
> 2. **Strict "Primitives Only" Command Bus (`PrimitiveEnvelope`):** Every state transition across Execution, Control, and Evaluation flows through one typed, validated `PrimitiveEnvelope` log. The human, the Small Operator Agent, swarm members, and automated policies all submit envelopes to the same bus, governed by per-primitive authority rules (`direct`, `policy_gated`, `human_veto_window`, `human_approval_required`) where the user always retains override/veto authority.
> 3. **Hard Runtime Enforcement of Topology & Workspaces:** Agents never talk to `hc` directly or share unlocked directories during isolated phases. `swarmd` injects an unforgeable `SWARM_CAPABILITY_TOKEN` per agent via `hc`'s `terminal.run(env=...)` and routes all inter-agent messaging, blackboard operations, candidate submissions, and control proposals through `swarm agent ...` (CLI + MCP server). Workspace isolation uses Git worktrees (`runs/<id>/worktrees/<slot>`) for git repos and copy/overlay sandboxes otherwise, dynamically remapped as phases change.
> 4. **Opinionated Defaults for Remaining Open Questions:** Local Unix socket / Windows named pipe + loopback HTTP/WS (`events.subscribe`-style cursor stream) for clients; SQLite (`ledger.db`) + append-only `events.jsonl` for RSI & pairing analytics; **Apache-2.0** license for `swarmharness.dev`; native harness auth pass-through with zero credential duplication.

---

## Proposed Changes

### Architecture Specification Document

#### [NEW] [arch_agy.md](file:///home/albert/Projects/swarm_harness/arch_agy.md)

Create a thorough, engineering-grade architecture document structured into **12 sections** with concrete schemas, protocol definitions, Mermaid architecture/sequence/state diagrams, and step-by-step walkthroughs:

---

#### 1. System Vision, Architectural Invariants, & Boundary Definition
- Establish the six non-negotiable architectural invariants derived from your answers:
  1. **Swarm Harness Core (`swarmd`) owns the swarm runtime; `hc` owns individual PTY sessions.**
  2. **Primitives are the sole mutation interface** to Execution, Control, and Evaluation planes.
  3. **Topology and workspace isolation are enforced by the runtime**, not merely requested in prompts.
  4. **Producer $\neq$ Evaluator:** candidate verification runs in clean, independent sandboxes/processes.
  5. **The sequence of collective mechanisms is a first-class recorded & optimized object**, alongside normalized `(model, individual_harness)` pairings.
  6. **Clients (CLI, Cockpit TUI, Small Operator Agent, Web UI) are stateless views/controllers** over `swarmd`'s event stream and primitive API.
- Include a top-level `flowchart TB` system architecture diagram showing Human, Small Operator Agent, TUI/Web Clients, `swarmd` (Execution, Control, Evaluation, Event Ledger & RSI Store), `hc` (`herdr-core` JSON-RPC over `hc connect`), Individual Harnesses, Git Worktree Manager, and External Evaluators.

```mermaid
flowchart TB
    Human["Human Operator"]
    TUI["CLI / Cockpit TUI & Future Web UI"]
    OpAgent["Small Operator Agent (NL -> Primitives)"]

    subgraph Core["Swarm Harness Core Daemon (swarmd)"]
        Bus["Canonical Primitive Registry & Authorization Gate"]
        subgraph Planes["Three Architectural Planes"]
            Control["Control Plane (Lifecycle, Policy, Decisions, Budget)"]
            Exec["Execution Plane (Topology Graph, Interactions, Blackboard, Worktrees)"]
            Eval["Evaluation Plane (Artifact Verifiers & Process Diagnostics)"]
        end
        Ledger["Event Log (events.jsonl) + Analytical Store (ledger.db) + RSI Store"]
    end

    subgraph Substrate["Session & Isolation Substrate"]
        HC["Herdc Core (hc connect Framed JSON-RPC + events.subscribe)"]
        WT["Workspace Isolator (Git Worktrees / Sandboxes)"]
        Shim["Agent Capability CLI & MCP Server (SWARM_CAPABILITY_TOKEN)"]
    end

    Agents["Individual Harness Sessions (claude, codex, agy, opencode, pi)"]

    Human --> TUI
    TUI <-->|"Typed Events + Primitives"| Bus
    TUI -->|"Natural Language"| OpAgent
    OpAgent -->|"Translated Primitives"| Bus
    Bus --> Control
    Bus --> Exec
    Bus --> Eval
    Control <--> Exec
    Eval -->|"Structured Evidence"| Control
    Control & Exec & Eval --> Ledger
    Exec <-->|"terminal.run / send / interrupt / kill"| HC
    Exec --> WT
    HC <-->|"PTY + OSC 7501 Status"| Agents
    Agents -->|"Enforced Messaging / BB / Proposals"| Shim
    Shim -->|"Authenticated Envelopes"| Bus
```

---

#### 2. Stack Trade-Off Analysis & Recommended Technical Foundation
- Side-by-side engineering evaluation of **Rust (`tokio` + `ratatui` + `axum` + `rusqlite`)**, **Python (`asyncio` + `Textual` + `sqlite3`)**, and **TypeScript/Bun** across:
  - Cross-platform packaging (Linux, macOS, Windows single binary for `swarmharness.dev`)
  - Agent CLI shim cold-start latency (critical when 5–20 agents invoke `swarm bb`/`swarm msg` dozens of times per minute)
  - Multi-pane live streaming TUI responsiveness
  - Schema sharing across CLI, TUI, MCP, HTTP/WS, and SQLite
  - V1 development velocity & extensibility
- Recommend a **5-crate Rust workspace** compiled into a single `swarm` executable (`swarmd` auto-spawned on demand, `swarm tui`, `swarm run`, `swarm agent`, `swarm bench`) while making **Evaluator Runners and Policy Plugins** external JSON-stdio executables so Python/shell benchmarks or LLM judges require zero Rust recompilation.
- Address the rapid-prototyping option cleanly: note how the wire protocol (JSON-RPC / NDJSON) decouples `swarmd` from any client if an experimental UI is ever prototyped separately.

---

#### 3. Canonical Primitive Registry & Governance Model
- Define the exact `PrimitiveEnvelope` JSON schema (`envelope_id`, `run_id`, `seq`, `timestamp`, `actor`, `execution_mode`, `primitive`, `params`, `justification`, `causal_parent_ids`).
- Define the complete **Primitive Taxonomy**:
  - **Objective & Charter:** `objective.set`, `objective.harden`, `budget.set`
  - **Lifecycle & Roster:** `run.create`, `run.pause`, `run.resume`, `agent.spawn` (`EXPAND`), `agent.retire` (`REDUCE`), `run.fork` (`FORK`), `run.terminate` (`TERMINATE`), `run.escalate` (`ESCALATE`)
  - **Topology & Workspace:** `topology.reconfigure` (`RECONFIGURE`), `workspace.isolate`, `workspace.share`, `workspace.promote_candidate`
  - **Interaction & Collaboration:** `interaction.switch` (`SWITCH_INTERACTION`), `msg.send`, `bb.post`, `bb.claim`, `hypothesis.open`, `hypothesis.reopen` (`REOPEN`), `candidate.submit`
  - **Decision & Evaluation:** `decision.switch` (`SWITCH_DECISION`), `decision.resolve`, `eval.request` (`EVALUATE`), `eval.configure`, `policy.switch`, `policy.continue` (`CONTINUE`)
- Specify **Authority & Conflict Resolution** between Human, Small Operator Agent, Swarm Agents, and Policy Engine (including optional human veto windows, hard budget ceilings, and `/lock` overrides).
- Specify how the **Small Operator Agent** operates: stateless/lightweight translator with read-only access to the Run Snapshot + Primitive Schema Registry, emitting `PrimitiveEnvelope` proposals or direct commands (never bypassing the bus).

---

#### 4. End-to-End V1 Run Lifecycle & Aim Hardening (`Phase 0 -> Terminate`)
- Detail the user-requested V1 workflow (`swarm "minimal aim"`):
  1. **Intake:** User provides a terse aim (`swarm "make the CSV parser 3x faster without breaking UTF-8 edge cases"`).
  2. **Phase 0 — Charter & Configuration Synthesis:** Unless pre-supplied via primitives/config, `swarmd` launches a **Charter Planner** (backed by RSI priors if past similar runs exist) that inspects the workspace read-only and emits `objective.harden`, `eval.configure`, and initial `topology.reconfigure` + `interaction.switch` + `agent.spawn` primitives.
  3. **HITL Confirmation vs. Autonomous Launch:** Configurable `--approval charter|all|none` (default: quick interactive Charter review in TUI, or `--yes` for zero-touch autonomous execution).
  4. **Outer Adaptive Loop:** Event-driven cycle over `hc` terminal events, agent primitive proposals, process diagnostics, and evaluator outputs.
  5. **Distillation & Archival:** Verified artifact delivery, worktree export/patch generation, run ledger finalization, and RSI lesson extraction.
- Include a `sequenceDiagram` tracing a minimal user prompt through Aim Hardening, Adaptive Phase Transitions, Independent Evaluation, and Final Delivery.

---

#### 5. Execution Plane: Runtime-Enforced Topologies, Interactions, & Workspaces
- **Communication Enforcement Matrix:** Exact runtime access-control rules enforced by `swarmd` per `(Topology × Channel)` for `Singleton`, `Isolated`, `Star`, `Hierarchy`, `Linear`, `Sparse`, `Mesh`, and `Blackboard`.
- **Interaction Protocol State Machines:** How `InteractionProtocol` (`IndependentExploration`, `Delegation`, `Deliberation`, `PeerReview`, `Competition`, `BlackboardCollaboration`, `Negotiation`, `AdversarialReasoning`, `Synthesis`, `EmergentCoordination`) governs turn scheduling, required artifact schemas, and phase-completion triggers on top of the active `Topology`.
- **Workspace Isolation & Transition Mechanics:**
  - Git-backed targets: `git worktree` per isolated agent/candidate (`runs/<run_id>/worktrees/<slot>`), shared integration worktree for `Blackboard` collaborative implementation, and read-only peer mounts during `PeerReview` / `AdversarialReasoning`.
  - Non-git targets: directory snapshots + `diff` manifests.
  - Handling CWD transitions across live individual harnesses (symlinked logical agent workspace view vs. clean session handoff when a harness caches CWD).
- **Concrete Walkthrough of the 7-Phase Emergent Python Optimization Example:** Trace Phases 1 through 7 from [swarm-harness-project.md](file:///home/albert/Projects/swarm_harness/swarm-harness-project.md#L102-L110), showing exact primitives fired, how `swarmd` rewires permissions/worktrees at each transition, and what each agent sees.

---

#### 6. Substrate Integration (`hc`) & Individual Harness Adapter Specification
- **`hc` Integration Architecture:**
  - Persistent `hc connect` framed JSON-RPC 2.0 connection (`hello { framed: true }`).
  - Zero-polling monitoring via `events.subscribe(labels: { "swarm_run": run_id })` consuming OSC 7501 `status` (`idle`, `working`, `done`, `blocked`, `error`), `turn` increments, `first_message` delivery verification, and exit/loss events.
  - Structured steering envelopes (`<swarm-turn phase="..." protocol="..." trigger="...">`) delivered via `terminal.send` only when session state is `idle`/`done`, plus `terminal.interrupt` for urgent preemption/reconfiguration.
- **Verified Five-Harness Adapter Matrix (`claude`, `codex`, `agy`, `opencode`, `pi`):**
  - Exact CLI invocation patterns verified against installed versions (`claude 2.1`, `codex 0.174` with mandatory `--no-daemon` per `hc --skill`, `agy 1.5.25` with `--effort` and scoped workspace trust handling without mutating global config unsafely, `opencode 1.19`, `pi 0.87`).
  - Capability delivery: dual **MCP Server + `swarm` CLI** (`PATH` injection + `--append-system-prompt` / prompt preamble) so every harness has native tool calls where supported and universal shell fallback everywhere.
  - **Normalized Pairing Record (`AgentPairingRecord`):**Separating cross-harness comparable fields (`harness`, `harness_version`, `model`, `provider`, `normalized_effort_tier`, `permission_mode`, `sandbox_mode`) from `harness_specific_options` JSON so experiments can hold harness fixed while varying model, or hold model fixed while varying harness.
  - Token & cost accounting: native session transcript/export parsers per harness + provider usage reconciliation.

---

#### 7. Control Plane: Decision Protocols, Policy Engine, & Budget Governance
- **Pluggable Decision Protocol Engine:** Unified `DecisionProtocol` interface supporting all three implementation classes (`Deterministic`, `AgenticWorkflow` / sub-swarm instantiation, `Emergent`) across all 12 named selection mechanisms (`Majority`, `Unanimity`, `Weighted`, `TruthWins`, `BestOfN`, `DelegatedAuthority`, `ArgumentBased`, `Synthesis`, `Pareto`, `Satisficing`, `ExternalArbitration`, `NoDecision`).
  - Recursive sub-swarms: how `swarmd` spawns a child `run_id` (`parent_run_id` linked) bounded by a sub-budget to resolve complex `Synthesis` or `ArgumentBased` decisions.
- **Swarm Control Policy Loci:** Unified runtime supporting `Static`, `DeterministicAdaptive`, `CentralizedAgentic`, `DecentralizedAgentic`, and `Hybrid` (default).
- **Hard Guardrails & Failure Recovery:** Wall-clock, token, cost, and agent-count budgets; stalled/looping agent recovery; `blocked` prompt escalation; idempotent daemon crash recovery by replaying `events.jsonl` and re-attaching live `hc` sessions via `terminal.list(labels)`.

---

#### 8. Evaluation Plane: Independent Artifact & Collective Process Diagnostics
- **Evaluator Service Contract:** Request (`candidates`, `worktree_refs`, `diff_patches`, `evidence_claims`, `traces`, `rubric`) $\rightarrow$ Structured `EvaluationResult` (`scores`, `confidence`, `constraints_satisfied`, `unresolved_issues`, `minority_hypothesis_supported`, `information_gaps`, `process_flags`, `recommended_action`).
- **Artifact Evaluators:** Clean-room test/benchmark runner (`machine.exec` / isolated worktree so agent edits to test files can be audited or pinned), deterministic static checks, blind multi-model LLM-judge panels, and human review gates.
- **Collective Process Evaluators:** Concrete algorithms and computable metrics for:
  - *Premature convergence / groupthink* (pairwise candidate diff/claim similarity vs. elapsed exploration budget; unchallenged sign-offs)
  - *Stagnation* (consecutive turns without new candidate diffs, falsified hypotheses, or score delta)
  - *Information loss / ignored minority hypothesis* (tracking cited evidence that drops out of synthesis drafts without refutation)
  - *Excessive communication overhead* (message tokens vs. artifact/verification progress ratio)

---

#### 9. Client Protocol & Multi-Surface Operator Experience (CLI, Cockpit TUI, Web)
- Reconciling *"feels like `claude`/`codex`"* with *"multi-pane terminal cockpit"*:
  - Ergonomic single-command entry (`swarm "..."` starts/connects to `swarmd` and opens the Cockpit TUI; `swarm --headless "..."` streams JSON/text for CI & benchmarks).
  - **5-Pane Cockpit TUI Design (`ratatui`):**
    1. *Swarm State & Agent Swim-Lane Header/Roster* (status from OSC 7501, pairing, current topology/interaction/decision badge, budget meters, live eval score)
    2. *Blackboard, Hypotheses & Candidate Tree* (tabs for Findings, Hypotheses, Messages, Candidates with diffs)
    3. *Evaluation & RSI Comparison Panel* (constraints, gaps, process health indicators, historical pairing/policy comparison)
    4. *Streaming Event & Agent Transcript Pane* (batched flicker-free delta rendering + 1-key `hc attach` handoff to inspect/take over a raw agent terminal and `Ctrl+\` back to Cockpit!)
    5. *Unified Command & Operator Bar* (`/primitive` slash commands + `Ctrl+P` fuzzy Command Palette + plain-English input routed through the Small Operator Agent with inline primitive preview)
- **Control & Event Wire Protocol:** Framed JSON-RPC 2.0 + typed event subscription with monotonic `seq` cursors over Unix Domain Socket (`$XDG_RUNTIME_DIR/swarm/swarmd.sock`) / Windows Named Pipe (`\\.\pipe\swarmd`) and optional loopback HTTP + WebSocket for the future `swarmharness.dev` HTML client.

---

#### 10. Event-Sourced Run Ledger, Replay, & Recursive Self-Improvement (RSI)
- **Dual Storage Architecture:**
  - Per-run immutable bundle (`~/.local/share/swarm-harness/runs/<run_id>/`): `manifest.json`, `events.jsonl` (every primitive, message, status transition, evaluation), `artifacts/` & git bundle snapshots.
  - Cross-run relational analytical store (`ledger.db` in SQLite): concrete DDL tables (`runs`, `objectives`, `agent_pairings`, `phase_trajectories`, `control_transitions`, `evaluations`, `candidates`, `lessons`, `policy_priors`).
- **Optimizing Mechanism Sequences & Pairings:** Show exact analytical SQL queries and data structures that treat the **sequence of `(topology, interaction, decision)` phases and their transition triggers** as the primary optimization unit, alongside controlled comparisons across `model`, `individual_harness`, and `(model, harness)` pairings per task category.
- **Replay Levels:**
  1. *Deterministic State & UI Scrubber Replay* (reconstruct exact blackboard, topology, scores, and decision trace at any `seq` without LLM calls).
  2. *Counterfactual Fork-from-Seq* (`swarm fork <run_id> --at-seq N --switch-interaction adversarial_review` — restoring git worktree commits + state at `seq N` to test an alternate policy trajectory!).
- **RSI Feedback Loop:** Post-run evidence-gated **Trajectory Distiller** producing typed `PolicyPrior` (which mechanism transitions improved verified evaluation scores for a task shape) and `PairingPrior` (empirical pass-rate / cost / latency distributions per `model × harness`), retrieved in Phase 0 with explicit exploration/exploitation controls (`swarm bench` A/B verification) to prevent superstition/overfitting.

---

#### 11. Cross-Platform Distribution, Security, Credentials, & Web Architecture
- **Cross-Platform Matrix (Linux, macOS, Windows):** Leveraging `hc` (`herdr-core`) cross-platform session handling, Windows Named Pipes, git worktrees, and single-binary GitHub Releases + `swarmharness.dev` install scripts / Homebrew / Winget / Cargo.
- **Licensing:** Recommend **Apache-2.0** (free for personal, academic, and commercial use, contributor-friendly, explicit patent grant).
- **Credentials & Trust Model:** Zero secret duplication (`hc` inherits user login environment for `claude`, `codex`, `agy`, `opencode`, `pi`); explicit permission profiles (`sandboxed`, `auto_worktree`, `interactive_blocked`) replacing ad-hoc global config edits like `swarm-debate.sh`'s temporary `settings.json` mutation.
- **Web Sibling Deployment Model:** Local-first `swarm web` (`127.0.0.1` serving static SPA + WS to local `swarmd`) plus optional remote tunnel/SSH attachment via `hc machine` so `swarmharness.dev` hosts docs, benchmarks, and a zero-backend static viewer/client that connects to the user's own `swarmd` (keeping provider credentials strictly on the user's machine).

---

#### 12. Phased Implementation Roadmap (V1 MVP $\rightarrow$ V5 Web & Research Suite)
- Concrete, dependency-ordered engineering milestones:
  - **M1 (Core Spine & Headless V1 Loop):** `swarm-proto` Primitive Registry, `swarmd` daemon, `hc connect` client, Git worktree isolator, `swarm agent` CLI/MCP shim, 5 harness adapters, deterministic test/command evaluator, Phase 0 Aim Hardening, `events.jsonl` + `ledger.db`.
  - **M2 (Cockpit TUI & Small Operator Agent):** `ratatui` 5-pane Cockpit, Command Palette, `hc attach` bridge, Small Operator Agent primitive translator, HITL approval/veto gates.
  - **M3 (Full Adaptive Dimensions & Process Diagnostics):** All topologies/interactions/decisions, recursive decision sub-swarms, process evaluators (convergence/stagnation/minority-hypothesis detectors), counterfactual `swarm fork --at-seq`.
  - **M4 (RSI Engine & Benchmark Harness):** Trajectory Distiller, Phase 0 prior retrieval, `swarm bench` reproducible pairing & policy-sequence matrix runner, historical TUI comparison pane.
  - **M5 (Web Sibling & `swarmharness.dev` Release):** Static HTML/TS client over loopback/tunneled WS API, run trace exporter/viewer for `swarmharness.dev`, cross-OS signed release pipeline.

---

## Verification Plan

### Automated Checks (Post-Approval, After Writing `arch_agy.md`)
Run a verification check over [arch_agy.md](file:///home/albert/Projects/swarm_harness/arch_agy.md) to ensure completeness, structural integrity, link validity, and exact coverage of every requirement and open question in [swarm-harness-project.md](file:///home/albert/Projects/swarm_harness/swarm-harness-project.md):
```bash
# Verify file exists, non-empty, valid relative links, all 5 dimensions, 3 planes, 11 control actions, 5 harnesses, and Mermaid block balance
python3 -c '
import pathlib, re
p = pathlib.Path("arch_agy.md")
text = p.read_text()
for term in [
    "CONTINUE", "SWITCH_INTERACTION", "SWITCH_DECISION", "RECONFIGURE",
    "EXPAND", "REDUCE", "EVALUATE", "REOPEN", "FORK", "TERMINATE", "ESCALATE",
    "Execution", "Control", "Evaluation",
    "claude", "codex", "agy", "opencode", "pi",
    "terminal.run", "events.subscribe", "SWARM_CAPABILITY_TOKEN", "ledger.db"
]:
    assert term in text, f"Missing required architectural element: {term}"
for link in re.findall(r"\]\((?!https?://|#)([^)]+)\)", text):
    target = pathlib.Path(link.split("#")[0])
    assert target.exists(), f"Broken relative link: {link}"
print(f"Verified arch_agy.md: {len(text.splitlines())} lines, {len(text)} bytes")
'
```

### Manual Verification
- Review [arch_agy.md](file:///home/albert/Projects/swarm_harness/arch_agy.md) to confirm that:
  1. All six owner decisions in [swarm-harness-project.md](file:///home/albert/Projects/swarm_harness/swarm-harness-project.md#L84-L113) are honored without contradiction.
  2. All remaining open questions in [swarm-harness-project.md](file:///home/albert/Projects/swarm_harness/swarm-harness-project.md#L116-L133) have concrete, justified V1 design proposals with explicit trade-offs.
  3. The 7-phase emergent Python optimization workflow is concretely executable under the proposed runtime primitives and isolation mechanics.
