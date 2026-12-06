# Swarm Harness: target architecture

Status: proposal (2026-12-06). Builds on [swarm-harness-project.md](swarm-harness-project.md) and the answers to its *First release and runtime ownership* questions. It also draws on [init_description.md](init_description.md), [notes_on_implementation.md](notes_on_implementation.md) and the prototype [swarm-debate.sh](swarm-debate.sh).

---

## 1. Decisions this architecture rests on

These come from your answers. Everything below follows from them.

| # | Decision | Consequence for the architecture |
|---|---|---|
| D1 | The outer loop and runtime live in the **Swarm Harness core**: a long-running local server/daemon. `hc` only runs individual agent sessions. | The core owns run state, the control API, the event log and evaluation integration. `hc` sits behind an adapter and could be swapped out. |
| D2 | **Primitives are the only input** to the execution, control and evaluation planes. | Every client (CLI, TUI, web, operator agent) and every swarm agent sends primitives through one command bus. No component mutates state any other way. |
| D3 | The operator agent **translates** user requests into primitives. It does not supervise the swarm. | The operator agent is a client like the others. It has no privileged backdoor. |
| D4 | **The swarm and the user** can both request changes. The user can have the last word. | One authority guard checks every primitive against who issued it, the run's approval mode, any user locks, and budget. |
| D5 | **The runtime enforces every communication boundary**, and the swarm can change them later through primitives. | Agents never talk to each other directly. All messages and shared-state access go through a router that checks the current topology. Workspaces are isolated or shared per run configuration. |
| D6 | **v1 flow:** the user gives a short aim. The swarm hardens it, proposes a configuration (topology, interaction, decision, evaluation, termination), runs it, reports back and logs everything. | Objective intake and configuration proposal are part of the run, done by agents through the same primitives (`objective.*`, `config.propose`), with optional human sign-off. |

---

## 2. Recommended architectural pattern

**An event-sourced microkernel with ports and adapters (hexagonal), driven by a command bus.**

That combines four well-known patterns, each solving one of the project's needs:

| Pattern | What it gives Swarm Harness |
|---|---|
| **Microkernel (plugin architecture)** | A small, stable kernel: run lifecycle, command bus, event log, authority guard, scheduler. All *swarm dimensions* (topologies, interaction protocols, decision protocols, evaluators, control policies) are **plugins** loaded from a registry. New protocols ship without touching the kernel, which is the research workflow. |
| **Hexagonal (ports and adapters)** | The kernel and planes depend only on **ports** (interfaces). Concrete tech (hc, Claude Code, Codex, SQLite, git worktrees, Ratatui, MCP, WebSocket) lives in **adapters**. This is the decoupling you asked for: any element can be replaced or moved out of process later. |
| **Command bus with CQRS-lite** | *Commands* (primitives) go in and are validated, authorized and applied. *Queries* (state snapshots and subscriptions) come out of read-side projections. The primitive registry is the single schema for the CLI, the TUI palette, MCP tools and the agent-side tool. |
| **Event sourcing** | The append-only **run event log is the source of truth**. Current state, the TUI view, replay, run comparison, the research dataset and lesson extraction are all *projections* of it. Reproducibility and cross-run learning come from this instead of being added later. |

Why not alternatives:

- **Plain layered or monolithic MVC.** The protocols would become entangled with the loop, so swapping topology or decision logic would mean editing the core.
- **Microservices from day one.** Too much operational weight for a local CLI product on three OSes. Ports keep the *option* of splitting out the evaluation plane or the store as services later, which is the main expected seam.
- **Actor framework as the main pattern.** Useful *inside* the execution plane (one actor or task per agent session), but it does not give you the audit, replay and authority story by itself.

### Design rules (enforced by structure, not convention)

1. **Only the command bus mutates state.** It appends events, and projections update from events.
2. **Plugins are reactive and side-effect-free toward the kernel.** A plugin receives events plus a read-only state view and returns *effects*: agent messages, or **proposed primitives**. It never changes topology, agents or budget directly. For example, an interaction protocol that wants a vote emits `decision.request`, and the bus decides whether that is allowed.
3. **Planes talk through the bus and events, never by calling each other's internals.**
4. **Agents are clients too.** A swarm agent changes the swarm only by calling the agent-side tool (`swarm …` CLI or MCP), which sends primitives tagged with that agent's identity.
5. **Everything has provenance.** Every event records `actor` (user | operator | agent:<name> | policy:<plugin> | system), `cause` (the triggering event id) and `run_id`/`phase_id`.

---

## 3. System context

