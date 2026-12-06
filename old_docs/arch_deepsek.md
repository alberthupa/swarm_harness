# Swarm Harness — Unified Architecture

> Status: proposed architecture, written against the project brief
> [`swarm-harness-project.md`](swarm-harness-project.md), the source notes
> [`init_description.md`](init_description.md) and
> [`notes_on_implementation.md`](notes_on_implementation.md), and the owner's
> answers to the first-release / runtime-ownership questions.
>
> This document turns the sketches into one coherent target architecture. It is
> deliberately implementation-agnostic (no language, framework, or wire format is
> mandated), but it fixes the boundaries, contracts, and data flow that later
> code should follow.

---

## 1. Purpose

The brief already contains the *what* (five swarm dimensions, three planes,
adaptive outer loop, independent evaluation, research-grade run history, RSI).
What was missing is a single *how*: which component owns what, how the pieces
talk to each other, and how the system can grow without becoming tangled.

This document provides:

1. A recommended general architectural pattern.
2. A container / component view with Mermaid diagrams.
3. The control contract (primitives + command bus) that is the spine of the system.
4. The five dimensions as interchangeable plugins.
5. The decoupling rules that let components be split, replaced, or extracted later.
6. A first-release vertical slice mapped onto the architecture.

## 2. Settled decisions (inputs to this design)

These come directly from the owner's answers and are treated as constraints:

- **The runtime lives in the Swarm Harness Core**, which behaves like a small
  local server. `hc` (Herdc core) is only the substrate for individual agents; it
  does not own the outer loop, durable state, control API, or evaluation
  integration.
- **The swarm is spawned from a minimal aim.** The swarm first enriches/hardens
  the aim, proposes a configuration (topology, interaction, decision, evaluation,
  control policy), runs it, reports the outcome, and logs everything.
- **A part of the swarm owns objective/constraint/budget/success-criteria
  handling.** It can propose and harden them. A user can also do this directly
  with primitives, with or without a human in the loop.
- **Primitives are the only input to the execution, control, and evaluation
  planes.** Humans, the operator agent, and the swarm itself all act through the
  same primitive surface.
- **Both the swarm and the user can request/authorize changes**; the user may
  take the last word.
- **The runtime enforces the initial configuration, then the swarm may change it
  through authorized primitives** (including changing its own topology). The
  seven-phase example in the brief must be executable without any consensus.
- **The first interface is a terminal cockpit; the web client comes later.**
  Both must be clients of the same runtime and event stream.
- **Run data is a first-class deliverable** for comparing swarm behavior
  sequences and model/harness pairings, and for recursive self-improvement (RSI).

## 3. Architectural drivers

| Driver | Consequence |
| --- | --- |
| Many harnesses and models | Agent execution must be behind a stable adapter port. |
| Five dimensions that change at runtime | Topology, interaction, decision, evaluation, and control must be plugins selected by configuration and swappable by command. |
| The swarm may reconfigure itself | Every change must travel the same authorized, audited command path as human changes. |
| Independent evaluation | Evaluation is a separate plane behind an evaluator port; it must not depend on producing agents. |
| Replay, comparison, RSI | State must be event-sourced and append-only, with projections. |
| UI must not kill the swarm | Core owns durable state; clients are stateless and reconnect from snapshots + streams. |
| Cross-platform, free, distributable | Prefer a modular monolith with clean seams over early microservices. |
| Research use | Record configuration, triggers, evidence, and outcomes with enough fidelity to interpret differences. |

## 4. Recommended architecture pattern

### 4.1 The pattern stack

No single pattern covers everything, so the recommendation is a small, coherent
stack in which each pattern answers one concern:

