# swarm harness

## General objective

I want to build a harness for agentic swarms. Something that will allow to spawn agents for a particular target and they would in an adaptive way fulfill their mission and save learnings for the future.

While currently mainstream harnesses are built around main loop for main agent, which can do lots of things in the loop course and has termination possibilities, this will be a loop for a swarm operating around an aim.

At the beginning i want a CLI / terminal interface, which will allow me to very easily throw swarms at aims. but in the next steps of the project i want it to evolve into:
* a cli (first) and html (second) software that i will be able to put on github and my website and will be a standalone product, working on linux, windows and mac. I don't want monetization, it will be free to use in any way
* a base for research in which i will conduct experiments on what swarm configurations are best for what types of tasks

I want it in the CLI, so that operating it will be just like operating codex, or claude code or agy or opencode. However, because of the complexity there has to be a place for small agent operator, who will be able to controll the swarm through primitives. while of course a user should be able to use primitives himself.

At every moment - while being in a loop - both a user, and a swarm itself, can see its state, current evaluation of accessing the aim, agents and so on.

Swarm learns, i.e. allows for recursive self improvement, so that every next iteration builds on top of previous iterations.




## Context

I know there are lots of similar solutions, and current main harnesses implement sub agentic, swarm capabilities, but i want something that will allow for full control by serving basing grammar for swarm manipulation


## Tools

### Agent

I define an agent as a named instance of an **LLM paired with an individual harness**. The LLM supplies the reasoning. The individual harness (Claude Code, Codex, or Antigravity CLI, for example) runs the agent's local loop, manages its session, and gives it access to tools and a working directory according to its launch settings.

To spawn an agent, I choose the harness, the model it runs, and any harness-specific options such as reasoning effort and permissions. I give the instance a name, a working directory, and a starting prompt that tells it where to find the task and how to participate. Multiple agents can use the same model and harness, each with its own name and session. A role is optional. In a peer swarm, every agent can start with the same instructions and work on the same task.

In my old sketches the three peer agents are configured like this:

| Agent | Individual harness | Default LLM | Reasoning effort |
|---|---|---|---|
| `ada` | Claude Code (`claude`) | `claude-opus-5-5` | `max` |
| `bo` | Codex (`codex`) | `gpt-6.2-sol` | `xhigh` |
| `di` | Antigravity CLI (`agy`) | `gemini-4-neon-high` | — |

The script launches each pairing through `hc` in its own named terminal session. All three get the same prompt template with their own name, work in the same directory, and use the same blackboard. The swarm harness operates the outer loop. In the debate script, it starts and checks the sessions, sends clock messages, and ends the run when the live agents sign off on the same menu, the wrap-up window expires, or all agents exit. Each individual harness runs its own agent loop inside that session.

For experiments, I want to record the harness, model, and launch settings for each agent. This lets me compare complete pairings and, where a harness supports it, vary the model while holding the rest of the configuration fixed.

### Herdc core
https://herdr.dev/core/ is the basic tool for individual agents

### website
hey, i bought domain: swarmharness.dev

## Dimensions of a swarm


| Dimension | Fundamental question | Responsibility |
|---|---|---|
| **Topology** | Who can communicate with whom? | Communication structure |
| **Interaction protocol** | How do agents collaborate? | Collective behavior |
| **Decision protocol** | How do we select or construct a collective answer? | Decision-making |
| **Evaluation protocol** | How good is the current result? | Independent verification |
| **Swarm control policy** | Should we continue, change strategy, or stop? | Execution control |


### Topology

Topology is essentially a communication graph. It defines what communication is possible, not necessarily what happens.

| Topology | Structure |
|---|---|
| Singleton | One agent |
| Star | Central agent connected to others |
| Hierarchical | Tree of agents |
| Fully connected | Everyone can communicate with everyone |
| Sparse network | Agents have selected communication partners |
| Linear | Agents connected sequentially |
| Blackboard-mediated | Agents interact through shared state |
| Hybrid | Multiple communication structures |

### Interactions

The interaction protocol defines the rules under which agents use the topology.