```mermaid
flowchart LR
    user([Human user])
    opr([Operator agent<br/>NL → primitives])
    res([Researcher])

    subgraph SH["Swarm Harness"]
        core[["Swarm Harness Core<br/>(daemon: runtime + outer loop)"]]
    end

    hc[["hc / Herdc core<br/>terminal sessions"]]
    harn["Individual harnesses<br/>Claude Code · Codex · OpenCode · pi · agy"]
    llm[("LLM providers")]
    evx["External evaluation sources<br/>tests · benchmarks · data · human judges"]
    fs[("Project repo /<br/>working directories")]

    user -- "CLI / TUI (later web)" --> core
    opr -- "primitives via MCP / socket" --> core
    res -- "run browser, exports" --> core
    core -- "spawn · send · status · kill" --> hc
    hc --> harn
    harn --> llm
    harn -- "swarm tool: primitives,<br/>messages, blackboard" --> core
    harn <--> fs
    core -- "evaluation requests" --> evx
    core <--> fs
```

Note the loop: individual harnesses are started *by* the core through `hc`, and the agents inside them talk *back* to the core through the agent-side `swarm` tool. That return path is how the runtime enforces topology (D5) and how the swarm controls itself (D4).

---

## 4. Container and component view (the main diagram)

```mermaid
flowchart TB
    %% ---------------- CLIENTS ----------------
    subgraph CLIENTS["Clients (driving adapters)"]
        cli["CLI<br/>swarm run / status / ..."]
        tui["TUI cockpit<br/>panes + command palette"]
        web["Web client<br/>(later)"]
        op["Operator agent<br/>NL → primitives"]
        atool["Agent-side tool<br/>swarm CLI / MCP<br/>(inside each agent session)"]
    end

    %% ---------------- GATEWAY ----------------
    subgraph GW["Control API gateway"]
        api["Transport adapters<br/>local socket JSON-RPC · MCP · WS/SSE"]
        reg["Primitive registry<br/>(schemas, docs, permissions)"]
        sub["Subscriptions<br/>snapshot + event offset"]
    end

    %% ---------------- KERNEL ----------------
    subgraph KERNEL["Run kernel (microkernel)"]
        bus{{"Command bus<br/>validate → authorize → apply"}}
        auth["Authority guard<br/>actor rights · approval mode ·<br/>user locks · budget"]
        log[("Run event log<br/>append-only, source of truth")]
        proj["Projections<br/>run state · roster · topology ·<br/>budget · candidates"]
        sched["Scheduler / outer loop<br/>event dispatch, timers, ticks"]
        plug["Plugin registry<br/>topologies · interactions ·<br/>decisions · evaluators · policies"]
    end

    %% ---------------- PLANES ----------------
    subgraph EXEC["Execution plane"]
        agm["Agent manager<br/>lifecycle, health, idle/blocked"]
        topo["Topology service<br/>communication graph"]
        router["Message router<br/>enforces topology"]
        ip["Interaction protocol engine<br/>(active plugin)"]
        bb["Shared state<br/>blackboard · hypotheses · candidates"]
        ws["Workspace manager<br/>shared dir / git worktrees"]
    end

    subgraph CTRL["Control plane"]
        obj["Objective manager<br/>aim · constraints · criteria · budget"]
        cp["Control policy engine<br/>rules + agentic proposals"]
        dp["Decision protocol engine<br/>(active plugin; may spawn sub-run)"]
        res["Resource governor<br/>tokens · cost · time · agent count"]
        term["Lifecycle / termination"]
    end

    subgraph EVAL["Evaluation plane"]
        egw["Evaluation gateway<br/>request → structured result"]
        art["Artifact evaluators<br/>tests · benchmarks · checks · LLM judge"]
        proc["Process diagnostics<br/>convergence · groupthink ·<br/>stagnation · chatter"]
        hum["Human / independent-swarm<br/>evaluators"]
    end

    subgraph LEARN["Learning and history"]
        runs[("Run registry<br/>configs, pairings, outcomes")]
        arts[("Artifact store<br/>drafts, patches, traces")]
        ana["Analytics<br/>compare runs · model × harness"]
        lex["Lesson extractor"]
        kb[("Lesson / prior store")]
    end

    %% ---------------- DRIVEN ADAPTERS ----------------
    subgraph ADP["Driven adapters (ports → tech)"]
        sess["Session port → hc adapter"]
        hdrv["Harness drivers<br/>claude · codex · opencode · pi · agy"]
        store["Storage port → SQLite + files"]
        vcs["Workspace port → git worktree / dirs"]
        evad["Evaluator port → shell, HTTP, LLM API"]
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

### What each block owns

**Clients** (all equal; none privileged)
- **CLI**: one-shot commands (`swarm run "aim"`, `swarm status`, `swarm send …`). Also used inside scripts.
- **TUI cockpit**: panes for objective, roster, topology/phase, evaluation, budget, blackboard and messages, event feed, plus a palette generated from the primitive registry. Stateless: it rebuilds its view from snapshot plus events after a reconnect.
- **Operator agent**: a small LLM with the primitive registry as its tool schema. It translates intent ("make them argue harder about the caching idea") into primitives (`interaction.switch adversarial_review`, `hypothesis.reopen h7`). Per D3 it cannot do anything a user couldn't.
- **Agent-side tool**: the `swarm` command or MCP server available inside every agent session. It replaces the prototype's `bb` script. Each call carries the agent's identity token, so the authority guard and the topology router know who is speaking.

**Control API gateway**
- Transport adapters: a local socket with JSON-RPC as the core protocol. MCP is a thin mapping over the registry, and WS/SSE serves the web later.
- **Primitive registry**: one definition per primitive (name, params schema, description, category, default permission per actor class). The CLI parser, TUI palette, MCP tool list, help text and agent-side tool are *generated* from it.
- Subscriptions: `subscribe(run_id, from_offset)` returns a snapshot plus a live event stream.

**Run kernel**
- **Command bus**: the single entry point. The pipeline is parse → validate against the registry → authorize → apply (emit events) → reply.
- **Authority guard**: implements D4 (see §7).
- **Event log**: append-only, per run, ordered. Runs can nest (sub-run for a decision, fork), and children link to their parent.
- **Projections**: materialized views for fast queries and for plugins' read-only state.
- **Scheduler**: dispatches events to subscribed plane components and plugins, owns timers (the prototype's periodic CLOCK reminders become scheduler ticks), and runs the outer loop.
- **Plugin registry**: discovers and versions dimension plugins. Each run records exact plugin versions for reproducibility.

**Execution plane**
- **Agent manager**: spawns and kills agents through the Session port, tracks `working / idle / blocked / exited`, detects stalls, and reports usage (tokens and cost where the harness exposes them).
- **Topology service**: holds the current communication graph (nodes = agents plus shared resources such as the blackboard; edges = allowed channels).
- **Message router**: every agent→agent or agent→blackboard message goes through it and is checked against the topology. Allowed messages are delivered into the target session (`hc send`) and logged. Denied messages are rejected with a reason.
- **Interaction protocol engine**: runs the active interaction plugin, which turns events into directives such as "round 2 of deliberation: each agent reply to two peers" and declares when a phase's exit condition is met.
- **Shared state**: blackboard posts, hypotheses (open / dismissed / reopened), candidates (with revisions and approvals), all with provenance.
- **Workspace manager**: shared directory, per-agent git worktree, or a copy-on-write sandbox, chosen by run configuration and changeable through `workspace.*` primitives (for example, isolated worktrees during a *competition* phase).

**Control plane**
- **Objective manager**: the objective record (aim → hardened objective, constraints, success criteria, budget, termination conditions), with versions and approvals. Proposals can come from the intake agents or from the user.
- **Control policy engine**: listens to events, evaluation results and diagnostics, and emits *proposed* control primitives (`interaction.switch`, `topology.reconfigure`, `agents.expand`, `run.terminate`, …). It combines deterministic rules with agent proposals (the hybrid model).
- **Decision protocol engine**: runs the active decision plugin. It is deterministic (vote counting), agentic (synthesizer agents), or recursive (it spawns a **sub-run** with its own config and budget slice).
- **Resource governor**: budget accounting and hard limits. It can veto or downgrade primitives and raise `budget.warning` / `budget.exhausted`.
- **Lifecycle / termination**: run state machine (§6), clean shutdown, final report.

**Evaluation plane**
- **Evaluation gateway**: takes an `EvaluationRequest` (candidates, evidence, traces, criteria) and returns an `EvaluationResult` (scores, confidence, constraint checks, unresolved issues, minority support, information gaps, recommended action). The swarm never needs to know which evaluator ran.
- **Artifact evaluators**: shell commands (tests, benchmarks, linters), LLM judges (an *independent* model or harness from the producers by default), external data.
- **Process diagnostics**: compute metrics over the event log, such as candidate diversity, agreement velocity, message volume per agent, revision churn and time since progress. They emit `diagnostic.*` events like `premature_convergence_suspected`.
- **Human / independent-swarm evaluators**: a human review request goes to the user's clients, and an independent swarm is just a sub-run.

**Learning and history**
- **Run registry**: one row per run with objective, task type, agents (harness, model, resolved launch settings), plugin versions, phase sequence, outcome and usage.
- **Artifact store**: drafts, patches, outputs and transcripts referenced by events (blobs stay outside the log).
- **Analytics**: comparisons grouped by task type × policy sequence × model × harness. Exports go to Parquet/CSV.
- **Lesson extractor and prior store**: offline or post-run jobs that turn traces into reusable lessons. Examples: "for perf tasks, isolated exploration → adversarial review beat direct deliberation in 4/5 runs", or "codex+gpt-6.2-sol strongest at implementation phases". Objective intake and the control policy read these as **priors**. This is the RSI loop.

**Driven adapters**
- **Session port → hc adapter**: maps to `hc run --bg --name --cwd`, `hc send`, `hc get --json`, `hc read`, `hc kill`. Another backend (tmux, direct PTY, harness SDKs, containers) is another adapter.
- **Harness drivers**: per harness, they build the launch command (model, effort, permission flags, trust setup such as the agy trusted-workspace step), install the agent-side tool, and publish a **capability descriptor** (see §8).
- **Storage port**: SQLite (event log, projections, registry) plus a file tree for blobs. It could later move to Postgres or a remote store.
- **Workspace port**: plain directories or git worktrees.
- **Evaluator port**: shell, HTTP, LLM API.

---

## 5. The three planes and the outer loop

The planes don't call each other. They meet at the bus and the event log:

```mermaid
flowchart LR
    subgraph E["Execution plane"]
        e1["agents act, talk via router,<br/>write blackboard / candidates"]
    end
    subgraph C["Control plane"]
        c1["control policy · decision ·<br/>budget · termination"]
    end
    subgraph V["Evaluation plane"]
        v1["artifact eval ·<br/>process diagnostics"]
    end
    BUS{{"Command bus<br/>+ authority guard"}}
    LOG[("Event log")]

    E -- "events: message.sent,<br/>candidate.published, agent.idle" --> LOG
    LOG -- "triggers" --> C
    LOG -- "traces" --> V
    V -- "evaluation.completed,<br/>diagnostic.raised" --> LOG
    C -- "proposed primitives" --> BUS
    E -- "agent primitives<br/>(via swarm tool)" --> BUS
    U(["user / operator"]) -- "primitives" --> BUS
    BUS -- "accepted → events" --> LOG
    LOG -- "phase / topology /<br/>protocol changes" --> E
