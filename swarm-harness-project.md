# Swarm Harness project brief

Swarm Harness will let a user give a group of agents an objective, observe and steer their work, and carry lessons from one run into the next. Coding-agent harnesses typically run a loop for one primary agent and already offer some subagent and swarm features. This project adds an outer loop for the whole swarm and gives users direct control over how agents communicate, collaborate, reach decisions, request evaluation, and change course through a common set of swarm primitives.

The first interface is a CLI or terminal workflow familiar to coding-agent users. A later HTML interface would extend the standalone product to the website. The intended distribution is through GitHub and the owner's website at `swarmharness.dev`, with support for Linux, Windows, and macOS and free use without monetization.

The terminal serves the human launching and steering runs. A small operator agent should be able to use the same primitives programmatically, and the swarm should be able to inspect its own state. During a run, the human and the swarm should be able to see the objective, participating agents, current swarm state, and latest evaluation of progress. Researchers should be able to compare runs to learn which sequences of swarm behavior and which combinations of model and individual harness work for different tasks.

## Agents and harnesses

An **agent** is a named instance of an LLM paired with an **individual harness**. The model supplies reasoning. Its harness runs the local agent loop, manages the session, and provides access to tools and a working directory according to the launch settings. A launch specifies the harness, model, supported options such as reasoning effort and permissions, name, working directory, and starting prompt. Agents can share a pairing and prompt template while keeping separate names and sessions. Roles are optional and can emerge during the run.

The **swarm harness** coordinates the outer loop, including agent lifecycles, current protocols, budget, state, and feedback from evaluation. The project is intended to support many agents, models, and individual harnesses. The notes name Codex, Claude Code, OpenCode, pi, and Antigravity CLI (`agy`) as initial integration candidates.

## Five dimensions of a swarm

| Dimension | Responsibility | Examples |
| --- | --- | --- |
| **Topology** | Defines which communication paths are available to each agent. | Singleton, isolated agents, star, hierarchy, fully connected (mesh), sparse network, linear, blackboard-mediated, hybrid. |
| **Interaction protocol** | Governs how agents use those communication paths to work together. | Independent exploration, delegation, deliberation, peer review, competition, blackboard collaboration, negotiation, adversarial reasoning, synthesis, emergent coordination. |
| **Decision protocol** | Selects, combines, or preserves candidate answers. | Majority or weighted voting, unanimity, truth wins, best-of-N, delegated authority, argument-based selection, synthesis, Pareto selection, satisficing, external arbitration, or no decision (keep competing hypotheses open). |
| **Evaluation protocol** | Supplies independent evidence about the artifact or the collective process. | Tests and benchmarks, deterministic checks, LLM judges, independent swarms, humans, external data. |
| **Swarm control policy** | Uses run state, constraints, and feedback to determine what happens next. | CONTINUE, SWITCH_INTERACTION, SWITCH_DECISION, RECONFIGURE (topology), EXPAND or REDUCE (agents), EVALUATE, REOPEN (a hypothesis), FORK, TERMINATE (accept the result and finish), ESCALATE (to a human). |

A fully connected swarm of five agents could first work independently, then deliberate, then switch to adversarial peer review on the same communication graph. Once candidates exist, a decision protocol could count votes deterministically, run an agentic synthesis workflow, or let peers establish how they will decide. A complex decision could use a separate swarm with its own protocols, evaluation criteria, and stopping conditions.

The proposed evaluation service gives the swarm an independent source of evidence about its work. A request can carry candidates, supporting evidence, and execution traces without requiring the swarm to know how the evaluator works. A structured result can report candidate scores, confidence, constraint checks, unresolved issues, support for a minority hypothesis, information gaps, and a suggested follow-up. The decision protocol uses this evidence to select or combine candidates. The control policy uses it to choose actions such as requesting another check or revisiting a hypothesis.

**Artifact evaluation** asks whether the result meets the objective and constraints. **Collective process evaluation** asks whether the swarm is working effectively. It could flag premature convergence, groupthink, lost information, excessive communication, or stagnation so the control policy can adapt.

## Proposed architecture and control

| Plane | Proposed responsibilities |
| --- | --- |
| **Execution** | Agents, communication topology, interaction protocols, and shared state such as a blackboard and candidate hypotheses. |
| **Control** | Decision protocols, adaptation policy, lifecycle, termination, and resource management. |
| **Evaluation** | Independent evaluators, metrics, benchmarks, and process diagnostics. |

Observability, event history, and reproducibility span the planes. Topology can be reconfigured during a run. Decision protocols are pluggable and may execute in the execution plane under control-plane governance. The run needs a recorded objective, state, and budget. The swarm sends candidates and evidence to the evaluation service, whose results feed back into the outer loop. The system needs a place for the operator agent, logs, and reuse of lessons across runs.

