# Swarm Harness architecture

**Use a modular monolith with hexagonal architecture (ports and adapters).** Run one local, headless Swarm Harness service that owns the outer loop. Keep execution, control, and evaluation as modules with explicit contracts. Put terminal clients and infrastructure such as `hc` and persistence behind adapters. Drive each run with a state machine that serializes changes within that run while agent turns and evaluations run concurrently. [Hexagonal Architecture, Alistair Cockburn](https://alistair.cockburn.us/hexagonal-architecture)

The first release takes a short aim from the CLI. A bootstrap agent in the swarm sharpens the aim, defines success and stopping criteria, and proposes the initial swarm configuration. The runtime validates and applies that proposal under the user's chosen approval mode and limits. The swarm can then steer itself, use independent evaluation, report a result, and leave a durable record that the next run can use. The terminal can detach while the run continues.

## Component architecture

```mermaid
flowchart TB
    User[Human] --> CLI[CLI or TUI]
    User --> Operator[Optional operator agent]
    CLI --> API
    Operator --> API
    Web[Future web client] -.-> API

    subgraph Core[Swarm Harness core service]
        API[Primitive registry and API]
        View[Filtered snapshots and event stream]
        Run[Run state machine and effect dispatch]
        subgraph Control[Control plane]
            Intent[Objective, approval and lifecycle]
            Policy[Adaptation and budget enforcement]
            Decide[Decision protocols]
        end
        subgraph Execution[Execution plane]
            Route[Topology router and scoped blackboard]
            Interact[Interaction protocols]
            Sessions[Agent and workspace lifecycle effects]
        end
        subgraph Evaluation[Evaluation plane]
            Jobs[Evaluation requests and evidence validation]
        end
        History[Run history and reusable lessons]
        API --> Run
        API --> View
        Run --> Intent
        Run --> Policy
        Run --> Decide
        Run --> Route
        Run --> Interact
        Run --> Sessions
        Run --> Jobs
        Run --> History
        Run --> StorePort[Run store port]
        StorePort --> View
        StorePort --> History
    end

    CLI <-->|Snapshots and events| View
    Sessions --> AgentPort[Agent session and isolation ports]
    AgentPort --> HC[hc session adapter]
    HC --> Agents[Individual harness sessions]
    AgentPort --> Workspace[Workspace and sandbox adapter]
    Agents -->|Scoped agent tools| API
    HC -->|Session observations| API
    Workspace -->|Isolation observations| API
    Jobs --> EvalPort[Evaluator port]
    EvalPort --> EvalWorker[Independent evaluator]
    EvalWorker -->|Structured result via adapter| API
    StorePort --> Data[(SQLite and immutable artifact files)]
```

Arrows show calls and data flow. The core defines the contracts. Adapters implement them, including the bridge from individual harnesses into the primitive API. The operator agent translates human language into primitive calls under delegated authority. The bootstrap agent is a run participant with permission to propose its objective and plan. Both roles use the same API as the CLI. Views and history are available through query primitives, filtered by caller.

| Module | Owns | Contract |
| --- | --- | --- |
| Control plane | Objective versions, approval mode, hard limits, lifecycle, decision and adaptation policy | Policies read scoped run state and propose typed primitives. A decision protocol records selection, synthesis, or deferral with its evidence and rationale. The runtime authorizes and commits each action. |
| Execution plane | Agent roster and session bindings, active topology, scoped messages and blackboard, workspace bindings, interaction protocol | Interaction policies coordinate turns and collaboration through primitives. Topology resolves who can send, receive, publish and read. The session port exposes launch, observe, deliver and stop, with capabilities such as interrupt, resume or usage reporting when supported. |
| Evaluation plane | Versioned evaluation requests, job state and evidence | Workers receive immutable inputs and return structured evidence. The core validates and records the result for use by decision and control policies. |
| Run history | Run queries, exports, replay and lessons | Reads committed records and artifact references through the store port. A later run receives selected lessons through an explicit primitive that records their source and adoption. |

`hc` provides detached terminal sessions for the individual harnesses. The prototype uses `run`, `get`, `send`, `read`, and `kill`. The installed `hc` 0.1.22 also exposes `events` and `connect`. Treat terminal status and output as observations, and use structured agent tool calls for swarm actions. Put each harness's model arguments, permission flags, and telemetry support in its adapter. Record requested and resolved launch settings for each session attempt, including unknown values. [Prototype](swarm-debate.sh) · [Herdc core](https://herdr.dev/core/)

## Primitive API and authority

Every plane receives typed primitives through the dispatcher. The registry defines the argument and result schemas, required permission, and handler for each primitive. CLI commands and agent tools share those definitions. A mutation carries a command ID, run ID where applicable, payload, and expected objective, plan, or phase revision when the action depends on it. The API authenticates the caller and supplies its identity and scopes. Command responses link to the resulting events or approval request. Retrying a command ID returns its recorded outcome.

| Scope | First-release primitives and semantics |
| --- | --- |
| Start and inspect | `create_run` takes an aim and optional limits or configuration overrides. `get_run`, `list_runs`, `get_blackboard`, and `watch_run` expose authorized state and history. |
| Define the run | `propose_plan` stores a versioned objective and configuration proposal. `apply_plan` activates a validated revision or queues it for approval. `resolve_approval` applies or rejects that exact pending revision. A human can submit a plan through the same primitives. |
| Coordinate | `send_message` and `post_finding` go through topology and visibility rules. `submit_candidate` registers an immutable artifact revision. `add_agent` and `remove_agent` change the roster. A phase-sensitive roster change is validated against the active topology. |
| Adapt | `apply_phase` updates topology, interaction, decision, and evaluation protocol as one versioned configuration. A request can change just one field. `request_evaluation` schedules a bounded job. `record_decision` records a decision protocol's outcome. |
| Finish and learn | `finish_run` requests successful completion with an accepted candidate and required evidence. `stop_run` ends the whole run and preserves partial results. `remove_agent` is the action for a single participant. `publish_lesson` and `use_lesson` record reusable findings and their adoption. |

The dispatcher also registers internal primitives such as `observe_session`, `evaluation_completed`, and `deadline_reached`. Only the corresponding service principals can call them. Terminal text, evaluator output and model suggestions become input to the core through these registered contracts. They carry no implicit authority to change the run.

Use two approval modes. In **delegated** mode the owner's grants let swarm actors apply ordinary plans and adaptations within the run's limits. In **review** mode configured decisions require explicit human approval. The owner can reject or supersede a pending proposal, revoke delegation, steer an active run, and stop it in either mode. A stop fences further work and initiates cancellation of active sessions and jobs. The runtime rechecks grants and relevant revisions before starting queued effects. The owner's hard caps apply to bootstrap, workers, and evaluation together. Reserve capacity before dispatch, reconcile observed usage, and stop admitting work when a cap or deadline is reached. Enforce wall time and concurrency locally. Report tokens and cost as measured, estimated, or unknown. A strict token or cost cap requires an execution path that can enforce it.

## From aim to result

```mermaid
sequenceDiagram
    actor H as Human via CLI
    participant R as Core primitive API and run loop
    participant B as Bootstrap agent
    participant S as Swarm agents and policies
    participant E as Independent evaluator
    participant D as Run store

    H->>R: create_run with a short aim
    R->>D: Record original aim, limits and bootstrap launch intent
    R->>B: Start bounded bootstrap session
    B->>R: propose_plan with objective, criteria and configuration
    R->>D: Record proposal and rationale
    B->>R: apply_plan for plan revision
    alt Human review required
        R->>D: Record pending approval
        R-->>H: Show proposal and proposed permissions
        H->>R: resolve_approval for plan revision
    end
    R->>D: Commit approved plan and initial phase
    loop Until an accepted result, stop or limit
        R->>S: Launch or steer agents under the current phase
        S->>R: Submit candidate and request evaluation
        R->>E: Evaluate immutable candidate and criteria revisions
        E->>R: evaluation_completed with evidence
        R->>D: Record result and provenance
        S->>R: Propose phase change or record decision and finish
        R->>D: Commit authorized transition with its trigger
    end
    R->>D: Record final outcome, artifact references and lessons
    R-->>H: Return result and run ID
```

The bootstrap agent starts under a bounded profile selected by the user or a local default. It records the refined objective, assumptions, constraints, measurable success criteria, proposed agent pairings, initial topology and protocols, evaluator inputs, and stopping conditions. Keep the original aim alongside all refinements. If required information is missing or a proposal needs wider authority, record the question and wait for input. A user who already knows the desired configuration can provide the plan directly.

Use run states `planning`, `awaiting_approval`, `running`, `finalizing`, and terminal outcomes `completed`, `stopped`, `budget_exhausted`, or `failed`. A running swarm can await a specific approval without blocking unrelated work. If the run's success criteria are unmet at a limit, return the best available candidate with its status and outstanding issues. Keep the run in `finalizing` while teardown is outstanding and record any unresolved cleanup in the final report.

## Enforcing an adaptive topology

Represent topology as a directed graph of agents and scoped channels, with explicit access rules for blackboard entries, artifacts, and run views. Generate isolated, star, hierarchy, mesh, sparse, linear, blackboard, and hybrid configurations from the same graph model. The runtime checks permissions on enqueue, delivery, and reads. Interaction protocols can also enforce rules such as whose turn it is and which submissions a phase accepts. These rules narrow what is allowed by the graph. In isolated phases agents can submit private candidates to the runtime and receive authorized task or evaluation information. Peer messages, peer artifacts, raw transcripts, and shared run views follow the active access rules.

Agents get separate writable workspaces where isolation is required. Restrict filesystem and network access to the selected sandbox profile and expose only scoped agent tool credentials. Keep direct access to other sessions, the `hc` control socket, the run database, and unscoped shared storage outside the agent sandbox. A working directory or a prompt is insufficient to enforce topology. Enable a topology only when its assigned adapters and sandbox can enforce the necessary boundaries on that platform. For collaboration, share explicitly scoped findings and artifact revisions, and merge candidate workspaces through a controlled integration step.

A phase switch is a single committed revision. Quiesce affected sessions and fence queued deliveries under the old revision before activating the new graph. Reauthorize pending work before delivery or cancel it. A switch may need fresh sessions if harnesses cannot safely reconfigure in place or if the new phase requires withholding context delivered earlier. Fresh sessions receive only the approved context. Preserve candidate provenance across restarts. Allow the previous phase to remain active while preparing a switch, and keep affected sessions paused if enforcement fails at cutover.

One possible run sequence illustrates the independent configuration axes. The policy chooses transitions based on observed evidence. Each transition can also come from a human primitive.

| Evidence or trigger | Topology | Interaction | Decision |
| --- | --- | --- | --- |
| Initial plan applied | Isolated | Independent exploration | Defer |
| Five proposals available | Mesh | Deliberation | Provisional synthesis |
| Process check flags premature convergence | Mesh | Adversarial review | Preserve competing hypotheses |
| Alternatives ready to build | Blackboard | Collaborative implementation | Defer |
| Candidate revisions ready for benchmarking | Isolated | Competition | Best-of-N using independent scores |
| Correctness evidence available | Mesh | Peer review | Truth wins based on verified criteria |
| Accepted candidate meets stopping criteria | — | Finalize the run | Record selection and deliver result |

## Evaluation and decisions

An evaluation request records its type (`artifact` or `process`), objective and criteria revision, evaluator ID and version, immutable candidate IDs or a bounded trace range, baseline if applicable, and time and resource limits. A result includes status, scores or checks, evidence references, uncertainty where applicable, unresolved issues, and any suggested follow-up. Run the first artifact evaluator as a separate test or benchmark worker on a clean candidate snapshot with checks controlled by the approved plan. A process evaluator can inspect a scoped trace to flag stagnation or convergence. Candidate authors submit evidence through the API. The evaluator's separate identity supplies the evidence the core accepts as an evaluation result.

Bind evidence to the exact candidate and criteria revisions. Store late results for history and check their applicability to the active plan before use. The decision protocol selects, combines, or preserves candidates and records its rationale. The control policy uses that decision alongside evaluation and budget state to continue, change phase, escalate, or request completion. A future agentic decision or evaluation can be a child run linked to its parent request, with a separately scoped budget and a result returned through the same contract.

## Durability, observation, and reuse

Start with SQLite for authoritative run state, ordered events, and pending effects, plus immutable files for transcripts and candidate artifacts referenced by digest. Commit each accepted change, its events, and any pending effects in one database transaction. Dispatch external work after commit. On restart, reconcile pending launches and jobs with stable session or job IDs before retrying. Record ambiguous deliveries and avoid blind resend where an adapter lacks deduplication. Use per-run event sequence numbers for clients. A snapshot includes its sequence number, and `watch_run` resumes after that number so a reconnected client can catch up. Process status, delivery acknowledgments, and high-volume transcript output have separate meanings and should appear as such in the CLI.

Retain the original and revised objective, initial and actual configurations, every accepted or rejected control action and its actor, protocol versions and transition triggers, evaluator inputs and outputs, decisions, resolved model and harness pairings, measured resource usage, final result, and linked artifacts. State and timeline replay use recorded events and references. Rerunning the experiment creates a new run with a recorded relationship to the original and can produce different outputs. Export run, phase, agent-attempt, and evaluation records together so comparisons can group by task type, protocol sequence, model, harness, or pairing, and hold other recorded settings fixed.

At finalization the swarm can publish structured lessons with a task tag, applicable conditions, supporting evidence, source run and phase, and any uncertainty. Bootstrap can query prior lessons from the current project's history and propose reusing them. Record selected lesson IDs and the plan choices they influenced, so experiments can compare runs with and without reuse. Keep the history store outside agent workspaces and apply the same visibility rules when supplying prior evidence.

## First release and extension points

Ship one local core service and a CLI that can start a run from an aim, show objective and agent status, stream progress, handle approvals, and issue direct steering primitives. Start with one validated harness integration behind `hc`. Add a second adapter only as needed to exercise a mixed-harness run. Use the topology graph from day one and ship a small protocol catalog that can exercise exploration, discussion or review, evaluation, and selection. Demonstrate a complete run with a mid-run topology change proposed by the swarm, an independent evaluation, a human override, and a stored trace that a later run can reuse.

The proposed first-release defaults are local single-owner deployment, SQLite and artifact files, and a simple CLI with a typed local request and event interface. The local transport and UI framework can be selected independently. Validate session lifecycle, structured tool access, workspace isolation, and budget capabilities for each supported OS and harness pairing. Codex, Claude Code, OpenCode, pi, and Antigravity CLI can all use the session boundary when their adapters meet it. Bring the command palette, richer terminal panes, and the web client in as clients of the same API.

Keep the single authoritative run writer when scaling. The evaluator is the first natural process split because it already consumes immutable requests and returns structured results. Session workers can later move to other machines behind the same port. History and comparison views can move to a separate read service fed by committed events. A protocol can be swapped through its versioned policy contract without moving any of those components. Keep wire formats and storage behind the adapters so a change in transport or deployment leaves the core run semantics intact.

## Project sources

- [Project brief and Albert's first-release decisions](swarm-harness-project.md#first-release-and-runtime-ownership)
- [Original architecture and research notes](init_description.md)
- [Interface and instrumentation notes](notes_on_implementation.md)