```

**One outer-loop iteration**, which is event-driven rather than fixed-interval:

1. Something happens: an agent publishes a candidate, an evaluation completes, a diagnostic fires, a timer ticks, or the user issues a command.
2. The event is appended. Projections update, and the scheduler notifies subscribers.
3. The active **interaction protocol** decides whether its phase is still running (send next directives) or its exit condition is met (`phase.exit_condition_met`).
4. The **control policy** looks at state, evaluation and diagnostics, and agent proposals arrive through the swarm tool. It emits a proposed control primitive: `CONTINUE` (no-op), `SWITCH_INTERACTION`, `RECONFIGURE`, `EVALUATE`, `TERMINATE`, …
5. The **bus** authorizes the proposal (§7). If it is accepted, it becomes events that reconfigure the execution plane. If approval is required, it waits for the user.
6. Repeat until `run.terminated`.

---

## 6. Run lifecycle (v1 flow, D6)

```mermaid
stateDiagram-v2
    [*] --> Draft: run.create(aim)
    Draft --> Intake: intake swarm spawned
    Intake --> AwaitingApproval: objective.propose + config.propose
    AwaitingApproval --> Intake: user edits / rejects
    AwaitingApproval --> Running: objective.approve + config.approve<br/>(or auto in autonomous mode)
    Intake --> Running: autonomous mode
    state Running {
        [*] --> Phase
        Phase --> Phase: interaction.switch / topology.reconfigure /<br/>decision.switch (new phase)
        Phase --> Evaluating: evaluation.request
        Evaluating --> Phase: evaluation.completed
        Phase --> Deciding: decision.request
        Deciding --> Phase: decision.completed
    }
    Running --> Paused: run.pause / escalate
    Paused --> Running: run.resume
    Running --> Finalizing: run.terminate (accepted)
    Running --> Finalizing: budget.exhausted / hard limit
    Finalizing --> Completed: report + run record written
    Completed --> [*]
    Completed --> LessonExtraction: async
    LessonExtraction --> [*]