Control can be static (a fixed user configuration), deterministic adaptive (rules in the harness), centralized agentic (a supervisor agent), decentralized agentic (the swarm itself), or hybrid. A hybrid design would let agents propose actions while the runtime enforces hard constraints and records authorized changes. For example, an agent could request an independent evaluation, reopen a dismissed hypothesis, or ask for a specialist.

Consider a swarm improving the performance of a Python application. It might follow this sequence in response to what it learns during the run.

| Topology | Interaction | Decision | Observation or next control action |
| --- | --- | --- | --- |
| Isolated agents | Independent exploration | Defer | Five proposals are ready for discussion. |
| Mesh | Deliberation | Provisional synthesis | Alternatives surface. |
| Mesh | Adversarial review | Preserve competing hypotheses | Premature convergence calls for a challenge. |
| Blackboard | Collaborative implementation | Defer | Candidates are ready to test. |
| Isolated agents | Competition | Best-of-N | Use external benchmarks to rank candidates. |
| Mesh | Peer review | Truth wins | Accept an independently verified result and terminate. |

The sequence can emerge from runtime observations and evaluation results without a consensus vote. The research objective is to optimize the sequence of collective behavior used to solve the task. Experiments compare policies for how swarms organize, evaluate progress, adapt, and decide when to finish.

## Current prototype

The prototype is a Bash supervisor for one peer-editing workflow. It uses `hc`, the Herdc core CLI, to launch four named, detached sessions. By default it pairs Claude Code with `claude-opus-5-5` at effort `max`, Codex with `gpt-6.2-sol` at `xhigh`, Antigravity CLI with `gemini-4-neon-high`, and OpenCode with `openrouter/~deepseek/deepseek-flash-latest`. Environment variables override each model and the Claude Code and Codex effort levels. The peers receive the same prompt template with their own names, work in the same directory, and interact through a file-backed blackboard. The `bb` helper locks updates and keeps posts, successive drafts, and revision-specific approvals. The launch uses harness-specific permissive or auto-approval flags. The script can temporarily add the directory to Antigravity CLI's trusted workspaces and removes that entry on cleanup if it added it. [Prototype script](swarm-debate.sh) · [Herdc core](https://herdr.dev/core/)

The supervisor checks session status, sends CLOCK messages to available peers for new revisions and periodic reminders, and cleans up the terminal sessions on exit. The current review loop publishes after all four peers approve the same current revision and fails on a detected departure without current approval. The older three-peer sketch in `init_description.md` describes menu sign-off and a timed wrap-up.

The prototype has a fixed blackboard-mediated peer-review workflow with unanimity as the decision rule. The peers assess the brief and `bb` checks basic draft structure and revision numbers. The review records successive drafts and approvals. A general control API, event stream, independent evaluation, records of resolved agent launch settings, replay, and cross-run learning are proposed capabilities.

## Proposed interface and instrumentation

The initial note names Herdc core as the basic tool for individual agents, and the prototype uses it for terminal sessions. The interface note proposes putting the swarm runtime in Herdc core. The proposed control API and structured event stream would let a terminal UI, a future web UI, and programmatic clients observe the same runtime and invoke the same controls. The terminal UI could hold a local view of the current state while the runtime owns authoritative state and continues through a UI disconnect. Which runtime component owns the API and state remains open.

The proposed shared primitive registry would describe each action once and expose it through CLI commands, a terminal command palette, and programmatic calls. Example actions include status, spawn, reconfigure topology, switch interaction or decision protocol, evaluate, fork, and terminate.

The terminal interface could show the objective, agent roster and status, topology and interaction phase, current evaluation and unresolved issues, and budget counters for elapsed time, token use, cost, and active agents. Proposed companion views include blackboard findings and messages with provenance, streaming agent output and runtime events, and run history with comparisons and replay.

The interface notes sketch a progression from manual monitoring and steering to richer observation, operator-agent access, research views, and a web client. Ratatui, Textual, and AppCUI are framework candidates. The notes cite gRPC as a reference and suggest WebSocket, SSE, or a local socket for events and MCP or a local socket for operator access. The stack, ordering, and first-release scope remain open.

## Run history and learning

Saving run data so later swarms can build on earlier work is a project requirement. The stored data should support comparisons of behavior sequences and model/harness pairings by task. Capture the objective and task type, agent pairings and launch settings, initial configuration, actual protocol changes and their triggers, decision and evaluation evidence, resource use, and final outcome. Where a harness supports it, vary the model while holding other settings fixed. Group comparisons by model, harness, or both, and retain enough configuration detail to interpret differences between runs.

The proposed run browser would filter and compare past runs, replay their event and decision traces, and export data for analysis. Traces, decision logs, and extracted lessons are candidate inputs to what the notes call recursive self-improvement. How later swarms use these inputs, and how the project measures improvement, remain open.

## Open questions

### First release and runtime ownership