| Concern | Pattern | Why |
| --- | --- | --- |
| Overall structure | **Hexagonal architecture (ports & adapters)** | The domain core knows only interfaces. Harnesses (`hc`), evaluators, storage, and UIs are replaceable adapters. This is the main decoupling mechanism. |
| State and history | **Event sourcing + CQRS** | The append-only event log is the source of truth; queries read projections. Gives replay, run history, and RSI for free. |
| Change surface | **Command pattern over a command bus (mediator)** | Every primitive is one command. A single choke point handles validation, authorization, audit, and dispatch. |
| Extensibility | **Strategy + plugin registry** | The five swarm dimensions and the adapters are interchangeable strategies resolved by id. |
| Runtime orchestration | **Supervisor / actor-style agent management** | Each agent session is an independently supervised unit; the outer loop is a scheduler over their events. |
| Packaging | **Modular monolith with service-ready seams** | One core process for the first release, but plane boundaries and ports already match future process splits. |

In one sentence: **a hexagonal, event-sourced core whose only write path is a
command bus, with pluggable swarm strategies and adapters around it.**

### 4.2 Why not microservices first

The first release is a single-user terminal product that must run on Linux,
Windows, and macOS. Splitting into network services now would add operational
cost without research value. Instead:

- the **domain core** is I/O-free and importable;
- **ports** define every external dependency;
- **planes communicate via command bus + events, not direct calls**, so a plane
  can later become a process or service without touching the domain;
- the **API layer** is already socket-shaped, so a local daemon and a remote web
  runtime use the same contract.

This gives the modularity the brief asks for while keeping the first version
shippable.

---

## 5. System context

```mermaid
flowchart LR
  H(["Human operator"])
  OA["Operator agent<br/>translates intent into primitives"]

  subgraph Clients["Clients (stateless)"]
    CLI["CLI / TUI cockpit"]
    WEB["Web client<br/>(future)"]
    BR["Run browser / analysis"]
  end

  subgraph Core["Swarm Harness Core - authoritative runtime / local server"]
    API["Control API + Event Stream<br/>commands - queries - subscriptions"]
    REG["Primitive registry"]
    BUS["Command bus<br/>validate - authorize - audit"]
    OUTER["Outer swarm loop"]
    subgraph Planes["Three planes"]
      EX["Execution plane"]
      CT["Control plane"]
      EV["Evaluation plane"]
    end
    ES[("Event log<br/>append-only")]
    PROJ[("Read projections")]
    RSI["RSI / learning engine"]
  end

  subgraph Infra["Adapters and infrastructure"]
    HC["Herdc adapter (hc)"]
    AGENTS["Agent sessions<br/>Claude Code - Codex - OpenCode - pi - agy"]
    EVAD["Evaluator adapters<br/>tests - benchmarks - LLM judge - human - external data"]
    DB[("Persistence store")]
  end

  H --> CLI
  H --> OA
  CLI --> API
  WEB --> API
  BR --> API
  OA --> API
  API --> REG --> BUS --> OUTER
  OUTER --> EX
  OUTER --> CT
  OUTER --> EV
  EX --> HC --> AGENTS
  EV --> EVAD
  EX --> ES
  CT --> ES
  EV --> ES
  ES --> PROJ --> API
  ES --> DB
  PROJ --> RSI --> REG
```

Reading the diagram:

- Humans and the operator agent never touch the planes directly; they call the
  control API.
- The API resolves a primitive from the registry and hands it to the command bus.
- The outer loop is driven by the control plane and executes through the three
  planes.
- Only adapters know about `hc`, concrete evaluators, or storage.
- The event log feeds projections, which feed both clients and the learning engine.

---

## 6. Two nested loops

The brief's core insight is an *outer* loop around many *inner* agent loops. The
architecture must make that boundary explicit.

```mermaid
flowchart TB
  subgraph Outer["Outer swarm loop - owned by Swarm Harness Core"]
    O1["Observe state + evidence"]
    O2["Control policy chooses action"]
    O3["Emit primitives to command bus"]
    O4["Planes execute / evaluate"]
    O1 --> O2 --> O3 --> O4 --> O1
  end

  subgraph Inner["Inner agent loop - owned by each individual harness"]
    I1["Reason"]
    I2["Use tools / edit files"]
    I3["Update session"]
    I1 --> I2 --> I3 --> I1
  end

  O3 -. "spawn / send / inspect / stop via harness port" .-> Inner
  Inner -. "status / output / usage via harness port" .-> O1
```