```

**Intake phase.** This is a regular phase using a built-in *intake* configuration: by default, one or two agents in a star with the user as hub. They read the aim, the repo context and relevant **priors from the lesson store**, then issue:

- `objective.propose` (hardened aim, constraints, success criteria, budget, termination conditions)
- `config.propose` (initial agents and pairings, topology, interaction, decision, evaluation plan, control policy and approval mode)

The user then approves, edits through the same primitives, or has set `approval_mode=autonomous` in advance. Objective and config are versioned records, so later changes (`objective.amend`) are visible and attributable.

**Phases.** A *phase* is the tuple `(topology, interaction protocol, decision protocol, evaluation plan)` active between two control transitions. Your 7-phase Python-performance example is exactly a sequence of phases, and the event log records it as `phase.started` / `phase.ended {trigger}` events. That sequence is **the object of optimization** in the research dataset.

---

## 7. Primitives and authority

### 7.1 Primitive pipeline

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
    participant U as User clients

    A->>G: topology.reconfigure {graph: mesh} (actor=agent:bo)
    G->>R: resolve + validate schema
    R-->>G: ok
    G->>B: Command(actor, run, payload, cause)
    B->>Q: authorize(command, state)
    alt allowed directly
        Q-->>B: allow
        B->>L: append topology.reconfigured
        L-->>P: update state, notify agents/TUI
        B-->>A: accepted (event id)
    else needs user approval
        Q-->>B: pending
        B->>L: append primitive.pending_approval
        L-->>U: approval prompt in TUI/CLI
        U->>G: approval.grant {id}
        G->>B: Command(actor=user, approval.grant)
        B->>L: append approval.granted + topology.reconfigured
        B-->>A: accepted
    else denied (lock / budget / rights)
        Q-->>B: deny(reason)
        B->>L: append primitive.rejected
        B-->>A: rejected(reason)
    end
```