| Interaction protocol | Behavior |
|---|---|
| Independent exploration | Agents develop solutions without influencing one another |
| Delegation | Agents assign tasks to other agents |
| Deliberation | Agents exchange and critically assess arguments |
| Peer review | Agents review each other's work |
| Competition | Agents independently develop competing solutions |
| Blackboard collaboration | Agents incrementally contribute to shared knowledge |
| Negotiation | Agents reconcile conflicting proposals or preferences |
| Adversarial reasoning | Agents actively challenge hypotheses |
| Synthesis | Agents combine partial solutions |
| Emergent coordination | Agents dynamically establish roles and collaboration patterns |

The same topology can support multiple interaction protocols without changing its structure.

For example, a fully connected swarm of five agents could first work independently, then debate, then switch to adversarial peer review. The underlying communication graph remains unchanged.

### Decision protocol

Neither topology nor necessarily a workflow.
An interaction protocol governs how agents produce, exchange, and transform information.

A decision protocol governs how that information becomes a collective decision.

Imagine five agents have produced five solutions. What happens next?
| Decision protocol | Selection mechanism |
|---|---|
| Majority voting | Select the most supported solution |
| Unanimity | Require universal agreement |
| Weighted voting | Weight agents by demonstrated competence |
| Truth wins | Accept any independently verified correct solution |
| Best-of-N | Select the highest-scoring candidate |
| Delegated authority | A designated agent decides |
| Argument-based selection | Select the strongest supported argument |
| Synthesis | Construct a new solution from existing proposals |
| Pareto selection | Preserve multiple non-dominated alternatives |
| Satisficing | Accept the first solution meeting requirements |
| External arbitration | Delegate selection to an independent authority |
| No decision | Preserve competing hypotheses and continue exploring |

Is a decision protocol a standalone workflow?
It can be, but it doesn't have to be.

I see three possible implementations:
| Implementation | Example |
|---|---|
| Deterministic function | Count votes and return the majority answer |
| Agentic workflow | Spawn agents to examine competing arguments and synthesize a decision |
| Emergent process | Agents collectively determine how they want to reach a decision |

The decision protocol should therefore be an abstraction rather than a particular implementation pattern.

It could have its own topology, interaction protocol, agents, evaluation criteria and termination conditions.

This introduces an interesting possibility: a swarm can instantiate another swarm specifically to resolve a decision-making problem.

### Evaluation protocol

The entity producing the solution should not be the sole authority evaluating it.

The swarm should be able to request an evaluation service without necessarily knowing how that evaluation is implemented.

Swarm
  │
  ├── Candidate solutions
  ├── Evidence
  ├── Execution traces
  └── Evaluation request
           │
           ▼
    External Evaluation Engine
           │
           ├── Deterministic evaluators
           ├── Tests and benchmarks
           ├── LLM judges
           ├── Independent agent swarms
           ├── Human evaluators
           └── External data sources
           │
           ▼
    Structured evaluation result

The evaluation engine could return more than a score:

{
  "scores": {"A": 0.81, "B": 0.92},
  "confidence": 0.85,
  "constraints_satisfied": true,
  "unresolved_issues": [],
  "minority_hypothesis_supported": true,
  "information_gaps": ["Concurrency testing"],
  "recommended_action": "additional_verification"
}

The important distinction is that evaluation provides evidence; the decision protocol determines what to do with that evidence.

I would also distinguish two evaluation categories:
| Evaluation category | Purpose |
|---|---|
| Artifact evaluation | Is the produced code, research, design or answer good? |
| Collective process evaluation | Is the swarm itself operating effectively? |

The second one is particularly interesting because it enables dynamic adaptation based on detected groupthink, premature convergence, information loss, excessive communication or agent stagnation.

### Swarm control policy


Its responsibilities would include:

| Control action | Meaning |
|---|---|
| CONTINUE | Continue the current interaction |
| SWITCH_INTERACTION | Change how agents collaborate |
| SWITCH_DECISION | Change how solutions are selected |
| RECONFIGURE | Change topology |
| EXPAND | Spawn additional agents |
| REDUCE | Remove redundant agents |
| EVALUATE | Invoke an external evaluator |
| REOPEN | Reconsider a discarded hypothesis |
| FORK | Explore alternative strategies in parallel |
| TERMINATE | Accept the result and finish |
| ESCALATE | Request human intervention |

Termination becomes a subset of runtime control.

This is where the adaptive intelligence of the harness could reside.