Rules implied by this split:

- The core never implements agent reasoning; that stays in the harness.
- The core treats an agent as a supervised resource with a status, a channel, and
  usage.
- The outer loop's only way to influence inner loops is through primitives that
  resolve to harness-port calls (spawn, send, stop) or to protocol/workspace
  changes enforced by the core.

---

## 7. Core runtime decomposition

```mermaid
flowchart TB
  subgraph Interface["Interface layer"]
    CAPI["Command API"]
    QAPI["Query / snapshot API"]
    SAPI["Event subscription API"]
  end

  REG["Primitive registry<br/>single source of truth"]
  AUTH["Authorization + guardrails"]
  BUS["Command bus"]

  subgraph Control["Control plane"]
    OBJ["Objective + constraints"]
    BUD["Budget + resources"]
    LOOP["Outer loop orchestrator"]
    POL["Control policy engine"]
    LIFEC["Lifecycle + termination"]
  end

  subgraph Exec["Execution plane"]
    AGM["Agent manager / supervisor"]
    TOPO["Topology manager"]
    ROUTE["Message router"]
    BB["Blackboard + hypotheses"]
    WS["Workspace manager"]
    IPROT["Interaction runtime"]
  end

  subgraph Eval["Evaluation plane"]
    EVO["Evaluation orchestrator"]
    EREG["Evaluator registry"]
    DIAG["Process diagnostics"]
    EVID["Evidence store"]
  end

  subgraph Cross["Cross-cutting"]
    ES[("Event log")]
    RUNS[("Run store + projections")]
    LEARN["RSI / learning engine"]
    OBS["Metrics + observability"]
  end

  subgraph Ports["Outbound ports"]
    HP["Harness port"]
    EP["Evaluator port"]
    MP["Model port"]
    NP["Escalation port"]
  end

  CAPI --> REG --> BUS --> AUTH
  QAPI --> RUNS
  SAPI --> ES

  AUTH --> LOOP
  AUTH --> AGM
  AUTH --> EVO

  LOOP --> POL
  POL -. "issues primitives" .-> BUS
  LOOP --> BUD
  LOOP --> OBJ
  LIFEC --> NP
  LOOP --> MP

  AGM --> HP
  IPROT --> ROUTE
  ROUTE --> TOPO
  AGM --> ES
  TOPO --> ES
  ROUTE --> ES
  IPROT --> ES
  BB --> ES
  WS --> ES
  OBJ --> ES
  BUD --> ES
  LIFEC --> ES

  EVO --> EREG --> EP
  EVO --> DIAG
  EVO --> EVID
  EVO --> ES
  DIAG --> ES
  EVID --> ES

  ES --> RUNS
  ES --> OBS
  RUNS --> LEARN
  LEARN -. "lessons / proposals" .-> REG
```

### Module responsibilities

| Module | Responsibility | Must not know about |
| --- | --- | --- |
| Interface layer | Authenticate/parse commands, serve snapshots, stream events. | Domain internals or concrete adapters. |
| Primitive registry | Canonical definitions, parameters, target plane, capabilities, event names. | How any primitive is executed. |
| Command bus | Validate, authorize, record, dispatch one command to its handler. | Which adapter implements a port. |
| Control plane | Objective, budget, outer loop, policy selection, lifecycle. | Concrete harnesses or evaluator SDKs. |
| Execution plane | Agents, topology, routing, blackboard, workspaces, interaction runtime. | Storage engine or UI. |
| Evaluation plane | Build requests, run evaluators, aggregate evidence, diagnostics. | Producing agents' internals. |
| Cross-cutting | Event log, projections, metrics, RSI. | Plane business rules. |
| Adapters | Implement ports: `hc`, evaluators, storage, model access, notifications. | Other adapters. |

