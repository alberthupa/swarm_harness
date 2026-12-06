Your project description makes the interface problem much sharper: you are not building a chat window. You are building a **multi-pane terminal cockpit** for observing and steering a complex, stateful, adaptive system—while keeping the actual swarm runtime entirely in Herdc core. The interface must serve three distinct operators simultaneously: you (the human), a “small agent operator” (programmatic control via primitives), and the swarm itself (for self-observation and RSI).

Here is an interface-layer proposal shaped around that reality, using patterns from existing projects where they fit.

### 🏛️ Architectural Principle: TUI as a Client, Never the Core

The single most important interface decision is to treat the terminal UI as a **stateless client** that connects to Herdc core over a control protocol. This is the pattern used by Tandem, where the Rust engine is headless and “the UI is just a client”, and by Coven, which exposes a gateway with gRPC streaming and multiple frontends (TUI, HTTP API, Matrix).

This separation gives you three things directly relevant to your roadmap:
*   **The TUI and the future HTML interface become siblings**, both consuming the same event stream and control API. You do not rewrite the interface logic for the web.
*   **The “small agent operator” can use the same primitives** as the human, either through the TUI’s command surface or by calling the control API directly. The interface is not the only path to control.
*   **The UI can crash or disconnect without killing the swarm.** Herdc core remains the durable substrate.

### 🧱 Recommended Framework: Rust with Ratatui (Primary), Textual (Rapid Prototyping)

Given your cross-platform requirement and the need for a single, distributable binary, **Rust + Ratatui** is the strongest foundation for the eventual product. It is the stack behind several purpose-built agent dashboards: `claude-swarm-monitor` uses Ratatui for a TUI with swim lanes per agent and live status streamed from session files, and Selfware exposes a Ratatui TUI with split panes, a status bar, and a command palette, including swarm-specific state and rendering functions. **AppCUI** is another Rust option if you want more built-in widgets (buttons, menus, tree views, list views) out of the box, with explicit Windows/Linux/macOS support.

If you want to **iterate quickly on the interface logic before committing to Rust**, Python + Textual is a proven alternative for exactly this kind of multi-agent dashboard. Bernstein uses a Textual app with a split-pane task list, live agent log, approval panel, and cost sparkline, and its author notes that dirty-flag layout caching was the key to keeping many live panes responsive. Synth-acp is another Textual-based multi-agent dashboard that streams rendered markdown and surfaces permission requests inline. You could prototype the pane layout and event handling in Textual, then port the stable design to Ratatui for the final cross-platform binary.

### 🖥️ The Interface Surfaces: What the Operator Actually Needs to See

The TUI should be organized as a set of **composable panes** rather than a single scrolling transcript. Based on your dimensions, the essential views are:

**1. Swarm State Dashboard (the “home” view)**
This is the real-time overview of the swarm as a system. It should show:
*   **Agent roster** with each agent’s name, harness, model, working directory, and current status. The `claude-swarm-monitor` pattern of **one swim lane per agent** with live status (`Working / Waiting / Idle / Done / Error`) is a good starting metaphor.
*   **Current topology and interaction phase** (e.g., “Fully connected · Deliberation · Phase 2”). This does not need to be a graph editor; a labeled status line plus a simple node/edge summary is enough for the operator to orient.
*   **Live evaluation score** from the external evaluation engine, with confidence and any unresolved issues. This is the swarm’s “instrument panel.”
*   **Budget and resource counters** (tokens, cost, elapsed time, active agent count).

**2. Blackboard & Communication View**
Your architecture depends on shared state and inter-agent messaging. The interface needs a dedicated pane for:
*   **Findings / hypotheses** on the blackboard, with timestamps and provenance.
*   **Inter-agent messages** (steers, questions, answers). The Go `blackboard` package explicitly renders an “interactive run blackboard and inter-agent messaging center” with tabs for Findings and Messages. This is the right mental model: a toggleable overlay or pane, not a separate application.

