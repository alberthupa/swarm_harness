'use strict';
(() => {
  // 1. Main Tab Navigation (with URL hash support)
  const tabs = [...document.querySelectorAll('[role="tab"][data-tab]')];
  const panels = [...document.querySelectorAll('[role="tabpanel"]')];
  const validTabs = new Set(tabs.map(t => t.dataset.tab));
  const strip = document.querySelector('.site-nav');
  const previous = document.querySelector('.scroll-tabs.previous');
  const next = document.querySelector('.scroll-tabs.next');
  function showScrollControls() {
    previous.hidden = strip.scrollLeft < 1;
    next.hidden = strip.scrollLeft + strip.clientWidth >= strip.scrollWidth - 1;
  }
  previous.addEventListener('click', () => strip.scrollBy(-strip.clientWidth * .72, 0));
  next.addEventListener('click', () => strip.scrollBy(strip.clientWidth * .72, 0));
  strip.addEventListener('scroll', showScrollControls);
  function revealSelectedTab() {
    const selected = strip.querySelector('[aria-selected="true"]');
    strip.scrollLeft = selected.offsetLeft + (selected.offsetWidth - strip.clientWidth) / 2;
    showScrollControls();
  }
  new ResizeObserver(revealSelectedTab).observe(strip);
  document.fonts.ready.then(revealSelectedTab);

  const contents = new Map();

  // Use the article's own headings so the outline stays in sync with edits.
  for (const panel of panels) {
    if (!panel.querySelector(':scope > h2')) continue;
    const reading = document.createElement('div');
    reading.className = 'reading';
    const article = document.createElement('article');
    const nav = document.createElement('nav');
    nav.className = 'contents';
    nav.setAttribute('aria-label', 'On this page');
    nav.innerHTML = '<strong>On this page</strong>';
    const hero = panel.querySelector('.hero');
    article.append(...[...panel.childNodes].filter(node => node !== hero));
    reading.append(article, nav);
    panel.append(reading);

    const headings = [...article.querySelectorAll(':scope > :is(h1,h2,h3)')];
    const buttons = headings.map(heading => {
      const button = document.createElement('button');
      button.textContent = heading.matches('h1') ? 'Overview' : heading.textContent;
      button.classList.toggle('nested', heading.matches('h3'));
      button.addEventListener('click', () => {
        heading.scrollIntoView();
        heading.tabIndex = -1;
        heading.focus({ preventScroll: true });
      });
      nav.append(button);
      return button;
    });
    contents.set(panel.id, { headings, buttons });
  }

  let outline;
  function updateOutline() {
    if (!outline || !outline.buttons[0].offsetWidth) return;
    const top = document.querySelector('.site-header').offsetHeight + 48;
    const atEnd = window.scrollY + innerHeight >= document.documentElement.scrollHeight - 1;
    const index = outline.headings.findLastIndex(h => atEnd || h.getBoundingClientRect().top <= top);
    const current = outline.buttons[Math.max(index, 0)];
    if (current === outline.current) return;
    outline.current?.removeAttribute('aria-current');
    current.setAttribute('aria-current', 'location');
    outline.current = current;
  }
  window.addEventListener('scroll', updateOutline, { passive: true });
  window.addEventListener('resize', updateOutline);

  function activateTab(tabId, updateHash = true) {
    const id = validTabs.has(tabId) ? tabId : 'intro';

    tabs.forEach(btn => {
      const selected = btn.dataset.tab === id;
      btn.setAttribute('aria-selected', String(selected));
      btn.tabIndex = selected ? 0 : -1;
    });
    revealSelectedTab();

    panels.forEach(panel => {
      panel.hidden = panel.id !== 'panel-' + id;
    });
    outline = contents.get('panel-' + id);
    updateOutline();

    if (id !== 'how-it-works' && window.SwarmExplorer) {
      window.SwarmExplorer.pause();
    }

    if (updateHash) {
      const targetHash = '#' + id;
      if (location.hash !== targetHash) {
        try {
          history.replaceState(null, '', targetHash);
        } catch {
          location.hash = targetHash;
        }
      }
    }
  }

  tabs.forEach((btn, index) => {
    btn.addEventListener('keydown', event => {
      const target = {
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1
      }[event.key];
      if (target === undefined) return;
      event.preventDefault();
      tabs[target].focus();
      tabs[target].click();
    });
    btn.addEventListener('click', () => {
      activateTab(btn.dataset.tab, true);
      window.scrollTo({ top: 0, behavior: 'instant' });
    });
  });

  document.addEventListener('click', event => {
    const link = event.target.closest('[data-tab-link]');
    if (!link) return;
    event.preventDefault();
    activateTab(link.dataset.tabLink, true);
    window.scrollTo({ top: 0, behavior: 'instant' });
  });

  function syncFromHash() {
    const raw = location.hash.replace(/^#/, '');
    activateTab(validTabs.has(raw) ? raw : 'intro', false);
  }

  window.addEventListener('hashchange', syncFromHash);
  syncFromHash();

  // Keep the caption and zoom control in view while the drawing scrolls.
  for (const diagram of document.querySelectorAll('.diagram-box')) {
    const viewport = diagram.querySelector('.diagram-viewport');
    const zoom = document.createElement('button');
    zoom.className = 'diagram-zoom';
    zoom.textContent = 'Zoom in';
    zoom.addEventListener('click', () => {
      const enlarged = viewport.classList.toggle('enlarged');
      viewport.tabIndex = enlarged ? 0 : -1;
      zoom.textContent = enlarged ? 'Fit to width' : 'Zoom in';
      if (enlarged) viewport.focus({ preventScroll: true });
    });
    diagram.append(zoom);
  }

  // 2. Lightweight Interactive Walkthrough on Verifiers Tab
  const vWidget = document.getElementById('verifier-walkthrough');
  if (vWidget) {
    const tracks = {
      checkpoint: {
        badge: 'Non-authoritative · non-blocking',
        badgeClass: 'ok',
        steps: [
          ['Pin snapshot', 'Snapshot the current state', 'A human, policy, or agent requests a checkpoint. The runtime pins the exact event sequence, active criteria, and each candidate’s committed revision — without pausing or interrupting the swarm.'],
          ['Run async', 'Queue in the background', 'The check runs asynchronously behind any higher-priority decision gates. Agents keep working, exploring, and refining their solutions while the verifier runs.'],
          ['Clean room', 'Build an isolated workspace', 'The verifier overlays each candidate’s allowed files onto the base repository commit — never reading live agent scratchpads. Protected paths (like tests or eval scripts) are restored from base; tampering fails immediately.'],
          ['Pure checks', 'Evaluate & redact hidden checks', 'Built-in checks and pinned scripts run in a bounded subprocess with timeouts and size limits. Any findings marked operator_only are stripped before shared events are published.'],
          ['Live scoreboard', 'Report deltas without deciding', 'The scoreboard updates with pass/fail counts, continuous metrics (like cv_score), and what improved since the last checkpoint. Crucially, a checkpoint pass never counts as final winning approval.']
        ]
      },
      gate: {
        badge: 'Authoritative · truth-wins gate',
        badgeClass: 'warn',
        steps: [
          ['Bind candidates', 'Lock exact commits & criteria', 'When a phase reaches a truth_wins or satisficing decision, the runtime pins every candidate’s immutable git commit and current success criteria. Unbound or unpinned drafts are rejected.'],
          ['Top priority', 'Run ahead of background checks', 'Decision verification enters the front of the queue and survives daemon restarts. If the verifier times out or errors, it fails loudly — errors never silently pass.'],
          ['Clean room', 'Verify against protected base', 'Only allowed paths from the candidate are overlaid onto base. Protected paths are restored from base, and any attempt by an agent to alter test or evaluation files vetoes the candidate.'],
          ['Freshness check', 'Reject stale results mid-flight', 'Before recording the verdict, the runtime re-checks that the candidate revision, criteria, and phase have not changed. If anything moved while checks ran, the result is marked superseded.'],
          ['Accept winner', 'Newest verdict wins — never old passes', 'The decision engine inspects the newest evaluation record first. A candidate only wins if its latest verified snapshot satisfies every required constraint.']
        ]
      }
    };

    let currentMode = 'checkpoint';
    let currentStep = 0;

    const stepsRow = document.getElementById('v-steps-row');
    const storyBox = document.getElementById('v-step-story');
    const modeBtns = [...vWidget.querySelectorAll('[data-v-mode]')];

    function renderVerifierWidget() {
      const track = tracks[currentMode];
      modeBtns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.vMode === currentMode)));

      stepsRow.innerHTML = track.steps.map(([shortLabel], idx) => `
        <button type="button" class="v-step-btn" data-v-idx="${idx}" aria-pressed="${idx === currentStep}">
          <span class="v-step-num">Step ${idx + 1}</span>
          <span class="v-step-label">${shortLabel}</span>
        </button>
      `).join('');

      const [, title, body] = track.steps[currentStep];
      storyBox.innerHTML = `
        <span class="v-badge ${track.badgeClass}">${track.badge}</span>
        <h4>${currentStep + 1}. ${title}</h4>
        <p>${body}</p>
      `;
    }

    vWidget.addEventListener('click', event => {
      const modeBtn = event.target.closest('[data-v-mode]');
      if (modeBtn) {
        currentMode = modeBtn.dataset.vMode;
        currentStep = 0;
        renderVerifierWidget();
        return;
      }
      const stepBtn = event.target.closest('[data-v-idx]');
      if (stepBtn) {
        currentStep = Number(stepBtn.dataset.vIdx);
        renderVerifierWidget();
      }
    });

    renderVerifierWidget();
  }

  // 3. System Architecture Map (ported from swarm-explorer.html + RSI scope highlights)
  const archRoot = document.getElementById('arch-root');
  if (archRoot) {
    const $a = id => document.getElementById('arch-' + id);
    const archPaths = {
      server: 'M3 3h18v7H3zM3 14h18v7H3zM7 6.5h1M7 17.5h1',
      monitor: 'M2 4h20v13H2zM12 17v4M8 21h8',
      chip: 'M5 5h14v14H5zM9 9h6v6H9zM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3',
      database: 'M3 6a9 3.5 0 1 1 18 0 9 3.5 0 1 1-18 0M3 6v12a9 3.5 0 1 0 18 0V6M3 12a9 3.5 0 1 0 18 0',
      robot: 'M12 3v4M10 3h4M5 7h14q2 0 2 3v7q0 3-2 3H5q-2 0-2-3v-7q0-3 2-3M8 12v3M16 12v3M1 12v3M23 12v3',
      plug: 'M8 3v5M16 3v5M5 8h14v3a7 7 0 0 1-14 0zM12 18v4',
      network: 'M12 8v4M5 16v-4h14v4M9 3h6v5H9zM2 16h6v5H2zM16 16h6v5h-6z',
      grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
      book: 'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
      code: 'M7 6l-6 6 6 6M17 6l6 6-6 6M14 3l-4 18',
      sliders: 'M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10M7 4h4v4H7zM13 10h4v4h-4zM7 16h4v4H7z',
      shield: 'M12 2l9 4v5q0 7-9 11-9-4-9-11V6zM8 11l3 3 5-5',
      plus: 'M5 12h14M12 5v14',
      minus: 'M5 12h14',
      expand: 'M9 3H3v6M15 3h6v6M3 15v6h6M21 15v6h-6',
      play: 'M6 3l14 9-14 9z',
      close: 'M6 6l12 12M18 6L6 18',
      arrow: 'M4 12h16M14 6l6 6-6 6'
    };

    function aIcon(name, size = 17) {
      const fill = name === 'play' ? 'currentColor' : 'none';
      return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${fill}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${archPaths[name]}"/></svg>`;
    }

    archRoot.querySelectorAll('[data-arch-icon]').forEach(el => {
      el.insertAdjacentHTML('afterbegin', aIcon(el.dataset.archIcon, el.id === 'arch-traceRun' ? 14 : 16));
    });

    const rsiLabels = {
      evolvable: ['RSI', 'In scope of RSI · evolvable'],
      frozen: ['Frozen', 'Frozen · never self-modified by RSI'],
      outside: ['Outside RSI', 'Outside RSI scope']
    };

    const components = {
      clients: {
        title: 'Clients', caption: 'CLI · Web · TUI', icon: 'monitor', tone: 'arch-sky', group: 'User interfaces', rsi: 'outside',
        summary: 'People submit objectives and follow progress through the same local daemon. Clients can reconnect by reading a snapshot and the events since their last update.',
        parts: [
          ['CLI and terminal', 'The command line launches runs. The terminal cockpit follows live updates without holding authoritative state.'],
          ['Web cockpit', 'A browser talks to the local WebSocket endpoint over the exact same primitive API.'],
          ['Launch planner', 'Resolves defaults and the compatibility rules shown in How it works.']
        ]
      },
      api: {
        title: 'Control API', caption: 'JSON-RPC gateway', icon: 'server', tone: 'arch-sky', group: 'Entry point', rsi: 'frozen',
        summary: 'The gateway binds each connection to an authenticated actor. It routes primitive commands to the kernel and streams committed events back to subscribers.',
        parts: [
          ['Requests and subscriptions', 'Handles submissions, snapshots, replay, and subscriptions. A client cannot spoof a different actor in its request.'],
          ['Client protocol', 'Exposes the same wire protocol to Python clients, CLI, TUI, and browser cockpit.'],
          ['Local transports', 'Loopback WebSockets for the browser and local Unix socket / named pipe for CLI and agents.']
        ]
      },
      agents: {
        title: 'Agent bridge', caption: 'MCP tools · briefs', icon: 'robot', tone: 'arch-sky', group: 'Agent surface', rsi: 'evolvable',
        summary: 'Each participant gets a menu of tools projected from its current authority, plus pulled live phase briefs and optional tool packs. Briefs and tool packs are a key RSI surface for cutting token and tool-call cost.',
        parts: [
          ['MCP server', 'Agents talk to this local bridge and pull their current phase brief instead of relying on bloated static prompts.'],
          ['Tool mapping', 'Maps agent tool calls onto primitives; the gateway enforces caller authority.'],
          ['Agent surface (RSI-evolvable)', 'Phase guidance, checklists, and tool packs can be tuned across runs to push the token/cost Pareto frontier.']
        ]
      },
      domain: {
        title: 'Domain', caption: 'Types · ports · events', icon: 'code', tone: 'arch-iris', group: 'Shared contracts', rsi: 'frozen',
        summary: 'Defines the shared vocabulary for the kernel, planes, plugins, and adapters. Ports describe external capabilities so the same runtime can use real tools or deterministic fakes.',
        parts: [
          ['Primitive contract', 'Single authoritative definition of every primitive, its schema, actor permissions, and structural lock class.'],
          ['Hexagonal ports', 'SessionPort, StoragePort, EvaluatorPort, WorkspacePort, and LedgerPort keep core logic decoupled from concrete tools.'],
          ['Events and projections', 'Events record immutable facts; projections rebuild live views like roster and candidates from those facts.']
        ]
      },
      kernel: {
        title: 'Run kernel', caption: 'Command bus · events', icon: 'chip', tone: 'arch-iris', group: 'Core runtime', rsi: 'frozen',
        summary: 'Every change to a run goes through the command bus. It checks permissions, locks, and budgets, commits events atomically, and dispatches work. Strictly frozen against self-modification.',
        parts: [
          ['Command bus', 'Validates every primitive, checks idempotency and revisions, and commits before any external side effect runs.'],
          ['Authority and approvals', 'Checks actor permissions, human dimension locks, budgets, and approval mode before allowing, deferring, or denying a command.'],
          ['Scheduler', 'Sequences follow-up events, timers, and phase transitions. Policy proposals always loop back through the bus.'],
          ['State and replay', 'Reconstructs any run at any sequence number deterministically without live LLM calls.']
        ]
      },
      storage: {
        title: 'Event store', caption: 'SQLite · JSONL', icon: 'database', tone: 'arch-gold', group: 'Persistence', rsi: 'frozen',
        summary: 'Commits the append-only event history, current views, and pending effects in one atomic transaction. A restarted daemon rebuilds views and reconciles unfinished work.',
        parts: [
          ['Durable commits', 'Records every transaction durably in SQLite alongside a repairable JSONL event log.'],
          ['Reconciliation', 'Checks pending effects against external state on restart so crashes never corrupt a run.'],
          ['In-memory store', 'Lets tests and meta-verification benches exercise the exact same storage contract without disk I/O.']
        ]
      },
      execution: {
        title: 'Execution', caption: 'Agents · interactions', icon: 'network', tone: 'arch-teal', group: 'Execution plane (outer loop)', rsi: 'evolvable',
        summary: 'Starts agents, enforces communication topologies, and tracks collaborative phases. The engine stays disciplined while its active roster, pairings, topologies, and interaction sequences evolve through RSI.',
        parts: [
          ['Agent sessions & pairings', 'Manages session lifecycle, health/staleness checks, and (model × harness) pairings.'],
          ['Topology and routing', 'Rebuilds the active communication graph and enforces who can message or review whom at runtime.'],
          ['Shared state', 'Processes blackboard posts, task claims, hypotheses, candidates, and peer reviews.'],
          ['Interaction engine', 'Feeds events to interaction plugins and signals when a phase has enough work to move on.']
        ]
      },
      control: {
        title: 'Control', caption: 'Policies · decisions', icon: 'sliders', tone: 'arch-teal', group: 'Control plane (outer loop)', rsi: 'evolvable',
        summary: 'Coordinates intake, adaptive control policies, decision protocols, counterfactual forks, and run termination. Policies, intake routing, and transition rules are prime RSI targets.',
        parts: [
          ['Objective and intake', 'Hardens aims, applies configs, and surfaces verified RSI priors as explicit proposals at run start.'],
          ['Control policy', 'Runs adaptive rules and transitions — deciding when to switch topology, synthesize, fork, or escalate.'],
          ['Decision engine', 'Turns peer approvals or independent evaluations into a collective verdict.'],
          ['Lifecycle & forks', 'Enforces truth-wins termination gates and spawns counterfactual forks from exact past sequence points.']
        ]
      },
      evaluation: {
        title: 'Evaluation', caption: 'Verifier · checkpoints', icon: 'shield', tone: 'arch-teal', group: 'Evaluation plane (firewall)', rsi: 'frozen',
        summary: 'Independent evaluators check run health and artifacts in isolated clean rooms. Strictly frozen under Producer ≠ Evaluator so RSI can never game its own ground truth.',
        parts: [
          ['Evaluation gateway', 'Pins immutable snapshots, enforces Producer ≠ Evaluator, prioritizes decision gates over checkpoints, and redacts hidden checks.'],
          ['Clean-room verifier', 'Overlays only allowed candidate paths onto the base commit, restores protected test/eval paths, and hard-fails tampering.'],
          ['Pure check engine', 'Runs deterministic file, JSON, CSV, Markdown, text, run-health, and pinned script checks.'],
          ['Process diagnostics', 'Flags stagnation, premature convergence, minority neglect, or excessive chatter on the event trace.']
        ]
      },
      adapters: {
        title: 'Adapters', caption: 'Sessions · Git · I/O', icon: 'plug', tone: 'arch-iris', group: 'External systems', rsi: 'outside',
        summary: 'Implement domain ports — connecting the runtime to Herdr Cores (hc), agent harnesses, git worktrees, clean-room runners, and storage. Swappable with deterministic fakes.',
        parts: [
          ['Session adapter (hc)', 'Starts, monitors, and stops native sessions for Claude, Codex, OpenCode, Pi, and Agy.'],
          ['Git workspaces', 'Isolates competing agents in separate git worktrees and supports immutable snapshots, merges, and bundles.'],
          ['Fake sessions', 'Deterministic substitutes that let CI tests and RSI meta-verification benches run without live model calls.']
        ]
      },
      plugins: {
        title: 'Plugins', caption: 'Protocol behavior', icon: 'grid', tone: 'arch-iris', group: 'Changeable strategies', rsi: 'evolvable',
        summary: 'Implement the swappable strategies explored in How it works: topologies, interaction protocols, decision rules, control policies, and diagnostics. Side-effect-free — plugins only propose primitives.',
        parts: [
          ['Pure plugin contract', 'Plugins read frozen projections and return proposed primitives — never mutating kernel state directly.'],
          ['Pluggable registry', 'Resolves chosen strategies by ID so new protocols ship without touching the frozen kernel.'],
          ['RSI optimization surface', 'Policy rule tables, diagnostic thresholds, and phase sequences can evolve across runs via meta-verification.']
        ]
      },
      learning: {
        title: 'Learning', caption: 'History · Meta-Verifier', icon: 'book', tone: 'arch-gold', group: 'After a run (RSI firewall)', rsi: 'frozen',
        summary: 'Reads completed runs into a verified ledger, proposes RSI improvements from numeric deltas only, and runs the frozen meta-verifier before promoting defaults. Structurally forbidden from writing to run state.',
        parts: [
          ['Verified ledger', 'Ingests finished runs after termination; only independent, non-stale evaluations ever score.'],
          ['Distillation & proposals', 'Computes phase marginals, pairing competence, and Pareto gaps — emitting explicit change proposals.'],
          ['Frozen meta-verifier', 'Tests proposals across counterfactual forks, frozen anchor suites, and unseen holdouts before staged promotion.']
        ]
      },
      daemon: {
        title: 'swarmhd', caption: 'Daemon', icon: 'server', tone: 'arch-iris', group: 'Composition root', rsi: 'frozen',
        summary: 'The local daemon owns the runtime. It wires the gateway, frozen kernel, three planes, and learning service to the configured plugins and adapters.',
        parts: [
          ['Local server', 'Starts local endpoints and selects real or fake sessions, workspace support, and verifiers.'],
          ['Runtime assembly', 'Wires ports and plugins together; the planes never import one another directly.'],
          ['Startup recovery', 'Reconstructs active runs and reconciles surviving sessions after a restart.']
        ]
      }
    };

    const routes = [
      ['clients api', 'M300 75 H363'],
      ['agents api', 'M700 75 H637'],
      ['api kernel', 'M500 123 V170'],
      ['domain kernel', 'M300 225 H370', 'shared'],
      ['kernel storage', 'M630 225 H693'],
      ['kernel execution', 'M422 273 V284 Q422 300 406 300 H186 Q170 300 170 316 V320', 'both'],
      ['kernel control', 'M500 273 V320', 'both'],
      ['kernel evaluation', 'M578 273 V284 Q578 300 594 300 H814 Q830 300 830 316 V320', 'both'],
      ['storage learning', 'M960 225 H968 Q985 225 985 242 V508 Q985 525 968 525 H965'],
      ['adapters plugins execution control evaluation', 'M170 423 V477 M500 423 V477 M170 450 H814 Q830 450 830 434 V423', 'shared']
    ];

    const traceSteps = [
      ['agents', 'An agent submits a solution', 'The last agent in an exploration phase calls its MCP tool to publish a candidate. The bridge sends the request to the daemon.'],
      ['api', 'The gateway identifies the agent', 'The frozen Control API maps the tool call to a typed primitive and binds it to the authenticated agent identity.'],
      ['kernel', 'The frozen kernel checks the request', 'The command bus validates parameters, checks for retries or stale revisions, and verifies authority before running any handler.'],
      ['execution', 'Execution prepares the new revision', 'The shared-state handler checks the submission against active rules and returns a candidate-published event to the bus.'],
      ['storage', 'The kernel commits the event', 'The bus persists the event and updated views together. Downstream planes can only react after this commit succeeds.'],
      ['execution', 'The exploration phase completes', 'The interaction engine sees enough distinct authors and signals phase completion through the kernel.'],
      ['control', 'The outer loop opens peer review', 'The adaptive control policy proposes switching to a shared blackboard and peer review — looping back through the kernel’s approval gates.'],
      ['evaluation', 'Clean-room verifier checks the artifact', 'After review, the policy requests independent verification. The frozen evaluator checks immutable commits in a clean room and commits verified scores.'],
      ['control', 'The decision selects a winner', 'The decision rule uses independent evidence. An accepted winner prompts a proposal to terminate the run.'],
      ['learning', 'Verified history feeds meta-verification', 'After termination, only independently verified outcomes enter the learning ledger — informing future RSI proposals without mutating the finished run.']
    ];

    let selectedPart = 'kernel';
    let zoom = 100;
    let traceIndex = -1;
    const viewport = $a('viewport');
    const scene = $a('scene');

    function glyph(item) {
      return `<span class="arch-glyph ${item.tone}">${aIcon(item.icon, 24)}</span>`;
    }

    function buildDiagram() {
      const marker = (id, color) => `<marker id="${id}" orient="auto-start-reverse" markerWidth="7" markerHeight="7" viewBox="0 0 8 8" refX="6" refY="4"><path d="M1 1L6 4 1 7" stroke="${color}" fill="none" stroke-width="1.5" stroke-linecap="round"/></marker>`;
      scene.innerHTML = `<svg class="arch-wiring" aria-hidden="true" viewBox="0 0 1000 600" preserveAspectRatio="none">
        <defs>${marker('arch-wire', '#97998f')}${marker('arch-activeWire', '#fa5017')}</defs>
        ${routes.map(([, d, kind]) => `<path d="${d}" fill="none" stroke-linejoin="round" stroke-width="2.5" ${kind === 'shared' ? 'stroke-dasharray="6 6"' : ''}/>`).join('')}
        </svg>` +
        Object.entries(components).filter(([id]) => id !== 'daemon').map(([id, item], k) =>
          `<button data-node="${id}" data-rsi="${item.rsi}" class="arch-node" style="left:${17 + 33 * (k % 3)}%;top:${12.5 + 25 * Math.floor(k / 3)}%">
            <span class="arch-rsi-tag ${item.rsi}">${rsiLabels[item.rsi][0]}</span>
            ${glyph(item)}
            <span><b>${item.title}</b><small>${item.caption}</small></span>
          </button>`
        ).join('');
    }

    function inspectPart(id) {
      selectedPart = id;
      const item = components[id];
      archRoot.querySelectorAll('[data-node]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.node === id)));
      scene.querySelectorAll('.arch-wiring > path').forEach((path, index) => {
        const [nodes, , kind] = routes[index];
        const highlighted = nodes.split(' ').includes(id);
        const arrow = highlighted ? 'url(#arch-activeWire)' : 'url(#arch-wire)';
        path.setAttribute('stroke', highlighted ? '#fa5017' : '#97998f');
        if (kind !== 'shared') path.setAttribute('marker-end', arrow);
        if (kind === 'both') path.setAttribute('marker-start', arrow);
      });
      $a('component').innerHTML = `<div class="exp-group">${glyph(item)}<div><small>${item.group}</small><h2>${item.title}</h2></div></div>
        <span class="arch-scope-badge ${item.rsi}">${rsiLabels[item.rsi][1]}</span>
        <p>${item.summary}</p>
        <h3>Inside this component</h3>
        ${item.parts.map(([name, text]) => `<details><summary>${name}</summary><p>${text}</p></details>`).join('')}`;
    }

    function centerPart() {
      const target = scene.querySelector('[data-node="' + selectedPart + '"]');
      viewport.scrollLeft = (target?.offsetLeft ?? scene.offsetWidth / 2) - viewport.clientWidth / 2;
      viewport.scrollTop = (target?.offsetTop ?? scene.offsetHeight / 2) - viewport.clientHeight / 2;
    }

    function setZoom(value) {
      zoom = Math.min(250, Math.max(100, value));
      scene.style.width = scene.style.height = zoom + '%';
      $a('magnification').textContent = zoom + '%';
      $a('zoomOut').disabled = zoom === 100;
      $a('zoomIn').disabled = zoom === 250;
      $a('mapHint').textContent = zoom === 100 ? 'Select a component' : 'Drag to pan';
      scene.style.cursor = zoom === 100 ? '' : 'grab';
      centerPart();
    }

    $a('zoomIn').onclick = () => setZoom(zoom + 25);
    $a('zoomOut').onclick = () => setZoom(zoom - 25);
    $a('fit').onclick = () => setZoom(100);

    viewport.onkeydown = e => {
      if (['+', '=', '-', '0'].includes(e.key) && !e.ctrlKey && !e.metaKey) {
        e.preventDefault();
        setZoom(e.key === '0' ? 100 : zoom + (e.key === '-' ? -25 : 25));
      }
    };

    let drag = null;
    scene.onpointerdown = e => {
      if (zoom === 100 || e.pointerType !== 'mouse' || e.button !== 0) return;
      drag = { x: e.clientX, y: e.clientY, left: viewport.scrollLeft, top: viewport.scrollTop };
    };
    scene.onpointermove = e => {
      if (!drag || !e.buttons) return;
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) < 5 && !scene.hasPointerCapture(e.pointerId)) return;
      scene.setPointerCapture(e.pointerId);
      viewport.scrollLeft = drag.left - dx;
      viewport.scrollTop = drag.top - dy;
    };
    scene.onpointercancel = scene.onpointerup = scene.onpointerleave = () => { drag = null; };

    function trace(index) {
      traceIndex = index;
      $a('trace').hidden = index < 0;
      $a('traceRun').innerHTML = index < 0 ? aIcon('play', 14) + 'Trace a command' : aIcon('close', 15) + 'Close trace';
      if (index < 0) return;
      const [id, title, body] = traceSteps[index];
      inspectPart(id);
      centerPart();
      const last = index === traceSteps.length - 1;
      $a('trace').innerHTML = `<div class="exp-row"><span class="exp-counter">Step ${index + 1} of ${traceSteps.length} · ${components[id].title}</span>
        <div class="exp-group"><button class="exp-subtle" id="arch-previous" ${index === 0 ? 'disabled' : ''}>Back</button>
        <button id="arch-forward" class="exp-btn exp-primary">${last ? 'Done' : 'Next ' + aIcon('arrow', 14)}</button></div></div>
        <h3>${title}</h3><p>${body}</p>`;
      $a('previous').onclick = () => { trace(index - 1); $a(index === 1 ? 'forward' : 'previous')?.focus({ preventScroll: true }); };
      $a('forward').onclick = () => { trace(last ? -1 : index + 1); $a(last ? 'traceRun' : 'forward')?.focus({ preventScroll: true }); };
    }

    $a('traceRun').onclick = () => trace(traceIndex === -1 ? 0 : -1);

    archRoot.addEventListener('click', event => {
      const b = event.target.closest('button');
      if (!b) return;
      if (b.dataset.node) {
        trace(-1);
        inspectPart(b.dataset.node);
        if (innerWidth <= 900) $a('component').scrollIntoView({ block: 'nearest' });
      }
    });

    document.addEventListener('keydown', e => {
      if (e.key === 'Escape' && traceIndex >= 0) trace(-1);
    });

    buildDiagram();
    inspectPart(selectedPart);
    setZoom(100);
  }
})();