---

## 8. The control contract: primitives and the command bus

This is the most important invariant in the architecture.

> **Primitives are the only way to change runtime state.** Humans, the operator
> agent, the swarm's own agents, and the control policy all submit the same
> commands through the command bus. The planes never mutate state by side effect;
> they handle commands and emit events.

### 8.1 Why this matters

- **Uniform control.** The human's CLI command, the operator agent's MCP call, a
  swarm agent's request, and the control policy's decision are the same object.
- **Self-reconfiguration.** The swarm can enforce a topology/interaction change on
  itself because it uses the same primitive the user would.
- **Safety.** One place to enforce permissions, budgets, approval gates, and hard
  constraints ("user has the last word").
- **Audit and replay.** Every change is a recorded command plus resulting events,
  which is exactly what run history and RSI need.
- **Decoupling.** New clients and new UIs only need the primitive schema, not
  access to plane internals.

### 8.2 Command path

```mermaid
sequenceDiagram
  participant P as Principal - human / operator / swarm agent / policy
  participant API as Control API
  participant REG as Primitive registry
  participant BUS as Command bus
  participant AUTH as Authorization + guardrails
  participant H as Plane handler
  participant ES as Event log

  P->>API: primitive + arguments
  API->>REG: resolve definition
  REG-->>API: schema, target plane, capabilities
  API->>BUS: submit command
  BUS->>AUTH: validate + authorize + check budget
  AUTH-->>BUS: allow / deny / require approval
  BUS->>H: dispatch
  H->>ES: append event(s)
  ES-->>P: event stream (via subscription)
```

### 8.3 Proposed primitive catalog

| Group | Primitives (proposed) | Target plane |
| --- | --- | --- |
| Objective / planning | `set_objective`, `harden_objective`, `set_constraints`, `set_budget`, `propose_plan`, `apply_plan` | Control |
| Lifecycle | `spawn`, `start_run`, `pause`, `resume`, `cancel_agent`, `expand`, `reduce`, `fork`, `terminate`, `escalate` | Control / Execution |
| Topology | `reconfigure_topology`, `connect`, `disconnect`, `isolate`, `set_workspace_isolation` | Execution |
| Interaction / decision | `switch_interaction`, `switch_decision`, `continue`, `reopen`, `accept` | Execution / Control |
| Evaluation | `evaluate`, `request_review`, `request_diagnostics` | Evaluation |
| Observation (queries) | `status`, `snapshot`, `explain_decision`, `list_runs`, `replay` | Read side |

Notes:

- Some entries are deliberately split: `terminate` ends the whole run, while
  `cancel_agent` removes one participant. The brief flags this ambiguity; the
  architecture resolves it by naming them differently.
- `fork` and `terminate` make nested/swarm-of-swarm workflows expressible without
  special cases.
- The registry, not the docs, is the source of truth. CLI help, TUI command
  palette, MCP tool schemas, and generated documentation all derive from it.

### 8.4 Authorization model

Principals: `human`, `operator-agent`, `swarm-agent`, `control-policy`, `system`.

- Each primitive declares required capabilities and a risk class.
- The runtime holds capability sets per principal and per run.
- Low-risk actions execute automatically when within budget; high-risk actions
  (`terminate`, `escalate`, raising budget, breaking isolation) can require
  approval.
- The human may hold override capability; hard limits (budget ceiling, forbidden
  paths) cannot be overridden by the swarm.
- Every authorized or denied change is recorded as an event, so "the swarm
  decided" and "the user forced" are always distinguishable in the trace.

---

## 9. The five dimensions as pluggable strategies

The five dimensions are not hard-wired behavior; they are **strategies** selected
by a run configuration and replaceable at runtime via `switch_*` / `reconfigure`
primitives.