Rejected and pending primitives are logged too. Research needs to see what the swarm *wanted* to do, not only what happened.

### 7.2 Primitive catalogue (initial)

Names are `noun.verb`. The control-policy actions from the brief map 1:1 onto primitives.

| Group | Primitives | Policy action |
|---|---|---|
| Run | `run.create`, `run.pause`, `run.resume`, `run.terminate`, `run.fork`, `run.status` | TERMINATE, FORK |
| Objective | `objective.propose`, `objective.amend`, `objective.approve`, `objective.show` | — |
| Config | `config.propose`, `config.approve`, `config.show` | — |
| Agents | `agent.spawn`, `agent.kill`, `agent.restart`, `agents.expand`, `agents.reduce`, `agent.send` (instruct one) | EXPAND, REDUCE |
| Topology | `topology.reconfigure`, `topology.show` | RECONFIGURE |
| Interaction | `interaction.switch`, `interaction.show` | SWITCH_INTERACTION |
| Decision | `decision.switch`, `decision.request`, `decision.result` | SWITCH_DECISION |
| Evaluation | `evaluation.request`, `evaluation.show` | EVALUATE |
| Shared state | `message.send` (router-checked), `blackboard.post`, `blackboard.read`, `candidate.publish`, `candidate.approve`, `candidate.object`, `hypothesis.add`, `hypothesis.dismiss`, `hypothesis.reopen` | REOPEN |
| Workspace | `workspace.isolate`, `workspace.share`, `workspace.merge` | — |
| Human | `escalate`, `approval.grant`, `approval.deny`, `lock.set`, `lock.clear` | ESCALATE |
| Budget | `budget.set`, `budget.show` | — |

CONTINUE has no primitive: it is the absence of a control primitive. Scope is explicit. `agent.kill` ends one session, while `run.terminate` ends the run and all its sessions. The initial spawn is part of `config.approve`, and later additions are `agent.spawn` / `agents.expand`.

### 7.3 Authority model (D4: both can act, user can have last word)

Every primitive is checked against three things:

1. **Actor class rights** (default table in the registry, overridable per run):

   | Actor | Default |
   |---|---|
   | `user` | everything |
   | `operator` | everything the user delegated (default: same as user, but logged as operator) |
   | `agent:*` | shared-state primitives, `evaluation.request`, `decision.request`, `escalate`; **structural** primitives (`topology.*`, `interaction.switch`, `agents.*`, `run.terminate`, `objective.amend`) need policy approval per mode |
   | `policy:*` | structural primitives per mode |

2. **Approval mode** (set at intake, changeable by the user):
   - `autonomous`: swarm and policy structural changes apply immediately. The user can veto or revert.
   - `supervised` (default): structural changes need `approval.grant`, with optional auto-approve after a timeout.
   - `manual`: only the user changes structure, and the swarm can only propose.

3. **Locks and hard limits**: the user can `lock.set topology` or `lock.set objective`, and those dimensions become immutable for non-user actors. Budget and resource limits from the governor are always enforced, for all actors including the user (the user can raise the budget explicitly).

"Last word" works like this: user primitives win any conflict, a user `approval.deny` cancels a pending swarm proposal, and any swarm-applied change in autonomous mode can be reverted with a user primitive. Every case is logged.

### 7.4 Failed and stalled agents