- **First version.** Where should the swarm runtime live? The initial note places the outer loop in the swarm harness and uses `hc` for terminal sessions. The interface note places the runtime entirely in Herdc core. Establish what `hc` already exposes, then decide who owns the outer loop, durable state, control API, and evaluation integration. Alberts answer: outer loop / runtime must be maintained in swarm harness core application (i guess its a kinda server, and this is what we are building); `hc` is just to run individual agent. so when in terminal / cli i launch / spawn the swarm, our core application that we are building will run it. so this is how i originally envisioned the core application: | Plane | Components |
|---|---|
| **Execution plane** | Agents, topology, communication, shared state, interaction protocols |
| **Control plane** | Decision protocols, adaptation policies, lifecycle, termination, resource management |
| **Evaluation plane** | External evaluators, metrics, benchmarks, process diagnostics |

- **First version.** What is the smallest useful terminal release? Decide which agent integrations and configurable swarm dimensions it needs and which mix of conversational input, direct commands, and multi-pane views it should offer. Identify the minimum capabilities for steering, adaptation, independent evaluation, and history capture. Alberts answer: a user spawns a swarm with minimal description of the aim. the swarm enriches / hardens the aim, propose configuration for it (topology, coordination, evaluation etc), runs it, comes back with effect and loggs everything.

- **First version.** How will operators specify, confirm, and save the objective, constraints, budget, and success criteria? Decide what is needed to evaluate progress and determine when to stop.  Alberts answer: a part of the swarm must have this functionality to acknowledge, adjust and harden the objective and propose evaluation method and termination. however, a user should also be able to do it with primitives. so there are these primitives for doing it and either a user specifies it or a swarm specificies it with or without human in the loop.

- **First version.** Should the small operator agent translate user requests into primitives, supervise the swarm directly, or serve both roles? Decide which actions it may take on its own and when to introduce it. Alberts answer: translate into primitives. primitives must be the only input for execution, control and evaluation planes.


- **First version.** Who can request or authorize changes, including stopping, spawning agents, or changing communication paths? Decide what the runtime enforces for permissions, resource limits, and failed or stalled agents. Alberts answer: both the swarm and a user. but of course the user - if wants - may have the last word.


- **First version.** Which communication boundaries, such as isolation, a hierarchy, or a sparse communication graph, should the runtime enforce, and which may rely on agent instructions? Decide how concurrent agents share or isolate working directories when implementing competing candidates. Alberts answer: all of them! the whole idea is that the runtime enforces first setup and then the swarm decides in due course how to change it, so that following emergen path is possible:

| Phase | Topology | Interaction | Decision | Control trigger |
|---|---|---|---|---|
| 1 | Isolated agents | Independent exploration | None | Five proposals produced |
| 2 | Mesh | Deliberation | Provisional synthesis | Alternatives identified |
| 3 | Mesh | Adversarial review | Preserve competing hypotheses | Premature convergence detected |
| 4 | Blackboard | Collaborative implementation | None | Candidates implemented |
| 5 | Isolated agents | Competition | Best-of-N | External benchmarks completed |
| 6 | Mesh | Peer review | Truth wins | Correctness verified |
| 7 | — | — | Accept winning solution | Terminate |

in the above example the swarm must be able to enforce it on itself.



### Interfaces and integration

- **First version if the control API ships.** Which primitives, state snapshots, and events do the first clients need? Choose how clients issue commands, subscribe to state changes, and recover their view on reconnect. Clarify the scope of each primitive, including whether `/terminate` ends a single session or a whole run and how an initial `/spawn` relates to adding agents mid-run.
- **First version.** What launch settings, session information, and mid-run controls can each supported individual harness provide, such as delivering new instructions, detecting idle or blocked state, and reporting token use and cost? Decide how to record settings and compare pairings when options such as reasoning effort are harness-specific, and whether a protocol switch can reach a running session as a message, as the prototype's CLOCK messages do, or needs a restart.
- **Before committing to the terminal stack.** What do distribution and session management require on Linux, Windows, and macOS, and how many concurrent agents must one machine support? Test those requirements against the terminal substrate, UI frameworks, and packaging options.

### Evaluation, replay, and learning

- **First version for evidence capture.** What is the minimum run record and evaluator contract? Specify which candidate evidence, outcomes, protocol transitions, justifications, and metrics must be retained for later comparisons, and which evaluators and what degree of independence the first tasks require.
- **Research.** Which benchmarks, task categories, and process diagnostics will support comparisons of policies and model/harness pairings? Establish how to detect premature convergence or stagnation, and what to hold fixed to interpret a difference.
- **Research.** What should replay reconstruct from recorded events, and what would require rerunning the agents? Decide which parts of a run need provenance or additional state to be interpretable afterward.
- **Research.** What form should reusable lessons take, how should future runs select and apply them, and how will experiments establish whether reuse improves outcomes?

### Distribution

- **Before public release.** What license expresses the free-to-use intent, and how will users supply credentials for any external model or harness services?
- **Before the web version.** Where will the HTML client and swarm runtime run? Decide what the site hosts, how the client connects to the runtime, and which component manages provider credentials.

## Sources

- [init_description.md](init_description.md)
- [notes_on_implementation.md](notes_on_implementation.md)