```mermaid
classDiagram
  class SwarmPlan {
    +RunConfig config
    +Objective objective
    +Budget budget
    +String topologyId
    +String interactionId
    +String decisionId
    +String evaluationId
    +String controlPolicyId
  }

  class TopologyStrategy {
    <<interface>>
    +graph(agents) Graph
    +canRoute(from, to) bool
    +applyChange(change) void
  }

  class InteractionProtocol {
    <<interface>>
    +start(context) void
    +onEvent(context, event) Action
    +isQuiescent(context) bool
  }

  class DecisionProtocol {
    <<interface>>
    +decide(candidates, evidence) Decision
  }

  class EvaluationProtocol {
    <<interface>>
    +buildRequest(candidates, traces) EvalRequest
    +interpret(result) Evidence
  }

  class ControlPolicy {
    <<interface>>
    +next(state, evidence, budget) PrimitiveList
  }

  SwarmPlan --> TopologyStrategy
  SwarmPlan --> InteractionProtocol
  SwarmPlan --> DecisionProtocol
  SwarmPlan --> EvaluationProtocol
  SwarmPlan --> ControlPolicy
```

Design notes:

- **Topology** is reconfigurable infrastructure. Implementations describe the
  communication graph and the core enforces it at the router/workspace level.
- **Interaction** is collective behavior. It may be implemented as core
  orchestration rules or as instructions/messages injected into agents; the
  interface hides which.
- **Decision** is a pluggable capability. It may be deterministic, an agentic
  workflow, or emergent. Because it receives candidates + evidence and returns a
  decision, it can itself spawn a **sub-swarm** (a nested run) to resolve a hard
  choice.
- **Evaluation protocol** is the binding between a run and evaluator adapters; the
  producing agents do not know how evaluation works.
- **Control policy** is the adaptive outer loop. It returns primitives, not direct
  calls, so it is subject to the same authorization and audit as everything else.
  It can be static, rule-based, a supervisor agent, decentralized, or hybrid.

### 9.1 Composition and swapping

- A `SwarmPlan` binds ids to plugin implementations from registries.
- `switch_interaction`, `switch_decision`, and `reconfigure_topology` produce
  events that atomically rebind the active plugin and re-issue any instructions
  needed to bring running agents in line.
- The seven-phase example from the brief is just a sequence of these rebinds
  driven by control-policy decisions. No consensus rule is required.
- Because decision protocols can create nested runs, the same architecture
  supports "a swarm instantiates a swarm to decide".

---

## 10. The three planes in detail

### 10.1 Execution plane

| Component | Responsibilities |
| --- | --- |
| Agent manager / supervisor | Per-agent state machine (created, starting, idle, working, blocked, exited, failed), liveness, capability negotiation, restart policy. |
| Harness port + adapters | `spawn`, `send`, `read`, `status`, `attach`, `stop`; report supported features (messaging, usage, cost, permissions). `hc` is the first adapter. |
| Topology manager | Owns the communication graph; enforces who may talk to whom or post where. |
| Message router | Delivers direct/broadcast/clock messages along allowed edges; drops or rejects disallowed traffic. |
| Blackboard + hypothesis store | Shared findings, drafts, candidates, provenance, revision numbers, approvals, lineage for reopen/fork. |
| Workspace manager | Shared vs isolated working directories; per-candidate branches/worktrees; merge on decision. |
| Interaction runtime | Executes the active interaction protocol (independent, deliberation, review, competition, etc.) and decides when a phase is quiescent. |

Enforcement note: for harnesses the core cannot fully sandbox, the core enforces
topology on the surfaces it controls (message delivery, blackboard ACLs, isolated
worktrees) and records it as best-effort in the run's capability profile.

### 10.2 Control plane