The agent manager emits `agent.blocked`, `agent.stalled` (no progress for N minutes), and `agent.exited {code}`. The control policy decides what to do (restart, replace with another pairing, reduce, escalate). The kernel never silently "fixes" things, because policy owns the decision and the log records it.

---

## 8. Enforcement of communication boundaries (D5)

The runtime enforces boundaries at three layers. Be honest about the third.

| Layer | Mechanism | Strength |
|---|---|---|
| **Messaging** | Agents have no direct channel to each other. `message.send`, `blackboard.*` and `candidate.*` go through the router, which checks the topology graph. Delivery into a session is done by the core (`hc send`). | Strong |
| **Workspaces** | The workspace manager gives each agent its own dir or git worktree when the topology says *isolated*, or a shared dir for *blackboard / collaborative* phases. The blackboard itself lives in core storage, not in a file agents can edit. | Strong for honest agents; leaky if agents have unrestricted filesystem access |
| **Filesystem and OS** | Harness permission flags (restrict to cwd), optional sandbox adapters (containers, bubblewrap, macOS sandbox-exec, Windows AppContainer) behind the Session port. | Depends on harness and OS. Treat it as defense in depth for v1 and record the enforcement level per run, so research data notes it. |

**Topology changes reach running sessions** as router-delivered system messages. These are typed, unlike the prototype's CLOCK, for example: `PHASE 3: adversarial_review; you may message: ada, di; your task: …`. Where a harness can't absorb a change mid-session (for example, a permission change), the driver's capability descriptor says `requires_restart`, and the agent manager restarts the session with a resume prompt.

### Harness capability descriptor (published by each driver)

```yaml
harness: codex
models: [gpt-6.2-sol, ...]
options: {effort: [low, medium, high, xhigh]}
supports:
  deliver_message_midrun: true      # via hc send
  idle_detection: hc_status         # or: output_heuristic | none
  token_usage: session_log          # or: none
  cost_reporting: false
  permission_change_midrun: requires_restart
  mcp_tools: true                   # agent-side tool as MCP, else CLI on PATH
```

The run record stores the **resolved** launch settings (concrete flags, model ids, efforts) for every agent. That lets you compare pairings even when options are harness-specific.

---

## 9. Plugin contracts (where the research happens)

All dimension plugins share one shape, which keeps them decoupled from the kernel:

```text
Plugin
  id, version, kind            # topology | interaction | decision | evaluator | control_policy | diagnostic
  config_schema                # validated at config.approve / *.switch
  on_activate(ctx, config)  -> Effects
  on_event(ctx, event)      -> Effects
  on_deactivate(ctx)        -> Effects

ctx     = read-only state view (projections) + run/phase ids + clock
Effects = [ AgentDirective(to, text) | ProposedPrimitive(cmd) | Emit(event) | Done(result) ]
```

Kinds and their specific results:

| Kind | Examples | Typical effects |
|---|---|---|
| **Topology** | singleton, isolated, star, hierarchy, mesh, sparse, linear, blackboard, hybrid | Produces a graph only (pure function `config → graph`). |
| **Interaction** | independent exploration, delegation, deliberation, peer review, competition, blackboard collaboration, negotiation, adversarial, synthesis, emergent | Directives to agents. `Emit(phase.exit_condition_met)`. May propose `decision.request` or `evaluation.request`. |
| **Decision** | majority, weighted, unanimity, truth-wins, best-of-N, delegated, argument-based, synthesis, Pareto, satisficing, external arbitration, none | `Done(DecisionResult{selected, preserved, rationale})`. Agentic variants propose `run.fork` with `purpose=decision` (a sub-run). |
| **Evaluator** | shell-command, benchmark, LLM-judge, human, independent-swarm | `Done(EvaluationResult)` |
| **Diagnostic** | convergence, groupthink, stagnation, chatter, information loss | `Emit(diagnostic.raised{kind, severity, evidence})` |
| **Control policy** | static script, rule-based adaptive, supervisor-agent, swarm-vote, hybrid | `ProposedPrimitive(...)` only |

Because plugins only return effects, the same plugin can run in-process (v1), as a subprocess (plugins in any language), or remotely. That is the main decoupling seam.

**Control policy variants map onto your "who controls" table.** *Static* replays a fixed phase script. *Deterministic adaptive* runs a rule table (trigger → primitive). *Centralized agentic* gives a supervisor agent the swarm tool. *Decentralized* lets agents' structural proposals pass via policy. *Hybrid* (the v1 default) combines a rule engine with agent proposals under the authority guard.

---

## 10. Data model (run record = research dataset)

