# Swarm Harness: final architecture

Status: recommended target architecture (2026-12-06). Standalone; supersedes the
four proposal documents for decision purposes while preserving their best parts.

Sources synthesized:
[swarm-harness-project.md](swarm-harness-project.md) ·
[init_description.md](init_description.md) ·
[notes_on_implementation.md](notes_on_implementation.md) ·
[swarm-debate.sh](swarm-debate.sh) ·
[arch_claude.md](arch_claude.md) ·
[arch_codex.md](arch_codex.md) ·
[arch_deepsek.md](arch_deepsek.md) ·
[arch_agy.md](arch_agy.md) ·
[arch_agy_plan.md](arch_agy_plan.md)

How this document was produced: the four proposals converge on one core pattern
(local daemon, primitives-only command bus, hexagonal ports and adapters,
event-sourced log, pluggable swarm dimensions, `hc` behind an adapter, stateless
clients, independent evaluation, run history). This file adopts that shared
backbone, keeps the concreteness of `arch_claude`/`arch_deepsek`, borrows the
durability rules from `arch_codex`, and lifts the concrete adapter, storage and
roadmap detail from `arch_agy` — without committing the project to a single core
language.

---

## 1. What Swarm Harness is

Swarm Harness gives a group of heterogeneous coding agents an objective, lets a
human observe and steer the work, and carries lessons from one run to the next.
Individual harnesses (`claude`, `codex`, `agy`, `opencode`, `pi`) already run the
*inner* loop for one agent. Swarm Harness owns the *outer* loop for the whole
swarm: who may talk to whom, how they collaborate, how competing proposals become
decisions, how progress is independently verified, and when the swarm adapts or
stops.

It serves two coupled goals:

1. **A standalone terminal product** — CLI and multi-pane cockpit first, web
   client later — as immediate to launch as `claude` or `codex`.
2. **A research instrument** whose primary object of optimization is the
   *sequence of collective-intelligence mechanisms* applied to a task, alongside
   controlled comparison of `(model × individual harness)` pairings.

Distribution is open source through GitHub and `swarmharness.dev`, on Linux,
macOS and Windows, free to use without monetization.

### 1.1 The five swarm dimensions

| Dimension | Responsibility | Examples |
| --- | --- | --- |
| **Topology** | Which communication paths exist. | singleton, isolated, star, hierarchy, mesh, sparse, linear, blackboard, hybrid |
| **Interaction protocol** | How agents use those paths. | independent exploration, delegation, deliberation, peer review, competition, blackboard collaboration, negotiation, adversarial reasoning, synthesis, emergent coordination |
| **Decision protocol** | How candidates are selected, combined, or preserved. | none, majority, weighted, unanimity, truth-wins, best-of-N, delegated, argument-based, synthesis, Pareto, satisficing, external arbitration |
| **Evaluation protocol** | Independent evidence about artifact or process. | tests, benchmarks, deterministic checks, LLM judges, independent swarms, humans, external data |
| **Swarm control policy** | What happens next given state and evidence. | CONTINUE, SWITCH_INTERACTION, SWITCH_DECISION, RECONFIGURE, EXPAND/REDUCE, EVALUATE, REOPEN, FORK, TERMINATE, ESCALATE |

### 1.2 Architectural invariants

These are non-negotiable and drive every later section.

1. **The core owns the swarm runtime; `hc` owns individual PTYs.** The outer
   loop, durable state, control API, event stream, topology enforcement and
   evaluation orchestration live in the Swarm Harness core daemon (`swarmd`).
   `hc` (Herdc core) is the session substrate used only to spawn, monitor,
   steer, attach to and clean up individual agent terminals.
2. **Primitives are the only input to the three planes.** No human, operator
   agent, swarm peer or policy mutates execution, control or evaluation state
   except through one typed, validated, authorized, audited command bus.
3. **Boundaries are runtime-enforced, not prompt-requested.** Topologies and
   workspace isolation are enforced at the router, capability-token and
   filesystem/git-worktree layer. Prompt instructions are never the enforcement.
4. **Producer ≠ evaluator.** A candidate's author is never the sole authority
   verifying it. Artifact evaluation runs in a clean, independent sandbox against
   pinned criteria; process diagnostics run out-of-band on traces.
5. **Clients are stateless over an authoritative stream.** CLI, cockpit TUI,
   operator agent and future web UI are equal clients of `swarmd`. Detaching or
   crashing a UI never interrupts a run.
6. **Mechanism trajectories and pairings are first-class data.** Every run
   records resolved `(model, harness, options)` pairings, protocol transitions,
   triggers, evaluation vectors and resource use, so later swarms and researchers
   can compare and reproduce.

---

## 2. Decisions this architecture rests on

These come from the owner's answers in the project brief and are treated as
constraints.

| # | Decision | Architectural consequence |
| --- | --- | --- |
| D1 | The outer loop and runtime live in the Swarm Harness core daemon (`swarmd`); `hc` only runs individual agent sessions. | `swarmd` owns run state, the control API, event log and evaluation integration. `hc` sits behind a session port and can be swapped. |
| D2 | Primitives are the only input to the execution, control and evaluation planes. | Every client and every swarm agent sends primitives through one command bus. No component mutates state otherwise. |
| D3 | The operator agent translates user intent into primitives; it does not supervise. | The operator agent is a client like the others, with no privileged backdoor. |
| D4 | Both the swarm and the user can request changes; the user may have the last word. | One authority guard checks every primitive against actor rights, approval mode, user locks and budget. |
| D5 | The runtime enforces every communication boundary, and the swarm can change it later through primitives. | Agents never talk to each other directly; all messages and shared-state access pass through a topology-checking router. Workspaces are isolated or shared per configuration. |
| D6 | v1 flow: the user gives a short aim; the swarm hardens it, proposes a configuration, runs it, reports back and logs everything. | Objective intake and configuration proposal are part of the run, done by agents through the same primitives, with optional human sign-off. |

---

## 3. Recommended architectural pattern

**An event-sourced microkernel with ports and adapters (hexagonal), driven by a
command bus.**

No single pattern covers every concern, so the recommendation is a small,
coherent stack:

| Concern | Pattern | What it gives Swarm Harness |
| --- | --- | --- |
| Overall structure | **Hexagonal (ports and adapters)** | The domain core depends only on interfaces. `hc`, harnesses, storage, evaluators and UIs are replaceable adapters. |
| State and history | **Event sourcing + CQRS-lite** | The append-only event log is the source of truth; queries read projections. Replay, comparison and RSI fall out for free. |
| Change surface | **Command bus (mediator) + command pattern** | Every primitive is one command. A single choke point validates, authorizes, audits and dispatches. |
| Extensibility | **Microkernel + strategy/plugin registry** | The five dimensions and adapters are interchangeable strategies resolved by id. New protocols ship without touching the kernel. |
| Runtime orchestration | **Supervisor / actor-style agent management** | Each agent session is an independently supervised unit; the outer loop is a scheduler over their events. |
| Packaging | **Modular monolith with service-ready seams** | One local process for v1; plane boundaries and ports already match future process splits. |

In one sentence: **a hexagonal, event-sourced core whose only write path is a
command bus, surrounded by pluggable swarm strategies and adapters.**

### 3.1 Why not the alternatives

- **Plain layered or monolithic MVC**: swarm protocols would entangle with the
  loop, so swapping topology or decision logic would mean editing the core.
- **Microservices from day one**: too much operational weight for a local CLI
  product on three operating systems. Ports keep the option to split the
  evaluation plane or the store later.
- **Actor framework as the main pattern**: useful *inside* the execution plane,
  but it does not by itself give audit, replay or authority.

### 3.2 Design rules (enforced by structure, not convention)

1. **Only the command bus mutates state.** It appends events; projections update
   from events.
2. **Plugins are reactive and side-effect-free toward the kernel.** A plugin
   receives events plus a read-only state view and returns *effects*: agent
   directives, or *proposed primitives*. It never changes topology, agents or
   budget directly.
3. **Planes talk through the bus and events, never by calling each other's
   internals.**
4. **Agents are clients too.** A swarm agent changes the swarm only by calling
   the agent-side tool (`swarm agent ...` CLI or MCP), which sends primitives
   tagged with that agent's authenticated identity.
5. **Everything has provenance.** Every event records `actor`, `cause`
   (triggering event id) and `run_id`/`phase_id`.
6. **Every accepted change commits atomically with its events and pending
   effects.** External work is dispatched only after commit.

---

## 4. System context

```mermaid
flowchart LR
    user([Human operator])
    opr([Operator agent])
    res([Researcher])

    subgraph SH["Swarm Harness"]
        core[["swarmd<br/>runtime + outer loop"]]
    end

    hc[["hc / Herdc core<br/>terminal sessions"]]
    harn["Individual harnesses<br/>claude · codex · agy · opencode · pi"]
    llm[("LLM providers")]
    evx["External evaluators<br/>tests · benchmarks · data · humans"]
    fs[("Project repo /<br/>worktrees / sandboxes")]

    user -- "CLI / TUI (later web)" --> core
    opr -- "primitives" --> core
    res -- "run browser, exports" --> core
    core -- "spawn · send · status · kill" --> hc
    hc --> harn
    harn --> llm
    harn -- "swarm agent tool:<br/>primitives, messages, blackboard" --> core
    harn <--> fs
    core -- "evaluation requests" --> evx
    core <--> fs
```

Note the return path: harnesses are started *by* `swarmd` through `hc`, and the
agents inside them talk *back* to `swarmd` through the agent-side `swarm` tool.
That loop is how the runtime enforces topology (D5) and how the swarm controls
itself (D4).

---

## 5. Container and component view