| Component | Responsibilities |
| --- | --- |
| Objective manager | Stores objective, constraints, success criteria; supports hardening by the swarm or the user. |
| Budget manager | Tracks elapsed time, tokens, cost, active agents; enforces hard ceilings; emits warnings. |
| Outer loop orchestrator | Observe → decide → act → evaluate cycle; quiescence detection; scheduling. |
| Control policy engine | Resolves the configured policy plugin; returns next primitives; supports static, rule, supervisor-agent, decentralized, and hybrid modes. |
| Lifecycle + termination | Run phases, accept/terminate, escalation to a human, fork handling. |
| Authorization + guardrails | Capabilities, approval gates, hard limits, user override. |

### 10.3 Evaluation plane

| Component | Responsibilities |
| --- | --- |
| Evaluation orchestrator | Builds requests from candidates, evidence, and traces; selects evaluators; aggregates results. |
| Evaluator registry + adapters | Deterministic checks, tests/benchmarks, LLM judges, independent swarms, humans, external data. |
| Process diagnostics | Premature convergence, groupthink, information loss, excessive communication, stagnation, derived from events/metrics. |
| Evidence store | Structured results: scores, confidence, constraint checks, unresolved issues, minority support, information gaps, recommended action. |

The evaluation contract stays close to the brief:

```json
{
  "scores": {"A": 0.81, "B": 0.92},
  "confidence": 0.85,
  "constraints_satisfied": true,
  "unresolved_issues": [],
  "minority_hypothesis_supported": true,
  "information_gaps": ["Concurrency testing"],
  "recommended_action": "additional_verification"
}
```

Evaluation supplies evidence; the **decision protocol** decides what to do with
it, and the **control policy** decides what happens next. Keeping these separate
is what lets the system adapt instead of merely score.

---

## 11. State, events, replay, and RSI

Event sourcing is the mechanism that makes replay, run comparison, and learning
possible without bolting them on later.

```mermaid
flowchart LR
  P["Primitive<br/>(command)"] --> V["Validate + authorize"]
  V --> H["Plane handler"]
  H --> E[("Append event(s)<br/>append-only log")]
  E --> R1["Projection: run state"]
  E --> R2["Projection: dashboard view"]
  E --> R3["Projection: research dataset"]
  R1 --> Q["Queries / snapshots"]
  R2 --> S["Event stream to clients"]
  R3 --> L["RSI / comparison"]
```

### 11.1 Event log

The append-only log records at minimum:

- run lifecycle and phase transitions;
- principal, primitive, arguments, authorization outcome;
- agent lifecycle and status changes;
- communication and blackboard mutations with provenance;
- topology/interaction/decision changes **and their triggers**;
- evaluation requests, evidence, and decisions;
- budget/resource consumption;
- final outcome and termination reason.

### 11.2 Projections

- **Run state** — authoritative read model for the outer loop and snapshots.
- **Dashboard view** — what a TUI/web client renders; reconnect = snapshot + replay
  of subsequent events.
- **Research dataset** — flat records for comparison: objective/task type,
  harness/model pairings, launch settings, configuration changes, evidence,
  resource use, outcome.

### 11.3 RSI / learning

The learning engine reads the research projections and produces candidate
lessons: which policy sequences worked for which task types, which model/harness
pairings performed best, which diagnostics predicted failure. Lessons surface at
the **planning** step (as proposals or defaults), never as silent mutations. To
keep experiments interpretable, the run record must retain enough configuration
to hold model fixed while varying harness, or vice versa.

### 11.4 Reproducibility

Replay reconstructs the run from events and snapshots. Anything not derivable
from events (external model nondeterminism, live harness state) is marked as
re-execution-required rather than pretended to be deterministic.

---

## 12. Interfaces and clients

```mermaid
flowchart LR
  subgraph Core["Swarm Harness Core"]
    API["Control API<br/>commands"]
    Q["Queries / snapshots"]
    SUB["Event stream"]
  end

  CLI["CLI / TUI cockpit"] --> API
  CLI --> Q
  CLI --> SUB
  MCP["Operator agent<br/>(MCP / local socket)"] --> API
  MCP --> Q
  WEB["Web client (future)"] --> API
  WEB --> Q
  WEB --> SUB
  BR["Run browser / analysis"] --> Q
  BR --> SUB
```