**3. Control Surface (Command Palette + Slash Commands)**
This is where the human and the operator agent converge. Implement a **central primitive registry** so that every control action has one canonical definition, and the slash command, the TUI menu, and the operator agent’s API call all resolve to the same handler.
The primitives should map directly to your swarm control policy: `/spawn`, `/terminate`, `/reconfigure` (topology), `/switch-interaction`, `/switch-decision`, `/evaluate`, `/reopen`, `/fork`, `/expand`, `/reduce`, `/escalate`. A command palette with fuzzy search (as seen in Selfware) makes these discoverable without memorization.

**4. Evaluation & RSI Panel**
This is the pane that makes your project a research instrument, not just a runner. It should show:
*   **Current evaluation results** in structured form (scores, confidence, constraints satisfied, information gaps).
*   **Historical runs** for the current objective, allowing side-by-side comparison of swarm configurations. `harness-arena` demonstrates the value of this: it benchmarks harnesses against a fixed model and notes that “a model that looks mediocre under one harness can look near-frontier under another”. Your RSI panel should surface exactly this kind of comparison, but across *swarm policies* and *harness/model pairings*.
*   **Learning artifacts**: the stored traces, decision logs, and extracted lessons that feed the next generation. This pane is the interface manifestation of your RSI requirement.

**5. Streaming Transcript / Event Feed**
A collapsible or bottom-docked pane for raw system events, tool calls, and agent outputs. This is where you need flicker-free streaming rendering. The lessons from `pi_agent_rust` are directly applicable: batch rapid deltas, render incrementally, and avoid full-screen clears. In Rust, Ratatui’s immediate-mode model plus a dirty-flag or double-buffered approach handles this well; the Bernstein author’s note on skipping layout recalculation when nothing changed is a practical optimization for many live panes.

### ⚙️ Key Technical Patterns for the Interface Layer

**Event-driven state synchronization.** The TUI should not poll Herdc core. It should subscribe to a **structured event stream** (WebSocket, SSE, or a local socket) that emits typed events: `agent_status_changed`, `evaluation_updated`, `blackboard_message`, `phase_changed`, `budget_warning`, etc. The TUI maintains a local view model and updates only the affected panes. This is the pattern that makes Coven’s gRPC streaming work with multiple frontends, and it is what will let you add the HTML frontend later without changing the core.

**Primitive registry as the single source of truth.** Define every swarm control action in one registry (name, parameters, description, category). The CLI autocomplete, the TUI menu, the help text, and the operator agent’s tool schema should all derive from it. This prevents the human interface and the programmatic interface from drifting apart.

**Pane-based focus management.** Your operators will be switching between the dashboard, the blackboard, the transcript, and the control palette. A clean focus model (with a visible indicator) is essential. Textual provides this natively; in Ratatui you implement it as an explicit state machine. The key is that the operator always knows *where* input will go.

**Storage and replay as a first-class view.** Do not bury run history in a file browser. Treat “past runs” as a navigable pane with filters (objective type, topology, harness/model, evaluation outcome). This is how the interface serves the research mission: you can pull up a previous run’s decision trace and compare it to the current one without leaving the terminal.

### 🗺️ Phased Interface Roadmap

| Phase | Interface Goal | What You Build |
| :--- | :--- | :--- |
| **1. Cockpit MVP** | See the swarm and steer it manually. | Agent swim-lane dashboard, streaming transcript, basic slash commands (`/spawn`, `/terminate`, `/status`), and a connection to Herdc core. |
| **2. Observation depth** | Understand *why* the swarm is doing what it is doing. | Blackboard pane, evaluation results panel, topology/phase indicator, and full control primitive registry. |
| **3. Operator agent integration** | Let a small agent drive the swarm through the same primitives. | An MCP server or local socket API exposing the primitive registry; the TUI shows operator actions in the event feed alongside human actions. |
| **4. RSI & research instrument** | Compare runs and extract learnings. | Historical run browser, side-by-side configuration comparison, learning artifact viewer, and exportable run traces. |
| **5. Web sibling** | Reach the website audience. | An HTML frontend consuming the same event stream and control API; the TUI remains the power-user surface. |

The interface layer is not where the swarm’s intelligence lives—that is Herdc core. But it **is** where the swarm becomes operable, observable, and ultimately learnable by its operators. Building it as a client to a clean control protocol, on a proven TUI framework, with a primitive registry at its center, gives you the right foundation for every step of the roadmap you described.