```mermaid
erDiagram
    RUN ||--o{ RUN : "parent_of (fork / sub-run)"
    RUN ||--|{ EVENT : logs
    RUN ||--|{ OBJECTIVE_VERSION : has
    RUN ||--|{ CONFIG_VERSION : has
    RUN ||--|{ AGENT : uses
    RUN ||--|{ PHASE : "sequence of"
    RUN ||--o{ CANDIDATE : produces
    RUN ||--o{ EVALUATION : requests
    RUN ||--o{ DECISION : makes
    RUN ||--|| OUTCOME : ends_with
    AGENT }o--|| PAIRING : "harness × model × settings"
    PHASE }o--|| TOPOLOGY_SPEC : uses
    PHASE }o--|| PROTOCOL_SPEC : "interaction, decision"
    CANDIDATE ||--o{ EVALUATION : evaluated_in
    DECISION }o--o{ CANDIDATE : selects
    LESSON }o--o{ RUN : "derived_from"

    RUN { id run_id string task_type string status ts started ts ended string enforcement_level }
    EVENT { int offset string type string actor string cause json payload ts at }
    PHASE { int index string trigger ts started ts ended }
    PAIRING { string harness string model json resolved_settings string harness_version }
    AGENT { string name string role_emergent string workspace }
    EVALUATION { string evaluator json result float confidence }
    OUTCOME { bool success json metrics float cost int tokens int wall_seconds }
    LESSON { string scope string statement json evidence float confidence }
```

This directly supports the brief's comparisons:
- **Sequence of collective behavior:** `PHASE` rows ordered by index, with the `trigger` that ended each one.
- **Model × harness by task:** `AGENT → PAIRING` joined with per-phase contribution metrics and `OUTCOME`, grouped by `RUN.task_type`.
- **Replay:** fold `EVENT` from offset 0. Projections are reconstructible, while agent *reasoning* is not (you would rerun agents for that). Transcripts are kept in the artifact store for inspection.

---

## 11. Module and dependency layout

The arrows are the only allowed import directions. Enforce them with an import-linter or package boundaries in CI.

```mermaid
flowchart BT
    domain["domain<br/>(primitives, events, entities,<br/>Effects, plugin + port interfaces)"]
    kernel["kernel<br/>(bus, authority, event log API,<br/>projections, scheduler, plugin registry)"]
    planes["planes<br/>execution · control · evaluation"]
    plugins["plugins/*<br/>topologies · interactions · decisions ·<br/>evaluators · diagnostics · policies"]
    learning["learning<br/>(registry, analytics, lessons)"]
    adapters["adapters/*<br/>hc · harness drivers · sqlite ·<br/>git · llm-judge · shell"]
    api["api<br/>(registry → JSON-RPC, MCP, WS)"]
    clients["clients/*<br/>cli · tui · web · operator · agent-tool"]
    daemon["daemon / composition root<br/>(wires adapters into ports)"]

    kernel --> domain
    planes --> kernel
    planes --> domain
    plugins --> domain
    learning --> domain
    adapters --> domain
    api --> kernel
    daemon --> api & planes & plugins & adapters & learning
    clients -. "network protocol only" .-> api
```

- `domain` depends on nothing. It holds the vocabulary of the whole system.
- **Plugins depend only on `domain`**, so they can live in separate packages or repos.
- **Clients depend only on the wire protocol** (plus a generated SDK). The TUI can be written in a different language from the core (for example Ratatui against a Python core) with no coupling.
- Only the `daemon` composition root knows concrete adapters.

Suggested repo layout:

```text
swarm_harness/
  core/
    domain/          # primitives.py, events.py, effects.py, ports.py, plugin.py
    kernel/          # bus.py, authority.py, eventlog.py, projections/, scheduler.py
    planes/
      execution/     # agent_manager, topology, router, interaction_engine, shared_state, workspace
      control/       # objective, control_policy, decision_engine, resources, lifecycle
      evaluation/    # gateway, diagnostics
    learning/        # run_registry, analytics, lessons
    api/             # registry export, jsonrpc, mcp, ws
    daemon/          # composition root, config, plugin discovery
  plugins/
    topology/  interaction/  decision/  evaluator/  diagnostic/  policy/
  adapters/
    session_hc/  harness_claude/  harness_codex/  harness_opencode/  harness_pi/  harness_agy/
    storage_sqlite/  workspace_git/  evaluator_shell/  evaluator_llm/
  clients/
    cli/  tui/  agent_tool/  operator/
  primitives.yaml    # the single registry source (generates CLI/MCP/TUI/docs)
```

---

## 12. Deployment views

**v1 (local, single machine):**