Rules:

- **TUI is a stateless client.** It keeps a local view model, subscribes to typed
  events, and recovers with a snapshot on reconnect. A UI crash never stops a run.
- **One primitive registry feeds every surface**: CLI autocomplete, TUI command
  palette, MCP tool schema, help text, docs.
- **Operator agent** gets a constrained capability set and calls the same
  primitives. It translates intent; it does not bypass the command bus.
- **Web client** is a sibling of the TUI over the same API/stream. No interface
  logic needs rewriting.
- **Run browser** reads projections for filtering, side-by-side comparison,
  replay, and export.

A pragmatic packaging choice: the CLI can auto-start an embedded core as a local
daemon exposing a local socket, then attach to it. This keeps the "core is the
server" model while remaining a single-command experience for the user.

---

## 13. Concurrency and deployment shape

```mermaid
flowchart TB
  subgraph Machine["Developer machine / host"]
    CORE["Swarm Harness Core process<br/>event loop + supervisors"]
    HC["hc / session substrate"]
    A1["claude session"]
    A2["codex session"]
    A3["opencode session"]
    CORE --> HC
    HC --> A1
    HC --> A2
    HC --> A3
  end

  EVAL["Evaluation service<br/>local or remote"]
  CORE --> EVAL
```

- The core runs a supervised async task per agent plus the outer-loop scheduler,
  all emitting events.
- Agent sessions are external processes managed through the harness port; the core
  never blocks on them.
- Evaluation may be in-process or a separate service; the port hides it.
- Splitting evaluation, storage, or a plane into its own process later requires no
  domain change, because those boundaries are already command/event/port based.

---

## 14. Module boundaries and decoupling rules

These rules are the practical definition of "modular and decoupled" for this
project. Treat them as architectural tests in review.

1. **Dependency inversion.** The domain core imports only port interfaces. It
   never imports `hc`, a database driver, an HTTP client, or a UI toolkit.
2. **Adapters depend on the domain, not the reverse.** `harness-hc`,
   `store-sqlite`, `evaluator-tests`, etc. are leaves.
3. **No cross-plane direct calls.** Planes exchange commands (via the bus) and
   events (via the log). Read access goes through query interfaces. This is what
   allows later process splits.
4. **The control policy issues primitives, not calls.** Policy, swarm agents, and
   humans share one authorized path.
5. **The registry is the single source of truth** for primitives and plugin ids.
   No surface hard-codes a command list.
6. **Events are versioned contracts.** Schemas carry a version so old runs stay
   replayable.
7. **Plugin interfaces are small and stable.** A topology plugin should not know
   about evaluation; an evaluator should not know about topology.
8. **The UI is a client.** It has no write path other than the control API and
   no state authority other than its local projection.

Suggested layout (names illustrative, language-independent):

```text
swarm-core/
  domain/        run, agent, topology, primitive, event, decision, evidence
  ports/         harness, evaluator, store, event-bus, model, clock, notify
  app/           outer loop, command handlers, query handlers
  plugins/       topologies/, interactions/, decisions/, evaluations/, policies/
  adapters/      harness-hc/, evaluator-*/, store-*/, api-socket/
  server/        wiring + process entrypoint
clients/
  tui/
  operator-mcp/
  web/           (later)
```

---

## 15. First-release vertical slice

The first release is not a toy: it should exercise the real architecture end to
end, with only a minimal number of implementations.