## architecture

                    USER OBJECTIVE
                          │
                          ▼
┌──────────────────────────────────────────────┐
│               SWARM HARNESS                  │
│                                              │
│          State · Budget · Observability      │
│                                              │
│              SWARM CONTROL POLICY            │◄──────┐
│                          │                   │       │
│                          ▼                   │       │
│  ┌────────────────────────────────────────┐  │       │
│  │                 SWARM                  │  │       │
│  │                                        │  │       │
│  │  Topology                              │  │       │
│  │  Interaction protocol                  │  │       │
│  │  Decision protocol                     │  │       │
│  │                                        │  │       │
│  │  Agents · Blackboard · Hypotheses      │  │       │
│  └────────────────────────────────────────┘  │       │
│                          │                   │       │
└──────────────────────────┼───────────────────┘       │
                           ▼                           │
              EXTERNAL EVALUATION ENGINE               │
                           │                           │
                           └──── Evaluation results ───┘


The above diagram lacks: 
* understanding and saving user's objective,
* small agent helping users operate the harness
* storage of logs
* mechanism for RSI


## An example of dynamic swarm execution
Imagine a swarm tasked with improving the performance of a Python application.

| Phase | Topology | Interaction | Decision | Control trigger |
|---|---|---|---|---|
| 1 | Isolated agents | Independent exploration | None | Five proposals produced |
| 2 | Mesh | Deliberation | Provisional synthesis | Alternatives identified |
| 3 | Mesh | Adversarial review | Preserve competing hypotheses | Premature convergence detected |
| 4 | Blackboard | Collaborative implementation | None | Candidates implemented |
| 5 | Isolated agents | Competition | Best-of-N | External benchmarks completed |
| 6 | Mesh | Peer review | Truth wins | Correctness verified |
| 7 | — | — | Accept winning solution | Terminate |


There is no requirement for consensus anywhere in this workflow.

More importantly, this sequence need not be predefined. It could emerge from runtime observations and evaluation results.


## Who controls the swarm?

the locus of control can have various fors:
| Control model | Who selects and changes protocols? |
|---|---|
| Static | User-defined configuration |
| Deterministic adaptive | Rules implemented in the harness |
| Centralized agentic | A supervisor agent |
| Decentralized agentic | The swarm itself |
| Hybrid | Swarm proposes changes; harness enforces constraints |


In hybrid The harness supplies capabilities and enforces hard constraints. The swarm decides how to use those capabilities.

For example, any agent could propose changing the interaction protocol, requesting external evaluation, reopening a hypothesis, or spawning a specialist. The harness executes authorized changes and records them.

## What should the harness actually implement?

I would organize the abstractions into three architectural planes.

| Plane | Components |
|---|---|
| **Execution plane** | Agents, topology, communication, shared state, interaction protocols |
| **Control plane** | Decision protocols, adaptation policies, lifecycle, termination, resource management |
| **Evaluation plane** | External evaluators, metrics, benchmarks, process diagnostics |

And across all three: observability, event history and reproducibility.

This is my proposed architectural decomposition, rather than an established industry standard. In particular, decision protocols can execute within the execution plane while remaining governed by the control plane.

The fundamental design principles would be:
- Topology is reconfigurable infrastructure.
- Interaction is collective behavior.
- Decision-making is a pluggable capability.
- Evaluation is an independent service.
- Control is an adaptive outer loop.
- Roles are optional and potentially emergent.
What I particularly like about this architecture is that it moves beyond the idea of finding the optimal static topology for a problem.


The actual object of optimization becomes the sequence of collective intelligence mechanisms applied throughout problem-solving.

You would no longer be comparing just swarm A against swarm B. You would be comparing different policies for how swarms think, organize, evaluate themselves, adapt, and decide when they are finished.


## RSI

one thing is that i want to store data from runs, so that next generations of swarms would be able to learn from previous ones, let me repeat: i must have this: The actual object of optimization becomes the sequence of collective intelligence mechanisms applied throughout problem-solving.

what is important i want also to be able to extract information on which llm models and harnessess are good for what.

## other notes
Of course there must be possibility to spin lots of agents, add new harnessess (codex, claude code, opencode, pi, agy for starters) and lots of llms. and storing data in such a way that we will be able to evaluate runs grouped by either or and harnessess and models.