```mermaid
flowchart LR
    subgraph M["User machine (Linux / macOS / Windows)"]
        d["swarm daemon<br/>(core + planes + plugins)"]
        db[("~/.swarm/<br/>sqlite + blobs")]
        t1["swarm CLI / TUI"]
        o["operator agent"]
        subgraph HC["hc sessions"]
            a1["ada: claude"]
            a2["bo: codex"]
            a3["di: agy"]
            a4["ev: opencode"]
        end
        repo[("project dir +<br/>worktrees")]
    end
    t1 & o -- "local socket" --> d
    d --> db
    d -- "hc run/send/get/kill" --> HC
    HC -- "swarm tool → local socket" --> d
    HC <--> repo
```

`swarm run "aim"` auto-starts the daemon if needed. The daemon survives TUI disconnects, which is the "runtime continues through UI disconnect" requirement.

**Later:** the same daemon exposes WS/SSE for the web client, and the Storage and Evaluator ports can point to remote services. One option is a hosted run browser on swarmharness.dev, fed from exported run records. Swarms stay local unless a remote Session adapter is added. Nothing in the kernel changes.

---

## 13. How the brief's gaps are covered

The original ASCII sketch lacked four things. Here is where each now lives:

| Missing in the original sketch | Where it lives now |
|---|---|
| Understanding and saving the user's objective | Objective manager plus the intake phase. Versioned `OBJECTIVE_VERSION` records come from `objective.*` primitives. |
| Small agent helping users operate the harness | Operator agent: a client that uses the generated primitive tool schema. |
| Storage of logs | Event log (source of truth) plus the artifact store and run registry, behind the Storage port. |
| Mechanism for RSI | Learning module: analytics → lesson extractor → prior store, read by intake (config proposals) and the control policy. Each step is a projection of the event log. |

### Prototype → architecture mapping

| `swarm-debate.sh` today | Becomes |
|---|---|
| Bash supervisor loop | Kernel scheduler plus control policy (*static* policy plugin reproduces it) |
| `hc run/send/get/kill` | Session port → hc adapter |
| `bb` script and `board.md` | Agent-side `swarm` tool plus the shared-state service (blackboard, candidates, approvals) |
| CLOCK messages | Scheduler ticks → interaction protocol directives |
| "All four approve same revision" | `decision/unanimity` plugin over `candidate.approve` events |
| `runs/<id>/` folders | Run registry plus event log plus artifact store |
| Harness flags and agy trust hack | Harness drivers (launch and cleanup) |

A good first milestone: **re-implement `swarm-debate.sh` as a run config** (static policy, blackboard topology, peer-review interaction, unanimity decision) on the new core. If the architecture can't express the prototype cleanly, fix the architecture before adding adaptivity.

---

## 14. v1 scope cut (smallest useful release, per D6)

| Area | v1 | Later |
|---|---|---|
| Clients | CLI + minimal TUI (objective, roster, phase, eval, budget, event feed, approvals), agent-side tool, operator agent via MCP | Rich panes, run browser UI, web |
| Harness drivers | Claude Code, Codex (via hc). Then agy, OpenCode | pi, others; non-hc session backends |
| Topologies | isolated, star, mesh, blackboard | hierarchy, sparse, linear, hybrid |
| Interactions | independent exploration, deliberation, peer review, competition, adversarial review | delegation, negotiation, synthesis, emergent |
| Decisions | none, unanimity, majority, best-of-N, truth-wins, delegated | weighted, Pareto, argument-based, agentic sub-run |
| Evaluation | shell-command evaluator (tests/benchmarks), LLM judge (independent pairing), 2 diagnostics (convergence, stagnation) | human panels, independent swarms, more diagnostics |
| Control | hybrid: rule table + agent proposals, approval modes, locks | supervisor-agent, learned policies |
| Learning | full event log, run registry, CSV/Parquet export, manual lesson notes fed to intake | automatic lesson extraction, policy optimization |

---

## 15. Still open (narrowed by this architecture)

1. **Core language.** The architecture is stack-neutral because clients use the wire protocol. Python favors research iteration and plugin authoring, while Rust or Go favor single-binary distribution. A pragmatic path is a Python core plus a protocol-first API, with a Rust TUI later if wanted.
2. **Agent-side tool form per harness.** Decide between MCP server and CLI on PATH, from each driver's capability descriptor.
3. **Default approval mode and timeouts.** Proposal: `supervised` with auto-approve after N seconds for non-destructive structural changes.
4. **Sandboxing depth for v1.** Proposal: record the enforcement level and don't block v1 on OS sandboxes.
5. **Lesson format and selection.** Start with structured notes (`scope`, `statement`, `evidence`, `confidence`) retrieved by task type, and measure whether priors improve outcomes using A/B runs with and without them.
6. **What `hc` exposes for tokens and cost per harness.** This fills the capability descriptors. Missing data degrades gracefully to `null` in the run record.