```mermaid
flowchart TB
    subgraph CLIENTS["Clients (all equal, none privileged)"]
        cli["CLI<br/>swarm run / status / ..."]
        tui["Cockpit TUI<br/>panes + command palette"]
        web["Web client (later)"]
        op["Operator agent<br/>NL to primitives"]
        atool["Agent-side tool<br/>swarm agent CLI / MCP"]
    end

    subgraph GW["Control API gateway"]
        api["Transport adapters<br/>local socket JSON-RPC · MCP · WS/SSE"]
        reg["Primitive registry<br/>schemas · docs · permissions"]
        sub["Subscriptions<br/>snapshot + event offset"]
    end

    subgraph KERNEL["Run kernel (microkernel)"]
        bus{{"Command bus<br/>validate · authorize · apply"}}
        auth["Authority guard<br/>actor rights · approval mode ·<br/>locks · budget"]
        log[("Run event log<br/>append-only, source of truth")]
        proj["Projections<br/>run state · roster · topology ·<br/>budget · candidates"]
        sched["Scheduler / outer loop<br/>event dispatch · timers · ticks"]
        plug["Plugin registry<br/>topologies · interactions ·<br/>decisions · evaluators ·<br/>diagnostics · health · policies"]
    end

    subgraph EXEC["Execution plane"]
        agm["Agent manager<br/>lifecycle · idle/blocked"]
        health["Health monitor<br/>preflight probe · staleness"]
        topo["Topology service<br/>communication graph"]
        router["Message router<br/>enforces topology"]
        ip["Interaction protocol engine"]
        bb["Shared state<br/>blackboard · hypotheses · candidates"]
        ws["Workspace manager<br/>worktrees · dirs · sandboxes"]
    end

    subgraph CTRL["Control plane"]
        obj["Objective manager<br/>aim · constraints · criteria · budget"]
        cp["Control policy engine<br/>rules + agentic proposals"]
        dp["Decision protocol engine"]
        gov["Resource governor<br/>tokens · cost · time · agents"]
        term["Lifecycle / termination"]
    end

    subgraph EVAL["Evaluation plane"]
        egw["Evaluation gateway<br/>request to structured result"]
        art["Artifact evaluators<br/>tests · benchmarks · checks · judge"]
        proc["Process diagnostics<br/>convergence · groupthink ·<br/>stagnation · chatter"]
        hum["Human / independent-swarm<br/>evaluators"]
    end

    subgraph LEARN["Learning and history"]
        runs[("Run registry<br/>configs · pairings · outcomes")]
        arts[("Artifact store<br/>drafts · patches · traces")]
        ana["Analytics<br/>compare runs · model x harness"]
        lex["Lesson extractor"]
        kb[("Lesson / prior store")]
    end

    subgraph ADP["Driven adapters (ports to tech)"]
        sess["Session port<br/>hc adapter"]
        hdrv["Harness drivers<br/>claude · codex · agy · opencode · pi"]
        store["Storage port<br/>SQLite + files"]
        vcs["Workspace port<br/>git worktree / dirs / sandbox"]
        evad["Evaluator port<br/>shell · HTTP · LLM API"]
    end

    cli & tui & web & op & atool --> api
    api --> reg
    api --> bus
    api --> sub
    sub --> proj

    bus --> auth
    bus --> log
    log --> proj
    log --> sched
    sched --> EXEC & CTRL & EVAL
    plug -.provides.-> ip & dp & cp & art & topo

    EXEC -- "proposed primitives / effects" --> bus
    CTRL -- "proposed primitives" --> bus
    EVAL -- "results as events" --> bus

    agm --> sess --> hdrv
    router --> sess
    ws --> vcs
    egw --> evad
    log --> store
    runs & arts & kb --> store
    log --> runs
    runs --> ana --> lex --> kb
    kb -. "priors for config proposals" .-> obj
    kb -. "priors" .-> cp
```

### 5.1 What each block owns

**Clients** — all equal; none has a backdoor.
- **CLI**: one-shot commands (`swarm run "aim"`, `swarm status`, `swarm send ...`),
  scriptable.
- **Cockpit TUI**: panes for objective, roster, topology/phase, evaluation,
  budget, blackboard, event feed, plus a palette generated from the primitive
  registry. Stateless; rebuilds its view from a snapshot plus events after a
  reconnect.
- **Operator agent**: a small LLM given the primitive registry as its tool
  schema. It translates intent ("make them argue harder about caching") into
  primitives. Per D3 it can do nothing a user could not.
- **Agent-side tool**: `swarm agent ...` CLI or MCP server inside every agent
  session. It replaces the prototype's `bb` script. Each call carries an
  authenticated agent identity, so the authority guard and the topology router
  know who is speaking.

**Control API gateway**
- Transport adapters: a local socket with JSON-RPC 2.0 as the core transport.
  MCP is a thin mapping over the registry; WS/SSE serves the web later.
- **Primitive registry**: one definition per primitive (name, params schema,
  description, category, default permission per actor class). The CLI parser,
  TUI palette, MCP tool list, help text and agent-side tool are *generated* from
  it.
- Subscriptions: `subscribe(run_id, from_offset)` returns a snapshot plus a live
  event stream.

**Run kernel**
- **Command bus**: the single entry point. Pipeline: parse → validate against
  the registry → authorize → apply (emit events) → reply.
- **Authority guard**: implements D4 (see §8.4).
- **Event log**: append-only, per run, ordered. Runs can nest (sub-run for a
  decision, fork); children link to their parent.
- **Projections**: materialized views for fast queries and for plugins'
  read-only state.