| Layer | First-release choice |
| --- | --- |
| Core | Single local process; event log + SQLite/file store; local socket API. |
| Harnesses | `hc` adapter with Claude Code, Codex, OpenCode, `agy`, `pi`. |
| Topologies | Isolated, mesh, blackboard (enough for the seven-phase example). |
| Interactions | Independent exploration, deliberation, peer review, competition. |
| Decisions | Defer/none, unanimity, best-of-N, truth-wins, synthesis. |
| Evaluation | Deterministic tests + one LLM judge + human sign-off. |
| Control policy | Static plan plus a rule/hybrid policy that can trigger evaluation and switches. |
| Objective handling | Hardening step (swarm or user) via primitives. |
| Clients | CLI/TUI cockpit; operator agent over MCP/local socket. |
| Record | Full event log, run record, basic run browser/export. |

The end-to-end flow the slice must prove:

```mermaid
flowchart LR
  A["Minimal aim"] --> B["Swarm hardens aim<br/>+ proposes plan"]
  B --> C["User confirms or edits<br/>via primitives"]
  C --> D["Core spawns agents<br/>via hc adapter"]
  D --> E["Outer loop runs<br/>topology + interaction"]
  E --> F["Evaluation returns evidence"]
  F --> G{"Control policy"}
  G -->|adapt| E
  G -->|reconfigure| E
  G -->|terminate| H["Outcome + full log"]
  H --> I["Run store / RSI"]
```

If this slice works, every later capability (web UI, more evaluators, nested
swarms, richer learning) plugs into existing seams rather than changing the core.

---

## 16. Extension recipes

| To add... | Do this |
| --- | --- |
| A new individual harness | Implement the harness port, register capabilities, add config mapping. No domain change. |
| A new evaluator | Implement the evaluator port, register it, reference it from an evaluation protocol. No execution-plane change. |
| A new topology | Implement the topology strategy, register it, reference by id. |
| A new interaction protocol | Implement the interaction interface, register it, reference by id. |
| A new decision protocol | Implement the decision interface; if needed, have it spawn a nested run. |
| A new control policy | Implement the policy interface; return primitives only. |
| A new client (web, mobile) | Consume the control API + event stream; reuse the registry-driven schema. |
| A new storage backend | Implement the store/event-bus port. |
| A new research metric | Add a projection or diagnostic; do not touch the write path. |

---

## 17. Tradeoffs and risks

- **Everything-through-the-bus adds indirection.** Accept it: it buys uniform
  control, audit, and self-reconfiguration. Keep handlers thin.
- **Event sourcing costs schema discipline.** Version events early and keep
  projections rebuildable.
- **Self-modifying swarms are powerful and risky.** Enforce capabilities, budgets,
  and approval gates in one place; record who authorized every change.
- **Harness heterogeneity is real.** Not every harness exposes usage, messaging, or
  blocking states. Capture a per-agent capability profile and degrade explicitly
  rather than assuming uniformity.
- **Workspace isolation is hard.** Prefer per-candidate branches/worktrees; treat
  filesystem-only enforcement as best-effort and record it.
- **Nested swarms can explode cost.** Budget must propagate into child runs and be
  enforced at the command bus.

---

## 18. Summary

- **Pattern:** hexagonal ports-and-adapters core, event-sourced with CQRS, written
  through a command bus, extended by strategy plugins, packaged as a modular
  monolith.
- **Ownership:** Swarm Harness Core owns the outer loop, durable state, control
  API, evaluation integration, and history; `hc` runs individual agents behind an
  adapter.
- **Spine:** primitives are the only write path; humans, operator agent, swarm,
  and control policy all use them.
- **Modularity:** topology, interaction, decision, evaluation, and control policy
  are interchangeable plugins; adapters hide infrastructure; planes communicate by
  command and event only.
- **Learning:** the append-only event log and projections provide replay,
  comparison, and the raw material for RSI.
- **Interfaces:** a terminal cockpit today and a web client tomorrow are equal
  clients of the same runtime.

This gives one coherent vision while keeping every major element replaceable: the
runtime can enforce a configuration, the swarm can then change it on itself, and
the whole sequence remains observable, auditable, and reusable in later runs.