- **Scheduler**: dispatches events to subscribed plane components and plugins,
  owns timers (the prototype's periodic CLOCK reminders become scheduler ticks),
  and runs the outer loop.
- **Plugin registry**: discovers and versions dimension plugins. Each run records
  exact plugin versions for reproducibility.

**Execution plane**
- **Agent manager**: spawns and kills agents through the session port, tracks
  `starting / working / idle / blocked / exited / failed`, detects stalls and
  reports usage where the harness exposes it.
- **Health monitor**: runs preflight checks before a spawn (pairing, model,
  working directory, credentials, response probe) and watches live sessions for
  staleness, unresponsiveness and progress loss, emitting `agent.health.*` events
  for the control policy to act on (§10.2).
- **Topology service**: holds the current communication graph (nodes = agents
  and shared resources; edges = allowed channels).
- **Message router**: every agent-to-agent or agent-to-shared-state message is
  checked against the graph. Allowed messages are delivered into the target
  session; denied messages are rejected with a reason and logged.
- **Interaction protocol engine**: runs the active interaction plugin, which
  turns events into directives and declares when a phase's exit condition is met.
- **Shared state**: blackboard posts, hypotheses (open / dismissed / reopened),
  candidates (with revisions and approvals), all with provenance.
- **Workspace manager**: owns the run's forest of git trees — run root, per-agent,
  per-candidate, integration and sub-run trees branched from a recorded base
  commit — plus shared directories, worktrees, or copy-on-write sandboxes;
  changeable through `workspace.*` / `tree.*` primitives (§10.5.1).

**Control plane**
- **Objective manager**: the objective record (aim → hardened objective,
  constraints, success criteria, budget, termination conditions), versioned and
  approvable.
- **Control policy engine**: listens to events, evaluation results and
  diagnostics and emits *proposed* control primitives. Combines deterministic
  rules with agent proposals (the hybrid model).
- **Decision protocol engine**: runs the active decision plugin; deterministic,
  agentic, or recursive (spawns a sub-run with its own config and budget slice).
- **Resource governor**: budget accounting and hard limits; can veto or
  downgrade primitives and raise warnings. It also classifies and reacts to
  provider/harness limits (rate, quota, context window) with graceful fallback
  (§11.1.1).
- **Lifecycle / termination**: run state machine (§7), clean shutdown, final
  report.

**Evaluation plane**
- **Evaluation gateway**: takes an `EvaluationRequest` and returns an
  `EvaluationResult` (§11.2). The swarm never needs to know which evaluator ran.
- **Artifact evaluators**: shell commands (tests, benchmarks, linters), LLM
  judges (an *independent* model/harness by default), external data.
- **Process diagnostics**: metrics over the event log — candidate diversity,
  agreement velocity, message volume, revision churn, time since progress — that
  emit `diagnostic.*` events.
- **Human / independent-swarm evaluators**: a human review request goes to the
  user's clients; an independent swarm is a sub-run.

**Learning and history**
- **Run registry**: one row per run with objective, task type, agents
  (harness/model/resolved settings), plugin versions, phase sequence, outcome and
  usage.
- **Artifact store**: drafts, patches, outputs and transcripts referenced by
  events; blobs stay outside the log.
- **Analytics**: comparisons grouped by task type × policy sequence × model ×
  harness; exports to Parquet/CSV.
- **Lesson extractor and prior store**: offline or post-run jobs that turn traces
  into reusable lessons. Objective intake and the control policy read them as
  priors.

**Driven adapters**
- **Session port → `hc` adapter**: maps to `hc` `terminal.run`, `terminal.send`,
  `terminal.interrupt`, `terminal.kill`, `terminal.rm`, `terminal.read`,
  `terminal.list` and `events.subscribe`. Another backend (tmux, direct PTY,
  harness SDKs, containers) is another adapter.
- **Harness drivers**: per harness, build the launch command (model, effort,
  permission flags, trust setup), install the agent-side tool, and publish a
  **capability descriptor** (§10.7).
- **Storage port**: SQLite (event log, projections, registry) plus a file tree
  for blobs.
- **Workspace port**: plain directories, git worktrees, or sandbox backends.
- **Evaluator port**: shell, HTTP, LLM API.

---

## 6. The two loops

The brief's core insight is an *outer* loop around many *inner* agent loops. The
architecture must make that boundary explicit.

```mermaid
flowchart TB
    subgraph Outer["Outer swarm loop - owned by swarmd"]
        O1["Observe state + evidence"]
        O2["Control policy chooses action"]
        O3["Emit primitives to command bus"]
        O4["Planes execute / evaluate"]
        O1 --> O2 --> O3 --> O4 --> O1
    end

    subgraph Inner["Inner agent loop - owned by each harness"]
        I1["Reason"]
        I2["Use tools / edit files"]
        I3["Update session"]
        I1 --> I2 --> I3 --> I1
    end

    O3 -. "spawn / send / inspect / stop via session port" .-> Inner
    Inner -. "status / output / usage via session port" .-> O1
```

Rules implied by this split:
- The core never implements agent reasoning; that stays in the harness.
- The core treats an agent as a supervised resource with a status, a channel and
  usage.
- The outer loop influences inner loops only through primitives that resolve to
  session-port calls (spawn, send, interrupt, stop) or to protocol/workspace
  changes enforced by the core.

---

## 7. Run lifecycle

```mermaid
stateDiagram-v2
    [*] --> Draft: run.create(aim)
    Draft --> Intake: intake swarm spawned
    Intake --> AwaitingApproval: objective.propose + config.propose
    AwaitingApproval --> Intake: user edits / rejects
    AwaitingApproval --> Running: objective.approve + config.approve<br/>or autonomous mode
    Intake --> Running: autonomous mode
    state Running {
        [*] --> Phase
        Phase --> Phase: interaction.switch / topology.reconfigure /<br/>decision.switch (new phase)
        Phase --> Evaluating: evaluation.request
        Evaluating --> Phase: evaluation.completed
        Phase --> Deciding: decision.request
        Deciding --> Phase: decision.completed
        Phase --> Paused: run.pause / escalate
        Paused --> Phase: run.resume
    }
    Running --> Finalizing: run.terminate (accepted)
    Running --> Finalizing: budget.exhausted / hard limit
    Finalizing --> Completed: report + run record written
    Completed --> [*]
    Completed --> LessonExtraction: async
    LessonExtraction --> [*]
```

### 7.1 Intake (the v1 flow, D6)

The user supplies a short aim: `swarm "speed up the JSONL parser >= 2.5x without
changing the public API"`. The core:

1. Registers the workspace, records the aim and the base commit.
2. Runs `health.check` on the intake pairing before its first spawn, so an
   unresponsive model/harness/directory combination is caught up front (§10.2.1).
3. Spawns a bounded *intake* configuration — by default one or two agents in a
   star with the user as hub — which reads the aim, repo context, and relevant
   **priors** from the lesson store.
4. Issues `objective.propose` (hardened aim, constraints, success criteria,
   budget, termination conditions) and `config.propose` (initial agents and
   pairings, topology, interaction, decision, evaluation plan, control policy,
   approval mode). Every proposed pairing is preflight-checked before any real
   phase spawns it.

The user approves, edits through the same primitives, or has set
`approval_mode=autonomous` in advance. Objective and config are versioned
records, so later changes (`objective.amend`, `config.amend`) are visible and
attributable.

### 7.2 Phases

A **phase** is the tuple `(topology, interaction protocol, decision protocol,
evaluation plan)` active between two control transitions. The brief's seven-phase
Python-performance example is a sequence of phases. The event log records
`phase.started` / `phase.ended {trigger}`; that sequence is the object of
optimization in the research dataset.

---

## 8. The primitive contract

This is the most important invariant: **primitives are the only way to change
runtime state.** Humans, the operator agent, swarm agents and the control policy
all submit the same commands through the command bus.

### 8.1 Envelope

```json
{
  "envelope_id": "env_01JMV9K2P8Q4R",
  "command_id": "cmd_01JMV9K2P8Q4R",
  "run_id": "run_20261206_114500_a7f3",
  "actor": { "kind": "swarm_agent", "id": "bo" },
  "mode": "proposal",
  "primitive": "interaction.switch",
  "params": { "protocol": "adversarial_reasoning", "preserve_competing": true },
  "expected_revision": { "phase": 3, "config": 7 },
  "cause": "ev_eval_009",
  "idempotency_key": "bo-turn-4-adv-switch",
  "justification": "Drafts converged on caching without benchmarking lock contention."
}
```

Fields that matter:
- **`command_id`** makes retries safe: replaying a command id returns its
  recorded outcome.
- **`expected_revision`** makes mutations conditional; a stale revision is
  rejected rather than silently applied.
- **`actor`** is derived from an authenticated token, never from a spoofable CLI
  argument.
- **`cause`** links a change to the event that triggered it.

### 8.2 Command pipeline

```mermaid
sequenceDiagram
    autonumber
    participant A as Actor (user / operator / agent / policy)
    participant G as API gateway
    participant R as Primitive registry
    participant B as Command bus
    participant Q as Authority guard
    participant L as Event log
    participant P as Projections + subscribers

    A->>G: topology.reconfigure {graph: mesh}
    G->>R: resolve + validate schema
    R-->>G: ok
    G->>B: Command(actor, run, payload, cause, expected_revision)
    B->>Q: authorize(command, state)
    alt allowed directly
        Q-->>B: allow
        B->>L: append topology.reconfigured (+ pending effects)
        L-->>P: update state, notify agents/TUI
        B-->>A: accepted (event id)
    else needs approval
        Q-->>B: pending
        B->>L: append primitive.pending_approval
        B-->>A: approval required
    else denied (lock / budget / rights)
        Q-->>B: deny(reason)
        B->>L: append primitive.rejected
        B-->>A: rejected(reason)
    end
```

Rejected and pending primitives are logged too. Research needs to see what the
swarm *wanted* to do, not only what happened.

### 8.3 Primitive catalogue (initial)

Names are `noun.verb`. The control-policy actions from the brief map 1:1.

| Group | Primitives | Policy action |
| --- | --- | --- |
| Run | `run.create`, `run.pause`, `run.resume`, `run.terminate`, `run.fork`, `run.status` | TERMINATE, FORK |
| Objective | `objective.propose`, `objective.amend`, `objective.approve`, `objective.show` | — |
| Config | `config.propose`, `config.amend`, `config.approve`, `config.show` | — |
| Agents | `agent.spawn`, `agent.kill`, `agent.restart`, `agents.expand`, `agents.reduce`, `agent.send`, `pairing.replace` | EXPAND, REDUCE |
| Health | `health.check` (preflight a pairing, model and directory), `health.status`, `health.probe`, `agent.nudge` | — |
| Topology | `topology.reconfigure`, `topology.show` | RECONFIGURE |
| Interaction | `interaction.switch`, `interaction.show` | SWITCH_INTERACTION |
| Decision | `decision.switch`, `decision.request`, `decision.result` | SWITCH_DECISION |
| Evaluation | `evaluation.request`, `evaluation.show`, `evaluation.configure` | EVALUATE |
| Shared state | `message.send`, `blackboard.post`, `blackboard.read`, `blackboard.claim`, `candidate.publish`, `candidate.approve`, `candidate.object`, `hypothesis.add`, `hypothesis.dismiss`, `hypothesis.reopen` | REOPEN |
| Workspace | `workspace.isolate`, `workspace.share`, `workspace.merge`, `workspace.promote` | — |
| Git trees | `tree.create`, `tree.checkout`, `tree.branch`, `tree.merge`, `tree.diff`, `tree.promote`, `tree.list` | — |
| Human | `escalate`, `approval.grant`, `approval.deny`, `lock.set`, `lock.clear` | ESCALATE |
| Budget | `budget.set`, `budget.show` | — |

Scope is explicit. `agent.kill` ends one session; `run.terminate` ends the run and
all sessions. The initial spawn is part of `config.approve`; later additions are
`agent.spawn` / `agents.expand`. CONTINUE is the absence of a control primitive.

Internal primitives (`observe_session`, `agent.heartbeat`, `agent.health.changed`,
`agent.usage`, `limit.detected`, `evaluation.completed`, `deadline.reached`) are
registered too, but only the corresponding service principals can call them.
Terminal text, evaluator output and model suggestions enter the core through
these contracts and carry no implicit authority.

### 8.4 Authority model (D4)

Every primitive is checked against three things:

1. **Actor-class rights** (default table in the registry, overridable per run):

   | Actor | Default |
   | --- | --- |
   | `user` | everything |
   | `operator` | everything the user delegated (default: same as user, logged as operator) |
   | `agent:*` | shared-state primitives, `evaluation.request`, `decision.request`, `escalate`; structural primitives (`topology.*`, `interaction.switch`, `agents.*`, `run.terminate`, `objective.amend`) need policy approval per mode |
   | `policy:*` | structural primitives per mode |

2. **Approval mode** (set at intake, changeable by the user):
   - `autonomous`: swarm and policy structural changes apply immediately; the
     user can veto or revert.
   - `supervised` (default): structural changes need `approval.grant`, with
     optional auto-approve after a timeout.
   - `manual`: only the user changes structure; the swarm can only propose.

3. **Locks and hard limits**: the user can `lock.set topology` or
   `lock.set objective`, making a dimension immutable for non-user actors.
   Budget and resource limits from the governor are always enforced for all
   actors; the user can raise the budget explicitly.

"Last word" works like this: user primitives win any conflict, a user
`approval.deny` cancels a pending swarm proposal, and any swarm-applied change in
autonomous mode can be reverted with a user primitive. Every case is logged.

### 8.5 Durability rules

Borrowed from `arch_codex`:
- Commit each accepted change, its events, and any pending effects in **one
  database transaction**; dispatch external work only after commit.
- On restart, **reconcile** pending launches and jobs with stable session/job ids
  before retrying. Record ambiguous deliveries and avoid blind resends where an
  adapter lacks deduplication.
- Use **per-run sequence numbers** for clients. A snapshot carries its sequence
  number; a reconnect resumes after that number.
- Before activating a phase switch, **quiesce affected sessions and fence queued
  deliveries** under the old revision; reauthorize pending work before delivery
  or cancel it. Keep the previous phase active while preparing the switch, and
  keep affected sessions paused if enforcement fails at cutover.
- **Idempotency keys** make retried commands return their recorded outcome.

---

## 9. The five dimensions as plugins

All dimension plugins share one shape, which keeps them decoupled from the
kernel:

```text
Plugin
  id, version, kind            # topology | interaction | decision | evaluator | control_policy | diagnostic | health_checker
  config_schema                # validated at config.approve / *.switch
  on_activate(ctx, config)  -> Effects
  on_event(ctx, event)      -> Effects
  on_deactivate(ctx)        -> Effects

ctx     = read-only state view (projections) + run/phase ids + clock
Effects = [ AgentDirective(to, text)
          | ProposedPrimitive(cmd)
          | Emit(event)
          | Done(result) ]
```

| Kind | Examples | Typical effects |
| --- | --- | --- |
| **Topology** | singleton, isolated, star, hierarchy, mesh, sparse, linear, blackboard, hybrid | Produces a graph only (pure function `config -> graph`). |
| **Interaction** | independent exploration, delegation, deliberation, peer review, competition, blackboard collaboration, negotiation, adversarial, synthesis, emergent | Directives to agents; `Emit(phase.exit_condition_met)`; may propose `decision.request` or `evaluation.request`. |
| **Decision** | none, majority, weighted, unanimity, truth-wins, best-of-N, delegated, argument-based, synthesis, Pareto, satisficing, external arbitration | `Done(DecisionResult{selected, preserved, rationale})`; agentic variants propose `run.fork` with `purpose=decision`. |
| **Evaluator** | shell-command, benchmark, LLM-judge, human, independent-swarm | `Done(EvaluationResult)` |
| **Diagnostic** | convergence, groupthink, stagnation, chatter, information loss | `Emit(diagnostic.raised{kind, severity, evidence})` |
| **Health checker** | response probe, usage probe, staleness, unresponsiveness | `Done(HealthVerdict)` / `Emit(agent.health.changed)` |
| **Control policy** | static script, rule-based adaptive, supervisor-agent, swarm-vote, hybrid | `ProposedPrimitive(...)` only |

Because plugins return only effects, the same plugin can run in-process (v1), as
a subprocess (in any language), or remotely. That is the main decoupling seam and
the place where most research happens.

**Control loci** map onto the control-policy plugin: *static* replays a fixed
phase script; *deterministic adaptive* runs a rule table (trigger → primitive);
*centralized agentic* gives a supervisor agent the swarm tool; *decentralized*
lets agent proposals pass via policy; *hybrid* (v1 default) combines a rule
engine with agent proposals under the authority guard.

**Hard invariant on truth-based decisions:** `truth_wins` and `satisficing`
cannot resolve to accepted based solely on agent self-assertion or peer applause.
The core requires an independent artifact evaluation with
`constraints_satisfied == true` before unlocking `run.terminate(accepted)`.

---

## 10. Execution plane

### 10.1 Agent lifecycle

A per-agent state machine: `created → starting → working → idle → done`, plus
`blocked` (permission prompt or question), `exited`, `lost`, `failed`. The agent
manager emits `agent.blocked`, `agent.stalled` (no progress for N minutes) and
`agent.exited {code}`. The control policy decides what to do (restart, replace
with another pairing, reduce, escalate). The kernel never silently "fixes"
things, because policy owns the decision and the log records it.

### 10.2 Agent health: preflight and runtime

Health is handled by a dedicated monitor with two jobs: prove a pairing is
healthy **before** it is spawned, and keep every live agent **from going stale**
during the run. Both are deterministic, event-derived and recorded, so a run can
be audited and compared later. Health is exposed as primitives
(`health.check`, `health.status`, `health.probe`, `agent.nudge`) so the user, the
operator agent and the swarm itself can all request or inspect it.

#### 10.2.1 Preflight — is this pairing healthy before we spawn?

Before the initial spawn, and before any replacement spawn, the core runs a
bounded `health.check` for the resolved pairing in the target directory:

- **Static checks.** Harness binary exists and its version is compatible with the
  driver; the model id is accepted; the working directory exists and is writable
  and the requested isolation mode is viable; credentials/login are available;
  the agent-side tool (CLI or MCP) is reachable; permission and trust setup was
  applied; the capability descriptor loaded.
- **Dynamic probe.** Launch a short-lived, throwaway session in the target
  directory (or a temporary clone when the real directory must stay clean) with a
  fixed minimal prompt. Require a valid, well-formed response within a bounded
  timeout. Verify the agent-side tool authenticates and can reach the core, and
  that telemetry (status, and usage where supported) is readable. Tear the probe
  down cleanly.
- **Verdict.** `healthy`, `degraded` or `unhealthy`, with evidence and any
  missing capabilities. The verdict is stored next to the resolved launch settings
  in the run record.
- **Policy outcome.** On `unhealthy`, the driver's declared fallback is tried
  (alternate model or pairing) or the case is escalated; a real phase never starts
  on an unhealthy pairing. On `degraded` (for example no cost reporting or no
  mid-run messaging), the run proceeds with the limitation recorded and the
  configuration adapted.
- **Cost and caching.** Probes are bounded and counted against budget. Results
  are cached by `(harness, version, model, options, directory fingerprint)` with a
  TTL, and invalidated when the directory or versions change, so repeated runs do
  not pay the probe cost.
- **Pluggability.** Probe strategy, timeout and expected response shape live in a
  per-harness `health_checker` plugin/adapter, so a new harness adds a checker
  without touching the kernel.

#### 10.2.2 Runtime — keeping live agents from going stale

During a run the monitor separates **liveness** (the session is alive) from
**progress** (the work is advancing). Work that is alive but not progressing is
the stale case that must be caught.

- **Signals.** `hc` status events (`working / idle / blocked / exited / lost`),
  turn counters, agent-side tool heartbeats, new blackboard/candidate/revision
  events, score deltas from evaluation, and token burn. Status comes from the
  session substrate, never from screen-scraping.
- **Events.** `agent.heartbeat` and `agent.health.changed {healthy | degraded |
  stalled | unresponsive | blocked}` with cause and evidence, appended to the run
  log.
- **Detectors** (per-agent, phase-aware thresholds): idle beyond the phase
  budget; repeated identical output; no candidate or blackboard progress while
  tokens burn; a tool-use loop; `blocked` waiting for a permission prompt or
  question; an unresponsive session.
- **Recovery ladder** (chosen by the control policy, not the monitor): nudge
  (`agent.nudge` / `agent.send`), interrupt and re-prompt, restart with a
  continuation, replace the pairing, reduce the roster, or escalate.
- **Anti-false-positive.** Phase-specific grace for long builds and test runs,
  cooldowns and anti-thrash, and a clear separation between `blocked` (needs a
  human) and `stalled` (no progress). An LLM judge may only disambiguate; the
  primary watchdog stays deterministic and cheap.

This section is the pre-spawn and in-run companion to the failure handling in
§11.4: the monitor produces health evidence, and policy decides what to do with
it.

### 10.3 Topology enforcement matrix

`TopologyGraph` evaluates `(caller, operation, target)` before executing any
execution-plane primitive.

| Topology | `message.send` | blackboard read/post | peer candidate read | hypothesis access |
| --- | --- | --- | --- | --- |
| Singleton | N/A | self scratchpad | N/A | full |
| Isolated | blocked | blocked (read-only task info only) | blocked | create own only |
| Star | hub ↔ spoke only; spoke ↔ spoke blocked | hub R/W, spokes assigned slice | hub all, spokes own | hub curates |
| Hierarchy | parent ↔ child | scoped subtree boards | parent reads children | aggregated upward |
| Linear | stage i → i+1 | stage i writes, i+1 reads | predecessor only | passed forward |
| Sparse | explicit directed edges | edge-scoped | permitted neighbours | edge-scoped |
| Mesh | any ↔ any + broadcast | shared channels | configurable | shared R/W |
| Blackboard | blocked (no private DMs) | full structured namespaces | shared/indexed | shared R/W |
| Hybrid | per-subgraph overlay | scoped by subgraph | scoped | scoped + escalated |

### 10.4 Interaction protocols

Topology defines what edges exist; the interaction protocol defines turn
structure, required outputs and completion triggers over those edges.

| Protocol | Required outputs | Completion trigger |
| --- | --- | --- |
| independent exploration | hypothesis + candidate | N distinct proposals or timeout |
| delegation | task post → claim → candidate | all delegated tasks resolved |
| deliberation | critiques referencing peers | all proposals critiqued + provisional synthesis |
| peer review | structured reviews with file:line refs | quorum of reviews on latest revision |
| competition | runnable candidate in isolated worktree | deadline or K runnable candidates |
| blackboard collaboration | claims + commits to integration | integration builds and passes smoke checks |
| negotiation | trade-off proposals | acceptable compromise reached |
| adversarial reasoning | falsification tests, counterexamples | surviving hypotheses withstand suite |
| synthesis | combined candidate citing parents | synthesis incorporates cited elements |
| emergent coordination | self-organized roles/claims | swarm proposes evaluation or decision |

### 10.5 Workspace isolation

The workspace manager chooses one of: shared directory, per-agent git worktree,
per-candidate git worktree, copy-on-write sandbox, or read-only peer mounts.
Mode is set by run configuration and changeable through `workspace.*` primitives.

- **Isolated / competition**: each agent edits its own worktree/branch, so no
  agent touches another's files or the user's primary tree.
- **Deliberation / peer review**: each agent keeps its own workspace; peers are
  mounted read-only (or exposed as diffs) for inspection without overwrite.
- **Blackboard collaboration**: participants' workspaces point at a shared
  integration worktree; path-lease checks (`blackboard.claim`) prevent edit
  collisions.
- **Non-git fallback**: an ephemeral shadow git repo inside the run directory
  gives non-git folders the same branching/diffing/worktree behaviour.

Adapters declare a `cwd_rebind_strategy` (`symlink_live` or
`respawn_with_handoff`) because some harnesses resolve the working directory once
at startup. When a switch changes the underlying worktree and the harness caches
the real path, the core saves a compact continuation and restarts that session in
the new worktree.

**Honest enforcement statement:** messaging and blackboard ACLs are strong;
worktree isolation is strong for honest agents and leaky if an agent has
unrestricted filesystem access. Harness permission flags and optional OS sandbox
adapters (containers, bubblewrap, `sandbox-exec`, Windows AppContainer) are
defense in depth. The run records the **enforcement level** actually achieved,
so research data notes it.

### 10.5.1 Multi-tree git model

Swarm Harness itself lives in git (this repository is the project's source of
truth), and a swarm run operates on the *user's* project repository. A single run
is allowed to own **several git trees at once** — that is a first-class
coordination mechanism, not an edge case.

The workspace manager models each run as a forest of trees rooted at a recorded
**base commit** (`base_sha`) of the user's repository:

- **Run root tree.** A private clone or worktree of the project repo pinned at
  `base_sha`. All run-owned branches and worktrees descend from it; the user's
  primary working tree is never modified until the run accepts a result.
- **Per-candidate trees.** Each candidate slot (`cand-a`, `cand-b`, `H1`, `H2`)
  is a branch + worktree under the run root. Isolated and competition phases map
  one tree per agent; synthesis creates a new tree branched from a chosen
  parent.
- **Per-agent trees.** A single agent can own a branch/worktree, distinct from a
  candidate tree, when two agents must build the *same* candidate in isolation.
- **Integration tree.** A shared worktree for blackboard-collaboration phases,
  merged from selected candidate trees; merges are recorded with commit ids.
- **Sub-run trees.** A decision sub-swarm or fork gets its own run root (its own
  base commit or a checkpoint of the parent), so nested and counterfactual work
  cannot corrupt the parent's trees.

Coordination is expressed in git, not only in messages:

- **Hand-off by ref.** A candidate is published by recording its commit id; peer
  review reads that tree (or a read-only mount/diff) without writing to it.
- **Merges are explicit primitives.** `workspace.merge` / `workspace.promote`
  perform controlled merges and record the resulting commit, conflict state and
  source refs as provenance. A successful integration emits an event that can
  trigger evaluation or a phase change.
- **Comparison is cheap.** Best-of-N, deliberation and replay all reference
  commits and diffs, so the same trees serve execution, evaluation
  (clean-room checkout of `base_sha` plus allowed paths) and run history.
- **Isolation stays real.** Trees live under the run vault, not in the user's
  checkout; agents get a `cwd` into their assigned tree only. The board and
  routing rules decide who may read which tree, matching the topology matrix
  (§10.3).

The workspace port hides the backend, so the same model works for a plain
directory (shadow git repo) and for a real repo; the important invariant is that
**every candidate and every cross-agent hand-off has a git identity (commit id)
that the event log can reference for replay and audit.**

### 10.6 `hc` session-port contract

The core opens a long-lived `hc connect` framed JSON-RPC channel and uses:
- `terminal.run`, `terminal.send`, `terminal.interrupt`, `terminal.kill`,
  `terminal.rm`, `terminal.read`, `terminal.list`;
- `events.subscribe({ labels: { swarm_run: run_id } })` for push telemetry:
  initial snapshot plus ordered events (`created`, `status`, `turn`, `lost`,
  `restarted`, `finished`, `removed`) and periodic heartbeats.

Agents are launched with labels identifying run, agent and harness, `no_parent`
and `outlive_parent` set so a core restart never orphans or kills live agents.
Status (`idle`, `working`, `done`, `blocked`, `error`) comes from `hc`'s native
agent-state reporting, not screen-scraping.

Steering is **turn-gated**: queued `<swarm-turn>` messages are delivered only when
the agent is `idle`/`done`. An urgent control primitive may `terminal.interrupt`
(preempt a working turn), wait for idle, then deliver the new phase envelope.
When status is `blocked` (permission prompt or question), the core emits an
`AgentBlocked` event so the human can attach and answer, or the policy can
escalate. The core never blind-bypasses permissions.

### 10.7 Harness capability descriptor

Each driver publishes a descriptor; the run record stores the **resolved**
settings.

```yaml
harness: codex
models: [gpt-6.2-sol]
options:
  effort: [low, medium, high, xhigh]
supports:
  deliver_message_midrun: true
  idle_detection: hc_status
  token_usage: session_log
  cost_reporting: false
  permission_change_midrun: requires_restart
  mcp_tools: true
health:
  preflight_probe: true
  probe_timeout_s: 90
  heartbeat: status_events
  staleness_detection: [idle, no_progress, tool_loop]
limits:
  detects: [rate_limit, quota_exhausted, context_window_exceeded, model_unavailable]
  fallbacks: [retry, switch_model, compact_context, reduce_concurrency]
  retry_hint: true
cwd_rebind_strategy: symlink_live
```

### 10.8 Harness adapter matrix (v1)

These are adapter-owned details, verified against local installs at the time of
writing. Versions and exact flags are examples, not architecture; keep them
isolated in the driver so they can change without touching the core.

| Harness | Launch pattern | Effort mapping | Telemetry source |
| --- | --- | --- | --- |
| Claude Code | `claude --model <M> --effort <tier> --append-system-prompt <P> --mcp-config <J> [perms] <task>` | native `--effort` | project session JSONL usage parser |
| Codex | `codex --no-daemon --model <M> -c model_reasoning_effort=<tier> -c mcp_servers.swarm=... [perms] <task>` | `model_reasoning_effort` | session rollout JSONL |
| Antigravity CLI | `agy --model <M> --effort <tier> --prompt-interactive <task>` | native `--effort` | conversation transcript JSONL |
| OpenCode | `opencode --mini --model <provider/M> [--auto] --prompt <task>` | model suffix / config | `opencode export` JSON |
| pi | `pi --model <provider/M[:thinking]> --append-system-prompt <P> --session-dir <D> <task>` | `:thinking` suffix | session JSONL |

The adapter is responsible for trust/permission setup and cleanup (for example,
Antigravity's trusted-workspace entry), using an advisory-locked,
reference-counted journal reconciled on startup so a crashed run never leaves
dangling state.

### 10.9 Mid-run steering envelope

When topology, interaction or decision changes mid-run, live sessions receive a
typed delta via `terminal.send`:

```xml
<swarm-turn run="run_a7f3" seq="88" phase="3" trigger="premature_convergence_detected">
  PROTOCOL CHANGE
  - topology: mesh (peer messaging enabled)
  - interaction: adversarial_reasoning (sign-offs disabled; falsify peers)
  - decision: no_decision (preserve competing hypotheses)
  - reopened: hyp_async_io
  REQUIRED NEXT OUTPUT
  Run falsification checks against at least one peer hypothesis and post evidence.
</swarm-turn>
```

Where a harness cannot absorb a change mid-session (for example a permission
change), the capability descriptor says `requires_restart`; the agent manager
restarts the session with a resume prompt.

---

## 11. Control plane

### 11.1 Objective, budget, termination

- **Objective manager** stores the aim → hardened objective, constraints,
  success criteria, budget and termination conditions, versioned and approvable.
- **Resource governor** tracks elapsed time, active agents, tokens and cost;
  enforces hard ceilings preemptively; emits warnings at 80% and 95% and can
  terminate with the best verified candidate at 100%. Strict token/cost caps
  require an execution path that can enforce them; otherwise usage is reported as
  measured, estimated, or unknown. It also owns runtime **provider-limit handling**
  (rate limits, quota and context-window exhaustion) — see §11.1.1.
- **Lifecycle/termination** owns the run state machine, clean shutdown and the
  final report, including any teardown left unresolved.

#### 11.1.1 Provider and harness limits during execution

A pairing can fail *legitimately* mid-run even when it passed preflight: an
individual harness or model may return rate-limit (HTTP 429), quota-exhausted,
context-window-full, model-unavailable, or transient provider errors. These are
expected operating conditions, not swarm failures, and must be monitored and
handled gracefully.

- **Detection.** The harness driver classifies terminal output and exit signals
  into a typed `limit.*` event (`rate_limit`, `quota_exhausted`,
  `context_window_exceeded`, `model_unavailable`, `transient_error`) with the
  provider's retry hint when present. `agent.usage` observations from session
  telemetry feed the governor so it can predict exhaustion before the hard stop.
- **Context-window exhaustion** is distinguished from a dead session: the work is
  intact but the session cannot continue. The core compacts the session (summarize
  the transcript, keep the current candidate and task) and restarts the agent with
  a continuation prompt, rather than discarding its progress.
- **Fallback ladder** (configurable in `config.propose`, enforced by the
  governor, chosen by policy for adaptive cases): retry with backoff on transient
  errors → reroute the task to a declared alternate pairing/model (for example a
  different provider or a lower-effort variant) → reduce concurrency to relieve a
  shared rate limit → degrade the interaction (fewer peers, lighter protocol) →
  pause and escalate to the human. The pairing's capability descriptor declares
  what it can do (`retry`, `switch_model`, `compact_context`, `none`) so the
  ladder only offers real options.
- **Continuity.** Rerouting preserves provenance: the new agent inherits the
  candidate, worktree and blackboard context, the switch is logged as a
  `pairing.replaced {reason: limit.*}` event, and the phase does not restart from
  scratch. Pending deliveries under the failed session are fenced and
  reauthorized before redelivery (§8.5).
- **Fair budget accounting.** Retries and reroutes count against the same budget;
  the governor reserves capacity before redispatch and reconciles observed usage,
  so a flaky provider cannot silently drain the run. Repeated limits on one
  pairing are recorded so RSI can learn which `(model × harness)` combinations are
  unreliable for which task types.
- **Human visibility.** Limit events raise a cockpit notice and a `budget.warning`
  style banner ("codex/gpt-6.2-sol rate-limited; rerouted ada to claude/opus"),
  so the operator always understands why the roster changed. In `manual` approval
  mode the reroute waits for approval; in `supervised` it auto-applies for
  non-destructive substitutions.

### 11.2 Decision protocols

The decision engine supports three implementation classes:
- **Deterministic**: pure reducers over votes, evaluator score vectors and
  constraint flags (none, majority, weighted, unanimity, truth-wins, best-of-N,
  satisficing, Pareto).
- **Agentic sub-swarm**: a bounded child run with its own config and budget slice
  (argument-based selection, synthesis, delegated authority, external
  arbitration).
- **Emergent**: peers propose a decision rule; the policy guard verifies hard
  invariants before ratifying.

Evaluation supplies evidence; the decision protocol decides what to do with it;
the control policy decides what happens next. Keeping these separate is what lets
the system adapt instead of merely score.

### 11.3 Control policy

Listens to events, evaluation results and diagnostics, and emits proposed control
primitives such as `interaction.switch`, `topology.reconfigure`, `agents.expand`,
`run.terminate`. It combines deterministic rules with agent proposals. Anti-thrash
cooldowns and human-veto windows are enforced by the guard, not the policy.

### 11.4 Failure handling

- Unhealthy pairing at preflight → try the declared fallback pairing, then
  escalate; never start a real phase on a pairing that failed `health.check`
  (§10.2.1).
- Unexpected session exit → mark failed, retain worktree commits, respawn or
  continue with N−1 peers (unanimity scopes to the live healthy roster, or
  escalates if quorum drops below minimum).
- Stale or unresponsive agent (alive but not progressing) → follow the health
  recovery ladder: nudge, interrupt and re-prompt, restart with continuation,
  replace the pairing, reduce, or escalate (§10.2.2).
- Provider or harness limit hit mid-run (rate limit, quota, context window,
  model unavailable) → classify the `limit.*` event and follow the fallback
  ladder: retry with backoff, reroute to an alternate pairing, reduce
  concurrency, degrade the interaction, or pause and escalate, preserving
  candidate and context continuity (§11.1.1).
- Daemon crash → on startup replay the event-log tail to rebuild state and
  rebind surviving sessions by label.

---

## 12. Evaluation plane

### 12.1 Producer–evaluator firewall

Artifact evaluation runs against a **clean-room** checkout: start from the base
commit, apply only allowed source paths from the candidate, and overlay protected
evaluation paths (tests, benchmarks, evaluation scripts) from the base commit.
Candidate modifications to protected paths are reported separately as proposed
test additions for explicit review. This prevents reward hacking (deleting a
failing assertion to make tests pass). Evaluators run as isolated subprocesses
with strict timeouts and captured output.

### 12.2 Evaluation request and result

An `EvaluationRequest` records: type (`artifact` or `process`), objective and
criteria revision, evaluator id and version, immutable candidate ids or a bounded
trace range, baseline if applicable, and time/resource limits.

```json
{
  "eval_id": "eval_01JMVA882",
  "run_id": "run_a7f3",
  "at_seq": 114,
  "category": "both",
  "artifact": {
    "scores": {
      "cand-H1": { "composite": 0.94, "speedup_x": 3.12, "tests_pass_rate": 1.0 },
      "cand-H2": { "composite": 0.71, "speedup_x": 1.81, "tests_pass_rate": 1.0 }
    },
    "confidence": 0.93,
    "constraints_satisfied": { "cand-H1": true, "cand-H2": false },
    "unresolved_issues": [],
    "information_gaps": ["Concurrent reader thread-safety not yet stressed"],
    "minority_hypothesis_supported": false
  },
  "process": {
    "diversity_index": 0.68,
    "premature_convergence_risk": 0.19,
    "comm_to_artifact_ratio": 0.27
  },
  "recommended_action": "SWITCH_INTERACTION:peer_review"
}
```

Evidence is bound to exact candidate and criteria revisions. Late results are
stored for history and checked for applicability before use.

### 12.3 Process diagnostics

| Pathology | Computable signal | Adaptive trigger |
| --- | --- | --- |
| Premature convergence / groupthink | high pairwise diff similarity early, or unanimous sign-offs with zero objections | `interaction.switch(adversarial_reasoning)` or expand with an orthogonal model |
| Minority hypothesis neglect | hypothesis with supporting evidence discarded without falsifying evidence | `hypothesis.reopen` |
| Stagnation | K turns with negligible best-score delta and repeated diffs | fork, reconfigure, or escalate |
| Excessive communication | message tokens far exceed artifact/verification events | switch to competition or isolate |

---

## 13. Persistence, replay and learning

### 13.1 Event log as source of truth

The append-only log records at minimum: run lifecycle and phase transitions;
actor, primitive, arguments and authorization outcome; agent lifecycle and status;
preflight health verdicts and `agent.heartbeat` / `agent.health.changed` events;
`limit.detected` and `pairing.replaced` events with their causes;
git tree creation, branch, merge and promotion events with source and resulting
commit ids;
communication and blackboard mutations with provenance; topology/interaction/
decision changes **and their triggers**; evaluation requests, evidence and
decisions; budget consumption; final outcome and termination reason. Events are
versioned contracts so old runs stay replayable.

Projections:
- **Run state** — authoritative read model for the outer loop and snapshots.
- **Dashboard view** — what the TUI/web renders; reconnect = snapshot + replay.
- **Research dataset** — flat records for comparison.

### 13.2 Storage layout

```text
~/.local/share/swarm-harness/
├── ledger.db
└── runs/
    └── run_a7f3/
        ├── manifest.json
        ├── events.jsonl
        ├── trees/
        │   ├── root/          # pinned at base_sha
        │   ├── cand-a/        # per-candidate worktree + branch
        │   ├── cand-b/
        │   ├── integration/    # shared collaboration tree
        │   └── view/<agent>/   # stable cwd per agent (symlink/junction)
        ├── repo.bundle        # all refs: base_sha + candidate/phase commits
        └── artifacts/
```

`repo.bundle` captures every tree and commit the run produced, so the whole
forest is portable and replayable even after the worktrees are cleaned up.

### 13.3 Analytical schema (SQLite, illustrative)

```sql
CREATE TABLE runs (
    run_id              TEXT PRIMARY KEY,
    parent_run_id       TEXT REFERENCES runs(run_id),
    created_at_ms       INTEGER NOT NULL,
    finished_at_ms      INTEGER,
    task_category       TEXT NOT NULL,
    repo_fingerprint    TEXT,
    raw_aim             TEXT NOT NULL,
    hardened_charter    TEXT NOT NULL,
    control_model       TEXT NOT NULL,
    outcome             TEXT,
    final_best_score    REAL,
    constraints_ok      INTEGER,
    total_wall_ms       INTEGER,
    total_tokens        INTEGER,
    total_cost_usd      REAL,
    trajectory_signature TEXT NOT NULL
);

CREATE TABLE agent_pairings (
    pairing_id          TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(run_id),
    agent_name          TEXT NOT NULL,
    harness_id          TEXT NOT NULL,
    harness_version     TEXT NOT NULL,
    provider            TEXT NOT NULL,
    model_id            TEXT NOT NULL,
    effort_tier         TEXT,
    permission_profile  TEXT NOT NULL,
    harness_specific    TEXT NOT NULL,
    turns_completed     INTEGER DEFAULT 0,
    tokens_used         INTEGER DEFAULT 0,
    cost_usd            REAL DEFAULT 0.0,
    candidates_submitted INTEGER DEFAULT 0,
    contributed_to_winner INTEGER DEFAULT 0
);

CREATE TABLE phase_trajectories (
    run_id              TEXT NOT NULL REFERENCES runs(run_id),
    phase_index         INTEGER NOT NULL,
    start_seq           INTEGER NOT NULL,
    end_seq             INTEGER,
    topology            TEXT NOT NULL,
    interaction_protocol TEXT NOT NULL,
    decision_protocol   TEXT NOT NULL,
    entry_trigger       TEXT NOT NULL,
    score_before        REAL,
    score_after         REAL,
    score_delta         REAL,
    diversity_after     REAL,
    cost_delta_usd      REAL,
    wall_delta_ms       INTEGER,
    PRIMARY KEY (run_id, phase_index)
);

CREATE TABLE evaluations (
    eval_id             TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(run_id),
    at_seq              INTEGER NOT NULL,
    phase_index         INTEGER NOT NULL,
    evaluator_kind      TEXT NOT NULL,
    result_json         TEXT NOT NULL
);

CREATE TABLE rsi_priors (
    prior_id            TEXT PRIMARY KEY,
    task_category       TEXT NOT NULL,
    context_condition   TEXT NOT NULL,
    recommended_transition TEXT NOT NULL,
    supporting_runs     INTEGER NOT NULL,
    mean_score_delta    REAL NOT NULL,
    mean_cost_usd       REAL NOT NULL,
    confidence_interval REAL NOT NULL,
    evidence_run_ids    TEXT NOT NULL
);

CREATE TABLE rsi_lessons (
    lesson_id           TEXT PRIMARY KEY,
    source_run_id       TEXT NOT NULL REFERENCES runs(run_id),
    scope               TEXT NOT NULL,
    statement           TEXT NOT NULL,
    verification_basis  TEXT NOT NULL,
    times_retrieved     INTEGER DEFAULT 0,
    empirical_lift      REAL DEFAULT 0.0
);
```

These tables directly support the brief's comparisons: behavior sequence
(`phase_trajectories` ordered by index with `entry_trigger`), model × harness by
task (`agent_pairings` joined with `runs.task_category`), and sequence
optimization (`runs.trajectory_signature` grouped).

### 13.4 Replay and forks

1. **Deterministic state replay**: `swarm replay <run_id>` folds `events.jsonl`
   from offset 0 to reconstruct roster, topology, blackboard, the git tree forest
   (commit at each `tree.*` event), candidate diffs and evaluation cards at any
   sequence number. No LLM calls. Agent *reasoning* is not derivable from events;
   transcripts are kept in the artifact store for inspection.
2. **Counterfactual fork**: `swarm fork <run_id> --at-seq N --apply '<primitive>'`
   restores every git tree and the blackboard as of `N` from `repo.bundle`, links
   `parent_run_id`, and runs an alternative policy sequence — enabling causal A/B
   testing from identical mid-run states.

### 13.5 RSI

- A post-run **trajectory distiller** computes per-phase marginal
  `score_delta / cost_delta`, updates priors and `(model × harness)` competence
  tables, and extracts a small number of lessons **only when backed by a verified
  evaluation transition**. It never stores unverified agent opinion.
- Intake retrieves top priors for the inferred task category while reserving a
  configurable exploration probability, so under-sampled pairings and transitions
  are still tested.
- A `swarm bench` runner executes task suites across policy A vs B, or
  RSI-enabled vs cold-start, with fixed seeds and base commits, promoting
  lessons/priors to defaults only when verified pass-rate or score-per-dollar
  improves.
- Lessons surface at the planning step as proposals or defaults, never as silent
  mutations. Every adopted lesson records source and adoption, so experiments can
  compare runs with and without reuse.

---

## 14. Clients and interfaces

```mermaid
flowchart LR
    subgraph Core["swarmd"]
        API["Control API<br/>commands"]
        Q["Queries / snapshots"]
        SUB["Event stream"]
    end
    CLI["CLI / Cockpit TUI"] --> API
    CLI --> Q
    CLI --> SUB
    MCP["Operator agent<br/>MCP / local socket"] --> API
    MCP --> Q
    WEB["Web client (future)"] --> API
    WEB --> Q
    WEB --> SUB
    BR["Run browser / analysis"] --> Q
    BR --> SUB
```

- **Wire protocol**: framed JSON-RPC 2.0 over a Unix domain socket on
  Linux/macOS and a named pipe on Windows, plus an optional loopback
  HTTP/WebSocket endpoint speaking the same messages for the web client.
- **Reconnect**: `subscribe({ run_id, after_seq })`. A fresh attach returns a
  snapshot plus `snapshot_seq`, then live events with `seq > snapshot_seq`. A
  reconnect with `after_seq > 0` streams exact missed events from the log and then
  resumes live push.
- **One registry feeds every surface**: CLI autocomplete, TUI palette, MCP tool
  schema, help text and generated docs.
- **Cockpit TUI** is stateless: it keeps a local view model, coalesces high-rate
  events for rendering, and recovers from a snapshot on reconnect. A key can
  temporarily hand the terminal to `hc attach` for raw interaction, then detach
  back with no state loss.
- **Operator agent** gets a constrained capability set and calls the same
  primitives; it translates intent and previews translated primitives before
  execution.
- **Web client** is a sibling of the TUI over the same API/stream.
- **Run browser** reads projections for filtering, comparison, replay and export.

A pragmatic packaging choice: the CLI auto-starts an embedded `swarmd` as a local
daemon exposing a local socket, then attaches to it. This keeps the "core is the
server" model while remaining a single-command experience.

---

## 15. Module boundaries and decoupling rules

These rules are the practical definition of "modular and decoupled." Treat them
as architectural tests in review and in CI.

1. **Dependency inversion.** The domain core imports only port interfaces. It
   never imports `hc`, a database driver, an HTTP client, or a UI toolkit.
2. **Adapters depend on the domain, not the reverse.** `session-hc`, `store-sqlite`,
   `evaluator-tests`, etc. are leaves.
3. **No cross-plane direct calls.** Planes exchange commands (via the bus) and
   events (via the log). Reads go through query interfaces.
4. **The control policy issues primitives, not calls.** Policy, swarm agents and
   humans share one authorized path.
5. **The registry is the single source of truth** for primitives and plugin ids.
   No surface hard-codes a command list.
6. **Events are versioned contracts.**
7. **Plugin interfaces are small and stable.** A topology plugin must not know
   about evaluation; an evaluator must not know about topology.
8. **The UI is a client.** It has no write path other than the control API and no
   state authority other than its local projection.

```mermaid
flowchart BT
    domain["domain<br/>primitives · events · entities ·<br/>Effects · plugin + port interfaces"]
    kernel["kernel<br/>bus · authority · event log ·<br/>projections · scheduler · plugin registry"]
    planes["planes<br/>execution · control · evaluation"]
    plugins["plugins/*<br/>topologies · interactions · decisions ·<br/>evaluators · diagnostics · policies"]
    learning["learning<br/>registry · analytics · lessons"]
    adapters["adapters/*<br/>hc · harness drivers · sqlite ·<br/>git · shell · llm-judge"]
    api["api<br/>registry to JSON-RPC · MCP · WS"]
    clients["clients/*<br/>cli · tui · web · operator · agent-tool"]
    daemon["daemon / composition root<br/>wires adapters into ports"]

    kernel --> domain
    planes --> kernel
    planes --> domain
    plugins --> domain
    learning --> domain
    adapters --> domain
    api --> kernel
    daemon --> api & planes & plugins & adapters & learning
    clients -. "wire protocol only" .-> api
```

- `domain` depends on nothing; it holds the vocabulary of the system.
- **Plugins depend only on `domain`**, so they can live in separate packages.
- **Clients depend only on the wire protocol** (plus a generated SDK); the TUI can
  even be a different language from the core.
- Only the `daemon` composition root knows concrete adapters.

### 15.1 Repo layout

```text
swarm_harness/
  core/
    domain/          # primitives, events, effects, ports, plugin interfaces
    kernel/          # bus, authority, eventlog, projections, scheduler
    planes/
      execution/     # agent_manager, topology, router, interaction_engine, shared_state, workspace
      control/       # objective, control_policy, decision_engine, resources, lifecycle
      evaluation/    # gateway, diagnostics
    learning/        # run_registry, analytics, lessons
    api/             # registry export, jsonrpc, mcp, ws
    daemon/          # composition root, config, plugin discovery
  plugins/
    topology/  interaction/  decision/  evaluator/  diagnostic/  health/  policy/
  adapters/
    session_hc/  harness_claude/  harness_codex/  harness_opencode/  harness_pi/  harness_agy/
    storage_sqlite/  workspace_git/  evaluator_shell/  evaluator_llm/
  clients/
    cli/  tui/  agent_tool/  operator/
  primitives.yaml    # single registry source; generates CLI/MCP/TUI/docs
```

### 15.2 Language choice

The architecture is stack-neutral because clients use the wire protocol and
plugins use effects. A pragmatic default is a **Python core plus a
protocol-first API**, which favors fast research iteration and easy plugin
authoring, with an optional Rust TUI or a single-binary packaging path later.
Rust-first (as `arch_agy` proposes) gives the best install story and shim latency
but the slowest contributor loop and the highest type-modeling cost; if chosen,
keep it a deliberate packaging decision, not a lock-in of the domain design.

---

## 16. Testing at every step

The architecture is designed to be testable at each layer, and testing is part of
the design rather than an afterthought. Because the project is committed to
hexagonal architecture, the test strategy has two mandates:

1. **All the usual levels** — unit, module/plane, contract, integration,
   end-to-end, research/benchmark — exist and grow with every feature.
2. **Architecture tests are first-class.** A change that follows the feature
   spec but violates the architecture must fail the build. The architecture is
   executable, not a document that rots.

### 16.1 Test pyramid and levels

| Level | What is tested | How |
| --- | --- | --- |
| **Unit** | Primitives, events, effects, topology graph algebra, decision reducers, budget math, limit classification | Pure functions, no I/O; fast, isolated; one behavior per test. |
| **Module / plane** | One plane's behavior with faked collaborators | Execute a plane's handlers against in-memory projections and fake ports; assert emitted events and proposed primitives. |
| **Plugin contract** | Each topology/interaction/decision/evaluator/policy/health plugin against the plugin interface | A shared conformance suite every plugin must pass; plugins are pure effects, so each is testable in isolation. |
| **Adapter contract** | Session, evaluator, store, workspace, git ports | A reusable adapter conformance **kit** that every adapter (real and fake) runs; fake adapters (fake harness, fake evaluator, in-memory store, fake clock, fixture repo) make the core deterministic. |
| **Event schema** | Event and primitive schema compatibility | Golden files and schema validation; historical logs must still replay; a breaking event change requires a version bump. |
| **Replay / projection** | Projection rebuild determinism | Fold recorded `events.jsonl`; assert projections and tree refs match snapshots. |
| **Domain behavior** | Health verdicts, staleness, limits, git trees | Fake harness returns healthy/degraded/unhealthy/limit fixtures; fake clock drives idle/stall; fixture repo drives branch/merge/promote/replay. |
| **Integration** | Several planes cooperating through the bus | Re-implement `swarm-debate.sh` as a run config on fake adapters; assert the peer-review outcome end to end. |
| **End-to-end** | Full aim → result | A small real task with real harnesses: intake, mid-run topology switch, limit reroute, independent evaluation, human override, stored trace reused by a later run. |
| **Research/bench** | Policy and pairing comparisons | `swarm bench` A/B runs, RSI-enabled vs cold-start, counterfactual forks from identical states. |
| **Cross-platform** | Session lifecycle, isolation, packaging | CI matrix on Linux/macOS/Windows with the fake harness plus at least one real adapter. |

### 16.2 Architecture tests (guarding against drift)

This is the part that keeps hexagonal boundaries honest as features are added.
The architecture tests treat the dependency rules in §15 as executable
invariants and run on **every pull request and every commit**.

| Guard | Invariant enforced | Mechanism |
| --- | --- | --- |
| **Import-direction test** | `domain` imports nothing internal; `kernel → domain`; `planes → kernel, domain`; `plugins/adapters/learning → domain`; `clients → wire protocol only`; nothing imports the daemon's composition root | An import-linter / dependency-cruiser / `cargo-deny`-style rule set; illegal edges fail CI. Rules live in version control next to the code. |
| **No reverse dependency** | `domain` never imports `hc`, a DB driver, an HTTP client, or a UI toolkit | Forbidden-import list per layer; fail on match. |
| **Plane isolation** | No cross-plane direct calls; planes communicate only via commands and events | Ban imports between `planes/*/` siblings except through `domain`/`kernel` interfaces; assert at build time. |
| **Only-the-bus-mutates** | No component writes state or appends events outside the command bus | A runtime assertion/guard in the event-store adapter plus a test that all state changes arrive as events; a "mutation without command" invariant test. |
| **Plugin purity** | A plugin never mutates kernel/plane state; it only returns `Effects` | The plugin type exposes no write handle (compile-time); plus a test harness that rejects forbidden effects. |
| **Registry is source of truth** | CLI/MCP/TUI/help are generated from the registry, never hard-coded | A test asserts each surface exposes exactly the registry's primitives, and fails if a new primitive is not wired everywhere. |
| **Port completeness** | Every external dependency sits behind a port | A test asserts core modules import no concrete adapter; adapters are leaves. |
| **Event contract stability** | Events and primitives are versioned | Schema diff check; incompatible change without a version bump fails. |
| **Layering of tests** | Unit tests do not touch I/O; integration tests use fakes by default | CI tags and a lint that fails if a unit test opens a socket or subprocess. |

Concrete ways to implement the guards (pick per language, not all at once):

- **Import/dependency rules**: `import-linter` or `tach` for Python,
  `dependency-cruiser` for TS/JS, `cargo-deny`/custom CI script for Rust, or a
  small custom linter that reads the module graph. The whole rule set is one
  config file committed to the repo.
- **"Only the bus mutates"**: make the event store and projections constructible
  only through the bus (private constructors, no public `append`), and add a
  test that scans for forbidden direct writes.
- **Registry-driven surfaces**: snapshot the generated CLI/MCP/TUI schema and
  assert it equals the registry; adding a primitive without regenerating surfaces
  fails.
- **Fitness functions**: express the architecture as tests (dependency direction,
  no cycles, max fan-out of a plane, adapter leaf rule). These are the standard
  "fitness function" pattern; they catch drift even when unit tests pass.

### 16.3 The one-command gate

Every feature lands through a single, boring command that a contributor and CI run
identically:

```text
task check        # or: make check / npm run check / just check
```

It runs, in order and fails fast:

1. **format + lint**;
2. **unit, module, plugin-contract, adapter-contract, schema, replay** tests;
3. **architecture guards** (§16.2) — import direction, no reverse deps, plane
   isolation, registry/surface parity, no-bus-mutation, port completeness;
4. **integration** tests on fakes (including prototype-as-config);
5. optional **end-to-end** and **cross-platform** jobs in CI (nightly or on
   release branches, because they need real harnesses and multiple OSes).

A **pre-commit hook** runs format, lint, unit and the fast architecture guards
locally; CI re-runs the full gate so nothing is merged that a slow check would
have caught. A PR is not mergeable unless `task check` is green and every new
feature added at least: a unit test, a contract or integration test that
exercises it through the bus, and — if it crosses a boundary — a passing
architecture guard.

### 16.4 Rules that make this hold

- **Ports are the test seams.** With fake session/evaluator/store/clock/git
  adapters, the whole core runs deterministically in CI without live models.
- **New feature = new tests + green architecture gate.** The definition of done
  includes the tests above, not just working code.
- **The first milestone is a test.** Re-implement the prototype workflow as a run
  config. If the architecture cannot express it cleanly, fix the architecture
  before adding adaptivity.
- **Architecture tests are owned like code.** When a boundary legitimately
  changes, the rule file changes in the same PR — so drift is a visible,
  reviewed decision, never a silent accident.

---

## 17. First release: scope cut and roadmap

### 17.1 v1 scope cut

| Area | v1 | Later |
| --- | --- | --- |
| Clients | CLI + minimal TUI (objective, roster, phase, eval, budget, event feed, approvals), agent-side tool, operator agent | Rich panes, run browser UI, web |
| Harness drivers | Claude Code, Codex (via `hc`); then agy, OpenCode | pi, non-`hc` session backends |
| Topologies | isolated, star, mesh, blackboard | hierarchy, sparse, linear, hybrid |
| Interactions | independent exploration, deliberation, peer review, competition, adversarial review | delegation, negotiation, synthesis, emergent |
| Decisions | none, unanimity, majority, best-of-N, truth-wins, delegated | weighted, Pareto, argument-based, agentic sub-run |
| Evaluation | shell evaluator (tests/benchmarks), LLM judge, 2 diagnostics (convergence, stagnation) | human panels, independent swarms, more diagnostics |
| Health | preflight `health.check` (static + response probe) and runtime staleness detection with nudge/interrupt/restart | full recovery ladder, adaptive thresholds, health-aware pairing selection |
| Limits | classify `limit.*`, retry with backoff, reroute to an alternate declared pairing, context compaction | predictive quota modelling, learned reliability priors per pairing |
| Git trees | run root, per-candidate/per-agent worktrees, integration tree, `tree.*` primitives, `repo.bundle` capture | shallow/partial clones, dependency-cache sharing, sparse trees |
| Control | hybrid: rule table + agent proposals, approval modes, locks | supervisor-agent, learned policies |
| Learning | full event log, run registry, CSV/Parquet export, manual lesson notes fed to intake | automatic lesson extraction, policy optimization |

### 17.2 Milestones

| Milestone | Deliverable |
| --- | --- |
| **M1 — Core spine and v1 loop** | `swarm "aim"` runs end-to-end headless: hardens the aim, runs a multi-phase adaptive swarm across isolated/shared worktrees, verifies via a clean evaluator, logs to the event log and ledger. Includes registry, command bus, `hc` adapter, capability shim, first harness driver, intake planner, per-harness `health.check` preflight, basic staleness monitor, `limit.*` detection with retry/reroute fallback, deterministic evaluator, the prototype-as-config test, and the `task check` gate with the first architecture guards (§16). |
| **M2 — Cockpit and operator agent** | Full interactive TUI with steering, generated command palette, `hc attach` jump-in, reconnectable event stream, operator agent with primitive preview, approval gates. |
| **M3 — Full dimension matrix and diagnostics** | All topologies, interactions, decision protocols (including sub-swarm decisions), process diagnostics, replay scrubber, counterfactual fork. |
| **M4 — RSI and benchmark suite** | Distiller, prior and lesson retrieval with exploration floor, `swarm bench`, comparison pane, analysis exports. |
| **M5 — Web sibling and release** | Loopback/tunneled WebSocket server, HTML cockpit sibling, static `swarmharness.dev` hub with leaderboard/explorer, signed cross-platform release binaries. |

### 17.3 Prototype mapping

The existing `swarm-debate.sh` becomes a first-class run config; this is the
acceptance test for M1.

| `swarm-debate.sh` today | Becomes |
| --- | --- |
| Bash supervisor loop | Kernel scheduler plus a static control-policy plugin |
| `hc run/send/get/kill` | Session port → `hc` adapter |
| `bb` script and `board.md` | Agent-side `swarm` tool plus shared-state service |
| CLOCK messages | Scheduler ticks → interaction-protocol directives |
| "All four approve same revision" | `decision/unanimity` plugin over `candidate.approve` events |
| `runs/<id>/` folders | Run registry plus event log plus artifact store |
| Harness flags and agy trust hack | Harness drivers (launch and cleanup) |

---

## 18. Distribution, credentials, license and web

### 18.1 Cross-platform

| Concern | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Session substrate | `hc` daemon | `hc` launchd survival | `hc` + ConPTY / Job Object cleanup |
| Control transport | Unix socket | Unix socket | Named pipe |
| Workspace views | symlink | symlink | directory junction (no admin elevation) |
| Packaging | tarball, package manager, `curl \| sh` | signed universal binary, Homebrew tap | signed `.exe`, `winget` |

If the core is shipped as a single binary (a later packaging option), prefer a
self-contained build; if shipped as a Python package, provide a launcher and
document the `hc` prerequisite. In both cases the wire protocol keeps clients
decoupled.

### 18.2 Credentials

Swarm Harness does not hoard credentials. Because `hc` spawns terminals inside
the user's authenticated login environment, each harness uses its native keyring
or login session. Optional LLM-judge evaluators reuse standard provider
environment variables or a clean single-shot harness invocation. Harness trust
entries (for example Antigravity's trusted workspace) are managed by an
advisory-locked, reference-counted journal reconciled on every core startup, so a
crashed run never leaves dangling state.

### 18.3 License

**Apache-2.0** (or dual `MIT OR Apache-2.0`). It matches the free, unrestricted
use intent while providing an explicit patent grant and trademark clarity for
`swarmharness.dev`.

### 18.4 Web

- **Local runtime + loopback UI**: `swarm web` serves a static SPA that connects
  over WebSocket to the same primitive bus and subscription stream as the TUI.
- **Static hub**: `swarmharness.dev` hosts installers, documentation, and a
  public research leaderboard / trajectory explorer fed by exported run bundles.
  It hosts no user code or credentials.
- **Remote runs**: because `hc` already supports remote machines, a browser
  cockpit can connect to a user's runtime over an authenticated tunnel.

---

## 19. Tradeoffs and risks

- **Everything-through-the-bus adds indirection.** Accept it: it buys uniform
  control, audit and self-reconfiguration. Keep handlers thin.
- **Event sourcing costs schema discipline.** Version events early; keep
  projections rebuildable.
- **Self-modifying swarms are powerful and risky.** Enforce capabilities, budgets
  and approval gates in one place; record who authorized every change.
- **Harness heterogeneity is real.** Not every harness exposes usage, messaging or
  blocking states; capture a per-agent capability profile and degrade explicitly.
- **Workspace isolation is hard.** Prefer worktrees; treat filesystem-only
  enforcement as best-effort and record the achieved enforcement level.
- **Many git trees cost disk and merge effort.** A run may own a root, several
  candidate/agent trees and an integration tree. Expect build caches to
  multiply; share read-only dependency caches where safe, bound tree count, and
  make merges explicit primitives with recorded conflicts rather than silent
  filesystem copies.
- **Nested swarms can explode cost.** Budget must propagate into child runs and be
  enforced at the command bus.
- **Over-specification ages badly.** Keep harness flags, versions and platform
  quirks inside adapters so the domain outlives them.

---

## 20. Open questions (narrowed)

1. **Core language and packaging.** Default to a stack-neutral, Python-first core
   with a protocol-first API; decide whether a single-binary distribution (for
   example Rust) is worth the contributor cost.
2. **Agent-side tool form per harness.** MCP server versus CLI on `PATH`, chosen
   per harness from its capability descriptor.
3. **Default approval mode and timeouts.** Proposal: `supervised` with
   auto-approve after N seconds for non-destructive structural changes.
4. **Sandboxing depth for v1.** Proposal: record enforcement level and do not
   block v1 on OS sandboxes.
5. **Lesson format and selection.** Start with structured records
   (`scope`, `statement`, `evidence`, `confidence`) retrieved by task type and
   measured with A/B runs.
6. **What `hc` exposes** for tokens and cost per harness. Fill the capability
   descriptors; missing data degrades gracefully to `null`.
