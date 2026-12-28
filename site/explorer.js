'use strict';
(() => {
  const root = document.getElementById('exp-root');
  if (!root) return;

  const $ = id => document.getElementById('exp-' + id);

  const paths = {
    network: 'M12 8v4M5 16v-4h14v4M9 3h6v5H9zM2 16h6v5H2zM16 16h6v5h-6z',
    grid: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
    book: 'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
    code: 'M7 6l-6 6 6 6M17 6l6 6-6 6M14 3l-4 18',
    layers: 'M12 2l10 5-10 5L2 7zM2 12l10 5 10-5M2 17l10 5 10-5',
    down: 'M6 9l6 6 6-6',
    close: 'M6 6l12 12M18 6L6 18',
    plus: 'M5 12h14M12 5v14',
    minus: 'M5 12h14',
    reset: 'M3 4v6h6M3 10a9 9 0 1 1 2 8',
    arrow: 'M4 12h16M14 6l6 6-6 6',
    both: 'M2 12h20M6 8l-4 4 4 4M18 8l4 4-4 4',
    expand: 'M9 3H3v6M15 3h6v6M3 15v6h6M21 15v6h-6',
    help: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 5 2.2Q12 12 12 14M12 17h.01',
    check: 'M5 12l5 5L20 6',
    ok: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M8 12l3 3 5-6',
    warn: 'M10 4q2-3 4 0l8 15q1 2-2 2H4q-3 0-2-2zM12 9v5M12 17h.01',
    error: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M8 8l8 8M16 8l-8 8',
    eye: 'M2 12q10-16 20 0-10 16-20 0M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
    chat: 'M6 4h12q3 0 3 3v8q0 3-3 3H9l-6 3V7q0-3 3-3zM7 9h10M7 13h6',
    cursor: 'M4 3l16 8-7 2-2 7zM13 13l7 7',
    sliders: 'M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10M7 4h4v4H7zM13 10h4v4h-4zM7 16h4v4H7z',
    star: 'M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0M12 9V4M15 12h5M9 12H4M12 15v5M14 10l4-4M6 18l4-4M10 10L6 6M14 14l4 4M11 2h2v2h-2zM2 11h2v2H2zM20 11h2v2h-2zM11 20h2v2h-2z',
    person: 'M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21q0-7 8-7t8 7',
    vote: 'M4 13h2l-3 4v4h18v-4l-3-4h2M3 17h18M6 3h12v10H6zM9 8l2 2 4-4',
    rule: 'M8 5h13M8 12h13M8 19h13M2 5l1 1 2-2M2 12l1 1 2-2M2 19l1 1 2-2',
    flag: 'M5 22V3m0 1c6-5 9 4 15 0v10c-6 4-9-5-15 0',
    merge: 'M5 21v-5q0-4 4-4h6q4 0 4 4v5M12 12V3M8 7l4-4 4 4',
    search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6',
    play: 'M6 3l14 9-14 9z',
    pause: 'M6 4h3v16H6zM15 4h3v16h-3z',
    shield: 'M12 2l9 4v5q0 7-9 11-9-4-9-11V6zM8 11l3 3 5-5',
    copy: 'M9 9h12v12H9zM5 15H3V3h12v2',
    branch: 'M6 4v12M6 14q0-4 5-4h3q4 0 4-4M9 19a3 3 0 1 1-6 0 3 3 0 1 1 6 0M21 4a3 3 0 1 1-6 0 3 3 0 1 1 6 0'
  };

  function icon(name, size = 17) {
    const fill = ['play', 'pause'].includes(name) ? 'currentColor' : 'none';
    return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="${fill}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
  }

  root.querySelectorAll('[data-exp-icon]').forEach(b => b.insertAdjacentHTML('afterbegin', icon(b.dataset.expIcon)));
  $('examples').insertAdjacentHTML('beforeend', icon('down', 15));

  const dimensions = {
    topology: ['Topology', 'Who can message whom, use the board or review another agent’s work?'],
    interaction: ['Interaction', 'What do agents produce, and what signals the end of this phase?'],
    decision: ['Decision rule', 'What evidence can select a winning candidate?'],
    control_policy: ['Control policy', 'Who moves the run forward after a phase ends?']
  };

  const catalog = {
    topology: {
      star: ['Star', 'Workers send direct messages only to the lead.', 'The hub can broadcast, use the full board and review every submission. Workers can claim hub tasks and use assigned board areas. Each sees only its own submissions.', 'star'],
      hierarchy: ['Hierarchy', 'Messages travel between managers and direct reports.', 'A manager can review all descendants. Workers can claim ancestor tasks. The planner builds a single level by default. A parents map can add levels but must reference real agents without cycles.', 'network'],
      mesh: ['Mesh', 'Every agent can message every other agent.', 'All members can broadcast, share the board and review each other by default. This also lets a group work independently first and review later.', 'grid'],
      blackboard: ['Blackboard', 'Agents use a shared board for all communication.', 'Everyone can post, claim tasks and review candidates. Private messaging is disabled. Switching here can open reviews to a team that started in isolation.', 'layers'],
      isolated: ['Isolated', 'Each agent works privately with read-only task information.', 'Agents cannot message each other, post, claim work or review peers. A later topology change can make independent submissions visible.', 'person'],
      singleton: ['Singleton', 'One agent works with its own scratchpad.', 'There is no peer to critique or review the work. Choose a decision the agent or an evaluator can support.', 'person'],
      linear: ['Linear', 'Agents pass messages to the next stage only.', 'Each stage writes to its own board and can read the previous stage’s board and submissions. The default assigns one agent per stage in roster order.', 'arrow'],
      sparse: ['Sparse', 'Only explicit one-way links carry messages.', 'Without custom edges, the planner builds a directed ring. Board access follows links. Agents can review neighbors in either direction.', 'branch'],
      hybrid: ['Hybrid', 'Combine multiple graphs and connect them with bridges.', 'Agents use permissions from their subgraphs. Extra directed edges allow messages across groups. This example can combine a star with a shared board for the whole roster.', 'layers']
    },
    interaction: {
      independent_exploration: ['Independent exploration', 'Each agent proposes its own solution.', 'By default the launch plan asks for one proposal per active agent. Hypotheses are optional. Once enough proposals arrive, the phase can close.', 'search', 'Explore'],
      deliberation: ['Deliberation', 'Agents challenge and refine proposed solutions.', 'Each candidate needs a critique from another agent. You can also require a provisional synthesis before closing discussion.', 'chat', 'Discuss'],
      peer_review: ['Peer review', 'Peers approve or object to the latest revision.', 'By default every non-author peer must approve the same revision with no open objections. Only the latest stance per reviewer counts. This gate can be stricter than the decision rule.', 'eye', 'Peer review'],
      delegation: ['Delegation', 'The lead assigns tasks to workers.', 'The lead posts tasks on the board. Workers claim them and publish results using the task IDs. The phase closes when all tasks are resolved.', 'network', 'Delegate'],
      competition: ['Competition', 'Agents submit competing solutions independently.', 'The default target is one entry per agent. With evaluators configured, entries need a committed worktree. Without evaluators, publishing a candidate is enough.', 'flag', 'Compete'],
      blackboard_collaboration: ['Blackboard collaboration', 'Agents claim tasks and merge their changes.', 'Each participant who claimed work must merge into the integration tree. The phase needs a passing smoke check after the last merge.', 'layers', 'Integrate'],
      negotiation: ['Negotiation', 'Agents propose trade-offs and seek agreement.', 'Peers post accept or reject responses to a proposal. By default all other active agents must agree on one compromise.', 'chat', 'Negotiate'],
      adversarial_reasoning: ['Adversarial reasoning', 'Agents test hypotheses with counterexamples.', 'Each hypothesis needs a challenge from another agent. Dismiss it or rebut the latest challenge. The phase ends when all hypotheses are resolved.', 'shield', 'Challenge'],
      synthesis: ['Synthesis', 'Combine existing candidates into one answer.', 'A new submission must cite its parents. A standalone synthesis needs at least two authors by default. After delegation the lead instead cites every completed task.', 'merge', 'Synthesize'],
      emergent: ['Emergent', 'Agents organize themselves and propose the next step.', 'Agents post roles and claim work. After at least one claim, an agent can ask for evaluation or a decision to signal completion.', 'branch', 'Organize']
    },
    decision: {
      delegated: ['Delegated', 'One designated agent makes the final choice.', 'A unique approval by the delegate wins. With delegation, a single candidate authored by the lead can also qualify when the lead has not approved another or objected to it.', 'person', 'Lead decides'],
      majority: ['Majority', 'The top candidate needs more than half of the votes.', 'Approvals count on the current revision. A tie for first leaves the decision open even if both pass the threshold.', 'vote', 'Majority'],
      unanimity: ['Unanimity', 'Every required voter must approve.', 'All required voters must back the same current revision with no unresolved objections.', 'ok', 'Unanimity'],
      weighted: ['Weighted', 'Voters contribute different amounts of voting power.', 'The unique leader needs more than half of total weight by default. Each unspecified voter has weight 1.', 'sliders', 'Weighted vote'],
      best_of_n: ['Best of N', 'Pick the highest independently scored candidate.', 'An evaluator ranks the current revisions by score. A high score alone does not guarantee all constraints passed.', 'flag', 'Best of N'],
      truth_wins: ['Truth wins', 'Choose the highest score among verified solutions.', 'Acceptance requires an independent artifact evaluation confirming that the selected revision satisfies the constraints. A revision needs fresh evidence.', 'shield', 'Truth wins'],
      pareto: ['Pareto', 'Keep the best trade-offs across multiple goals.', 'A candidate drops out if another is at least as good on every goal and better on one. Several survivors need a tie-break objective to produce a winner.', 'layers', 'Pareto'],
      satisficing: ['Satisficing', 'Accept the earliest verified answer that meets the targets.', 'An independent artifact evaluation must confirm the current revision meets the constraints and every configured score threshold.', 'ok', 'Satisfice'],
      argument_based: ['Argument-based', 'Choose the strongest case after challenges.', 'Agents post pro and con arguments tagged with candidate IDs. Attacks can defeat them. A unique positive top score among surviving arguments wins.', 'chat', 'Weigh arguments'],
      agentic_subrun: ['Agentic sub-run', 'An independent judge reviews the candidates in a child run.', 'A child run with a default budget of 12 turns reviews the candidates and reports its verdict to the parent.', 'branch', 'Ask judge'],
      none: ['None', 'Keep all candidates without picking a winner.', 'The decision preserves the alternatives and returns no accepted result. You can inspect them or change protocols.', 'layers', 'Keep all']
    },
    control_policy: {
      rule_table: ['Rule table', 'Rules propose the next step when a phase ends.', 'The planner chooses rules based on the opening interaction, decision and evaluators. Rules can change topology, request reviews, evaluate, decide and propose termination.', 'rule'],
      static: ['Static', 'Follow a fixed sequence of phases.', 'A phase script specifies when to evaluate, decide and finish. Without a script there is no automatic transition. Here you can try a one-phase example.', 'layers'],
      hybrid: ['Hybrid', 'Apply rules first and vet agent proposals.', 'The built-in rules cover exploration, deliberation, peer review and artifact evaluation. Agents can propose allowed actions. An evaluator can suggest a switch when no rule fires.', 'branch'],
      none: ['None (manual)', 'You direct phase changes and decide when to finish.', 'There is no automatic policy. You can switch protocols, request evidence, ask for a decision and end the run. Approval mode separately controls who may authorize changes.', 'person']
    }
  };

  const examples = [
    ['Lead and workers', 'Split the work, combine the parts and let the lead decide.', 7, 'star', 'delegation', 'delegated'],
    ['Harness defaults', 'Explore independently, then open a shared review and vote.', 3, 'mesh', 'independent_exploration', 'majority'],
    ['Team sign-off', 'Watch a hierarchy open up for a vote after synthesis.', 5, 'hierarchy', 'delegation', 'unanimity'],
    ['Verified competition', 'Compare private submissions against independent checks.', 4, 'isolated', 'competition', 'truth_wins', 'rule_table', true],
    ['Independent judge', 'Ask a separate child run to assess competing ideas.', 4, 'mesh', 'deliberation', 'agentic_subrun'],
    ['Manual exploration', 'Collect alternatives and choose the next step yourself.', 3, 'isolated', 'independent_exploration', 'none', 'none']
  ];

  const defaultRoster = [
    { agent_id: 'codex', harness: 'codex', model: 'gpt-6.3-astra', effort: 'high' },
    { agent_id: 'ds', harness: 'opencode', model: 'openrouter/~deepseek/deepseek-flash-latest', effort: 'high' },
    { agent_id: 'neon', harness: 'agy', model: 'neon', effort: 'high' }
  ];

  const extraRosterPool = [
    { agent_id: 'claude', harness: 'claude', model: 'claude-opus-5-5', effort: 'high' },
    { agent_id: 'pi', harness: 'pi', model: 'gpt-6.3-astra', effort: 'medium' },
    { agent_id: 'argon', harness: 'opencode', model: 'gemini-4-argon', effort: 'high' },
    { agent_id: 'critic', harness: 'agy', model: 'neon', effort: 'medium' }
  ];

  const harnessOptions = ['codex', 'opencode', 'agy', 'claude', 'pi'];
  const effortOptions = ['low', 'medium', 'high', 'xhigh'];
  const modelSuggestions = [
    'gpt-6.3-astra',
    'openrouter/~deepseek/deepseek-flash-latest',
    'neon',
    'claude-opus-5-5',
    'gemini-4-argon'
  ];

  function cloneRoster(list) {
    return list.map(a => ({ ...a }));
  }

  function nextDefaultAgent(existing) {
    const usedIds = new Set(existing.map(a => a.agent_id));
    const pool = [...defaultRoster, ...extraRosterPool];
    const match = pool.find(item => !usedIds.has(item.agent_id));
    if (match) return { ...match };
    let idx = existing.length + 1;
    while (usedIds.has('agent-' + idx)) idx++;
    return { agent_id: 'agent-' + idx, harness: 'opencode', model: 'openrouter/~deepseek/deepseek-flash-latest', effort: 'high' };
  }

  function syncRosterToCount(roster, targetCount) {
    const n = Math.max(1, Math.min(7, targetCount));
    const list = cloneRoster(roster && roster.length ? roster : defaultRoster);
    while (list.length > n) list.pop();
    while (list.length < n) list.push(nextDefaultAgent(list));
    return list;
  }

  function escHtml(v) {
    return String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function preset(index, keepRoster = null) {
    const [, , count, topology, interaction, decision, control_policy = 'rule_table', evaluator = false] = examples[index];
    const roster = syncRosterToCount(keepRoster || defaultRoster, count);
    return { count: roster.length, roster, topology, interaction, decision, control_policy, evaluator, subgraphs: false, weights: false, script: false };
  }

  let state = preset(1);
  let step = 0;
  let layer = 'messages';
  let focusAgent = null;
  let timer = null;
  let comparing = false;

  const votes = ['majority', 'weighted', 'unanimity'];
  const scored = ['truth_wins', 'best_of_n', 'satisficing', 'pareto'];
  const privateWork = ['independent_exploration', 'competition'];
  const core = ['independent_exploration', 'deliberation', 'peer_review'];

  const label = (key, id) => catalog[key][id][0];
  const agents = s => s.roster.map((a, i) => (a.agent_id || '').trim() || ('agent-' + (i + 1)));
  const hasLead = s => ['star', 'hierarchy'].includes(s.topology) || s.interaction === 'delegation' || s.decision === 'delegated' || (s.topology === 'hybrid' && s.subgraphs);

  function documentFor(s) {
    const { topology, interaction, decision, control_policy } = s;
    const roster = s.roster.map((a, i) => ({
      agent_id: (a.agent_id || '').trim() || ('agent-' + (i + 1)),
      harness: a.harness,
      model: (a.model || '').trim(),
      effort: a.effort
    }));
    const ids = roster.map(a => a.agent_id);
    const config = {
      agents: roster,
      topology,
      interaction,
      decision,
      control_policy: control_policy === 'none' ? null : control_policy
    };
    if (s.evaluator) config.evaluators = [{ evaluator_id: 'eval:document', category: 'artifact' }];
    if (topology === 'hybrid' && s.subgraphs) {
      config.topology_config = {
        subgraphs: [
          { graph: 'star', agents: ids, hub: ids[0] },
          { graph: 'blackboard', agents: ids }
        ]
      };
    }
    if (decision === 'weighted' && s.weights) config.decision_config = { weights: { [ids[0]]: 2 } };
    if (control_policy === 'static' && s.script) {
      config.control_policy_config = {
        phases: [{ topology, interaction, decision, evaluate_on_exit: s.evaluator, decide_on_exit: true, terminate_on_decision: true }]
      };
    }
    return config;
  }

  function diagnostics(s) {
    const { count: n, topology: t, interaction: i, decision: d, control_policy: p, evaluator: e } = s;
    const list = [];
    const add = (level, code, message, key, value, fix) => list.push({ level, code, message, key, value, fix });
    if (t === 'singleton' && n !== 1)
      add('error', 'singleton_agent_count', 'Singleton has space for exactly one agent. This roster has ' + n + '.', 'count', 1, 'Use 1 agent');
    if (t === 'hybrid' && !s.subgraphs)
      add('error', 'hybrid_missing_subgraphs', 'Hybrid needs at least one subgraph to define permissions. Try a star for messages with a shared board for reviews.', 'subgraphs', true, 'Add star + board');
    if (scored.includes(d) && !e && p !== 'none')
      add('error', 'evaluator_required_for_decision', label('decision', d) + ' needs independent evidence. With an active policy the planner requires an evaluator.', 'evaluator', true, 'Add evaluator');
    if (t === 'isolated' && !privateWork.includes(i) && p !== 'none')
      add('error', 'isolated_incompatible_interaction', 'Isolated agents cannot coordinate. With a policy, only independent exploration and competition can start here.', 'interaction', 'independent_exploration', 'Explore independently');
    if (i === 'blackboard_collaboration' && ['isolated', 'singleton'].includes(t))
      add('error', 'blackboard_collab_needs_shared_board', 'Blackboard collaboration needs a shared board where agents can post and claim work.', 'topology', 'blackboard', 'Use blackboard');
    if (i === 'delegation' && votes.includes(d))
      add('warn', 'delegation_with_vote_decision', 'A vote needs a complete proposal. ' + (p === 'rule_table' ? 'The rule table adds lead synthesis, then opens blackboard peer review before voting.' : 'Arrange synthesis and a shared review before the vote. This policy does not add those steps for you.'), 'decision', 'delegated', 'Let the lead decide');
    else if (['star', 'hierarchy'].includes(t) && votes.includes(d))
      add('warn', 'restricted_topology_with_vote_decision', 'Workers have limited access to peer submissions. A team vote depends on opening up reviews or changing the voter list.', 'topology', 'mesh', 'Use mesh');
    if (t === 'sparse' && n >= 2)
      add('warn', 'sparse_default_ring', 'No custom edges are set. The planner connects the roster in a one-way ring.');
    if (d === 'weighted' && !s.weights)
      add('warn', 'weighted_missing_weights', 'Each agent has weight 1 by default, so this vote behaves like a majority vote.', 'weights', true, 'Give agent 1 weight 2');
    if (d === 'argument_based' && !['deliberation', 'adversarial_reasoning'].includes(i))
      add('warn', 'argument_based_without_argumentation', 'This phase does not ask for argument posts. The decision needs tagged arguments for and against candidates.', 'interaction', 'deliberation', 'Use deliberation');
    if (d === 'none' && p === 'rule_table')
      add('warn', 'none_decision_with_policy', i === 'synthesis' ? 'None normally preserves all candidates. Here the synthesis rule overrides it before the vote.' : 'Keeping all candidates gives the rule table no accepted winner. It can escalate for a human choice.');
    return list;
  }

  function guidance(s) {
    const { count: n, topology: t, interaction: i, decision: d, control_policy: p, evaluator: e } = s;
    const notes = [];
    if (i === 'delegation' && p === 'static' && s.script) notes.push('This script goes straight from task results to a decision. Add a synthesis phase if the lead should integrate the parts first.');
    if (p === 'static' && s.script && votes.includes(d) && i !== 'peer_review') notes.push('This script requests a vote without opening peer review. Collect approvals during the first phase or add a review step.');
    if (p === 'none' && t === 'isolated' && !privateWork.includes(i)) notes.push('Manual control bypasses the policy check. Peer communication is still blocked until you change topology.');
    if (p === 'none' && !e && scored.includes(d)) notes.push('Manual control allows this plan, but the decision still needs independent evaluation results.');
    if (p === 'static' && !s.script) notes.push('Static has no phase script yet. Add the example script to request a decision on exit.');
    if (p === 'hybrid' && !core.includes(i)) notes.push('Hybrid has no built-in exit rule for this phase. Supply a custom rule or an allowed proposal.');
    if (p === 'hybrid' && core.includes(i) && !e) notes.push('Hybrid requests an artifact evaluation after peer review. Configure an evaluator to supply the result.');
    if (n === 1 && (['peer_review', 'deliberation', 'adversarial_reasoning', 'delegation', 'negotiation'].includes(i) || walkthrough(s).some(x => x.name === 'Peer review'))) notes.push('There is no second agent. Delegation, peer critique and default peer review need a teammate.');
    if (i === 'peer_review' && !['mesh', 'blackboard'].includes(t) && !(t === 'hybrid' && s.subgraphs) && n > 1)
      notes.push('Peer review needs enough agents with access to the same revision. Check the Reviews map.');
    if (['linear', 'sparse', 'star', 'hierarchy'].includes(t) && ['negotiation', 'adversarial_reasoning', 'deliberation', 'emergent', 'blackboard_collaboration'].includes(i))
      notes.push('Board topics are restricted here. Check that the agents can post and claim the material this interaction requires.');
    if (i === 'delegation' && ['linear', 'sparse'].includes(t)) notes.push('The default board permissions restrict task posts and claims. A star or mesh gives the lead a usable task board.');
    if (i === 'blackboard_collaboration' && !e) notes.push('The integration needs a passing smoke evaluation to close. Arrange that check before starting.');
    if (i === 'synthesis') notes.push('Synthesis needs existing parent candidates.' + (p === 'rule_table' && d !== 'delegated' ? ' The default synthesis exit rule switches the decision to unanimity.' : ''));
    if (p === 'rule_table' && i === 'negotiation' && scored.includes(d)) notes.push('The negotiation rule goes directly to a decision. Arrange independent evidence separately.');
    return notes;
  }

  function interactionFit(s) {
    const { topology: t, interaction: i, control_policy: p } = s;
    const open = ['mesh', 'blackboard'].includes(t) || (t === 'hybrid' && s.subgraphs);
    const lead = t === 'star' || t === 'hierarchy';
    if ((t === 'singleton' && s.count > 1) || (t === 'hybrid' && !s.subgraphs)) return 'Resolve the topology settings to see which connections are available.';
    if (privateWork.includes(i)) {
      if (t === 'isolated') return 'The agents need only their own work to submit an entry. Isolation keeps competing ideas private until you open a review or request an independent assessment.';
      if (t === 'singleton') return 'One agent can publish a submission. A later peer review would need another agent, even if the decision itself needs no votes.';
      return 'The interaction asks each agent for its own solution. The topology still allows communication, so choose Isolated to enforce privacy during this phase.';
    }
    if (t === 'isolated') return 'This interaction needs access to other agents or their work. Isolation blocks both. A different decision rule cannot restore those permissions.';
    if (i === 'delegation') {
      if (lead) return 'Workers can claim tasks from the lead and the lead can read their results. Workers do not need access to one another’s drafts.' + (p === 'rule_table' ? ' The rule table then asks that same lead to combine the parts.' : '');
      if (open) return 'The lead posts tasks on the shared board. Workers can claim those tasks and see each other’s results. Delegation assigns roles even without a central messaging hub.';
      return 'The lead needs to post tasks and workers need to claim them. A direct message alone cannot resolve a delegated task.';
    }
    if (i === 'peer_review' || i === 'synthesis' || i === 'deliberation') {
      if (open) return 'Everyone can read the same submissions. Agents can ' + ({ peer_review: 'approve or challenge the current revision', synthesis: 'combine earlier contributions', deliberation: 'critique each other’s proposals' })[i] + ' without private messages.';
      if (lead) return 'The lead can inspect workers’ submissions. Workers cannot inspect the lead’s work. A shared board can open the same revision to everyone.';
      return 'Review permissions determine which submissions each agent can use. Select Reviews on the map to check who can inspect the same work.';
    }
    return open
      ? 'Agents can use the same board for ' + ({ negotiation: 'offers and responses', adversarial_reasoning: 'counterexamples and rebuttals', emergent: 'role announcements and claims', blackboard_collaboration: 'task claims and integration updates' })[i] + '. Private messages are optional.'
      : 'This interaction depends on board access. Check who can write to the required topics before relying on the phase to complete.';
  }

  function status(s) {
    const checks = diagnostics(s);
    if (checks.some(x => x.level === 'error')) return ['error', 'Blocked'];
    if (checks.length || guidance(s).length) return ['warn', 'Check setup'];
    return ['ok', 'Compatible'];
  }

  function walkthrough(s) {
    const { count: n, topology: t, interaction: i, decision: d, control_policy: p, evaluator: e } = s;
    const steps = [];
    let graph = t;
    let rule = d;
    const add = (name, symbol, title, body) => steps.push({ name, symbol, title, body, graph });
    const interaction = catalog.interaction[i];
    const leadText = t === 'star' ? 'Only the lead can reach every worker directly. ' : t === 'hierarchy' ? 'The root directs the team through its reporting lines. ' : 'The first agent acts as lead. ';
    const first = i === 'delegation' ? leadText + 'The lead posts tasks on the board. Workers claim them and publish a result for each task.' : interaction[2];
    add(interaction[4], interaction[3], interaction[0], first);

    if (p === 'none') {
      add('Your call', 'person', 'You choose the next action', 'No policy reacts to phase completion. You can switch the topology, ask for a review or request ' + label('decision', d).toLowerCase() + ' as the decision rule.');
      add('Finish manually', 'flag', 'You end the run', 'You can preserve the results or terminate with a chosen candidate. Truth wins and satisficing still require independent verification for acceptance.');
      return steps;
    }
    if ((p === 'static' && !s.script) || (p === 'hybrid' && !core.includes(i))) {
      add('Wait', 'pause', 'No built-in next step', p === 'static' ? 'Add a phase script to specify what to do on exit.' : 'The standard hybrid rules do not handle this phase exit. An allowed proposal or a custom rule can move the run forward.');
      return steps;
    }

    const review = (reason, author = false) => {
      graph = 'blackboard';
      add('Peer review', 'eye', 'Review on a shared blackboard', reason + ' ' + (author ? 'Everyone, including the author, must approve the combined revision with no open objections.' : 'By default all non-author peers must approve the same revision with no open objections.'));
    };
    const evaluate = () => add('Evaluate', 'shield', 'Request independent evidence', e ? 'The policy asks for an artifact evaluation. The evaluator reports scores and whether the current revisions meet the constraints.' : 'This rule requests an artifact evaluation. A result must arrive before the automatic decision can run.');

    if (p === 'static') {
      if (e) evaluate();
    } else if (p === 'hybrid' || (core.includes(i) && e && d !== 'none')) {
      if (i !== 'peer_review') review('The built-in rules open all submissions for shared review.');
      evaluate();
      if (!e) return steps;
    } else if (i === 'delegation') {
      add('Synthesize', 'merge', 'The lead combines the results', 'Workers solved different parts of the task. Once every task is resolved, the rule table asks the lead to publish one integrated candidate citing all the parts.');
      if (votes.includes(d)) review('The vote needs a common proposal, so the policy opens the lead’s synthesis to the whole team.', true);
      if (scored.includes(d)) evaluate();
    } else if (i === 'competition' || i === 'adversarial_reasoning') {
      if (scored.includes(d)) evaluate();
      else if (votes.includes(d) || (i === 'competition' && d === 'argument_based')) review('The policy brings the entries together for peer review.');
    } else if (i === 'negotiation' && votes.includes(d)) {
      review('The policy asks peers to confirm the compromise before voting.');
    } else if (i === 'emergent') {
      add('Proposal', 'branch', 'Agents choose how to proceed', 'The rule table follows the agent’s request. A decision can happen directly, or an artifact evaluation can supply evidence first.');
    } else if (i === 'independent_exploration' || (i === 'deliberation' && !['argument_based', 'agentic_subrun'].includes(d))) {
      review('The rule table switches to a shared board so peers can assess the work together.');
    } else if (i === 'synthesis' && d !== 'delegated') {
      rule = 'unanimity';
      add('Peer review', 'eye', 'Switch to unanimity', 'The synthesis exit rule replaces the starting decision with unanimity. Everyone, including the author, reviews the combined candidate on the current topology.');
    }

    const dec = catalog.decision[rule];
    const why = {
      majority: 'With ' + n + ' voters, at least ' + (Math.floor(n / 2) + 1) + ' approvals are needed. A tie for first leaves the choice open.',
      weighted: 'With ' + (n + Number(s.weights)) + ' total weight, the leader must exceed ' + ((n + Number(s.weights)) / 2) + ' and avoid a tie.',
      delegated: i === 'delegation' ? 'The lead is also the delegate. Its unique integrated answer can qualify without a separate team vote.' : dec[2],
      pareto: dec[2] + ' This example uses the default composite score.',
      unanimity: 'All ' + n + ' voters must approve the same current revision with no unresolved objections.'
    };
    add(dec[4], dec[3], dec[0] + ' decision', why[rule] || dec[2]);
    if (rule !== 'none') add('Finish', 'flag', 'If a candidate wins', 'An accepted decision prompts the policy to propose termination with the winning candidate. In supervised mode you review the proposal before the run ends.');
    else add('No winner', 'layers', 'Keep the alternatives', p === 'rule_table' ? 'The decision returns no winner. The rule table proposes escalation so a human can review the preserved alternatives.' : 'No accepted decision triggers termination. The candidates remain available.');
    return steps;
  }

  function fallback(s) {
    const { control_policy: p, decision: d, interaction: i, evaluator: e } = s;
    if (p === 'none') return 'You control the next move. You can change the decision rule or keep all candidates and end the run.';
    if (p === 'static') return s.script ? 'The final scripted step resets after rejection. A later phase exit can request a new decision.' : 'Without a phase script there is no automatic decision or termination.';
    if (p === 'hybrid' || (core.includes(i) && e && d !== 'none')) return 'These built-in rules stop automatically only on acceptance. A failed decision has no built-in retry rule.';
    if (i === 'synthesis' && d !== 'delegated') return 'The starting rule changes to unanimity. A failed vote can escalate or trigger another synthesis, depending on the phase count.';
    if (core.includes(i) && d !== 'none') return 'An early failed decision can trigger synthesis. ' + (d === 'delegated' ? 'The delegate gets the combined result.' : 'The team reviews the combined result under unanimity.') + ' A later failure can escalate to a human.';
    return 'An unresolved decision triggers escalation. A human can inspect the preserved alternatives and choose how to continue.';
  }

  function stop() {
    clearInterval(timer);
    timer = null;
  }

  function drawWalk() {
    const blocked = status(state)[0] === 'error';
    const steps = walkthrough(state);
    if (step >= steps.length) step = 0;
    const item = steps[step];
    $('walk').innerHTML = blocked
      ? '<h2>Run walkthrough</h2><p style="margin-top:10px">Resolve the launch blockers above to see this run step by step.</p>'
      : `<div class="exp-row"><h2>Run walkthrough</h2>
          <button class="exp-btn exp-primary" id="exp-play">${icon(timer ? 'pause' : 'play', 13)}${timer ? 'Pause' : step === steps.length - 1 ? 'Replay' : 'Play'}</button></div>
        <div class="exp-track">${steps.map((x, k) => `${k ? '<span class="exp-arrow">' + icon('arrow', 18) + '</span>' : ''}
          <button class="exp-step ${k === step ? 'current' : ''}" data-step="${k}" aria-pressed="${k === step}">${icon(x.symbol, 22)}${x.name}</button>`).join('')}</div>
        <div class="exp-story" aria-live="polite"><h3><span class="exp-counter">Step ${step + 1} of ${steps.length}</span>${item.title}</h3><p>${item.body}</p></div>`;
  }

  function showStep(k) {
    step = k;
    focusAgent = null;
    const active = document.activeElement;
    const keep = active && active.closest('#exp-walk') ? (active.id ? '#' + active.id : '[data-step="' + active.dataset.step + '"]') : null;
    drawWalk();
    drawMap();
    if (keep) root.querySelector(keep)?.focus({ preventScroll: true });
  }

  $('walk').onclick = event => {
    const b = event.target.closest('button');
    if (!b) return;
    if (b.id === 'exp-play' && !timer) {
      const end = walkthrough(state).length - 1;
      timer = setInterval(() => {
        if (step + 1 >= end) stop();
        showStep(step + 1);
      }, 4500);
      showStep(step === end ? 0 : step);
    } else {
      stop();
      showStep(b.id === 'exp-play' ? step : Number(b.dataset.step));
    }
  };

  function links(s, t, mode) {
    const edges = [];
    for (let a = 0; a < s.count; a++) {
      for (let b = 0; b < s.count; b++) {
        if (a === b) continue;
        const review = mode === 'reviews';
        const allowed = {
          star: a === 0 || (!review && b === 0),
          hierarchy: a === 0 || (!review && b === 0),
          mesh: true,
          blackboard: review,
          isolated: false,
          singleton: false,
          linear: review ? a === b + 1 : b === a + 1,
          sparse: b === (a + 1) % s.count || (review && a === (b + 1) % s.count),
          hybrid: s.subgraphs && (review || a === 0 || b === 0)
        };
        if (allowed[t]) edges.push([a, b]);
      }
    }
    return edges;
  }

  const smallMap = matchMedia('(max-width:600px)');

  function positions(t, n, w, h) {
    const small = smallMap.matches;
    const cx = w / 2;
    const cy = h / 2 - 9;
    const row = (k, total) => total <= 1 ? cx : cx + (k - (total - 1) / 2) * Math.min(155, (w - 128) / (total - 1));
    if (n === 1) return [[cx, cy]];
    if (t === 'linear') return Array.from({ length: n }, (_, k) => small ? [cx, 55 + k * 116] : [row(k, n), cy]);
    if (t === 'hierarchy') {
      return [
        [cx, 65],
        ...Array.from({ length: n - 1 }, (_, k) => small && n > 4
          ? [row(k % 3, Math.min(3, n - 1 - 3 * Math.floor(k / 3))), 220 + Math.floor(k / 3) * 139]
          : [row(k, n - 1), h - 77])
      ];
    }
    const center = ['star', 'hybrid'].includes(t);
    const total = n - Number(center);
    const radiusX = small ? 165 : total === 2 ? 195 : total <= 4 ? 222 : 266;
    const radiusY = small ? 164 : 107;
    const points = Array.from({ length: total }, (_, k) => {
      if (total === 1) return [cx + radiusX, cy];
      const start = total === 4 ? Math.PI * 1.25 : total % 2 ? -Math.PI / 2 : -Math.PI;
      const angle = start + (2 * Math.PI * k) / total;
      return [cx + Math.cos(angle) * radiusX, cy + Math.sin(angle) * radiusY];
    });
    if (center) {
      if (total === 1) return [[cx - radiusX * 0.65, cy], [cx + radiusX * 0.65, cy]];
      points.unshift([cx, cy]);
    }
    return points;
  }

  function bot(x, y, index, lead, name, dim) {
    const big = lead ? 1.18 : 1;
    const color = lead ? 'var(--accent)' : 'var(--ink)';
    const width = name.length * 7.7 + 19;
    return `<g transform="translate(${x} ${y})" class="exp-bot ${focusAgent === index ? 'selected' : ''}" opacity="${dim ? 0.38 : 1}" tabindex="0" role="button" aria-label="Inspect ${name}" aria-pressed="${focusAgent === index}" data-agent="${index}">
      <g transform="scale(${big})">
        ${lead ? '<circle r="47" fill="var(--accent)" opacity=".065"/><circle r="39" fill="var(--accent-soft)" stroke="#f19365"/>' : ''}
        <circle r="30" fill="#fff" stroke="${lead ? 'var(--signal)' : '#d1d2cd'}" stroke-width="1.6" filter="url(#exp-shadow)" class="ring"/>
        <path d="M0 -10v-6" stroke="${color}" stroke-width="2.3"/><circle cy="-16" r="2.6" fill="${color}"/>
        <rect x="-18" y="-3" width="36" height="10" rx="3.7" fill="${color}"/>
        <rect x="-15" y="-10" width="30" height="23" rx="8" fill="${lead ? 'url(#exp-violet)' : 'url(#exp-slate)'}" stroke="white" stroke-width="1.25"/>
        <path d="M-5 -1v5M5 -1v5" stroke="white" stroke-width="3.5" stroke-linecap="round"/>
      </g>
      <g transform="translate(0 ${lead ? 53 : 46})"><rect x="${-width / 2}" y="-12" width="${width}" height="24" rx="7" fill="${lead ? 'var(--accent)' : '#fbfbf8'}"/>
        <text text-anchor="middle" fill="${lead ? 'white' : 'var(--ink)'}" y="5">${escHtml(name)}</text>
      </g>
    </g>`;
  }

  function drawMap() {
    const s = state;
    const steps = walkthrough(s);
    const t = (steps[step] || steps[0]).graph;
    const n = s.count;
    const lead = hasLead(s);
    const small = smallMap.matches;
    const w = small ? 458 : 800;
    const h = small ? (t === 'linear' ? n * 116 + 24 : 510) : 346;
    const board = t === 'blackboard' && layer === 'messages' && n > 1;
    const edges = links(s, t, layer);
    const points = positions(t, n, w, h);
    const isLead = k => lead && k === 0;
    const ids = agents(s);
    const name = k => {
      const id = ids[k];
      return isLead(k) ? id + ' (Lead)' : id;
    };
    const [level, msg] = status(s);

    $('mapTitle').textContent = label('topology', t) + ' topology';
    $('status').className = 'exp-status ' + (level === 'ok' ? '' : level);
    $('status').innerHTML = icon(level, 14) + msg;
    for (const key of ['messages', 'reviews']) $(key).setAttribute('aria-pressed', layer === key);
    const full = $('map').classList.contains('full');
    $('expand').innerHTML = icon(full ? 'close' : 'expand', 16);
    $('expand').title = full ? 'Close expanded map' : 'Expand map';
    $('expand').setAttribute('aria-label', $('expand').title);

    const reachable = edges.filter(([a]) => a === focusAgent).map(([, b]) => b);
    const mutual = (a, b) => edges.some(([src, dst]) => src === b && dst === a);
    let two = false;
    let one = false;

    const line = (a, b, shared = false) => {
      const double = !shared && mutual(a, b);
      if (double && a > b) return '';
      if (double) two = true;
      else if (!shared) one = true;
      const [x, y] = points[a];
      const [u, v] = shared ? [w / 2, h / 2 - 9] : points[b];
      const len = Math.hypot(u - x, v - y) || 1;
      const dx = (u - x) / len;
      const dy = (v - y) / len;
      const start = isLead(a) ? 43 : 36;
      const end = shared ? 43 : isLead(b) ? 43 : 36;
      const d = `M ${x + dx * start} ${y + dy * start} L ${u - dx * end} ${v - dy * end}`;
      const dim = focusAgent !== null && a !== focusAgent && (!double || b !== focusAgent);
      const dense = edges.length > 18 && focusAgent === null;
      const moving = !dense && !dim && !shared && !matchMedia('(prefers-reduced-motion: reduce)').matches;
      return `<g opacity="${dim ? 0.1 : dense ? 0.55 : 1}"><path d="${d}" stroke="#f19365" stroke-width="1.6" fill="none"
        ${shared ? 'stroke-dasharray="5 5"' : 'marker-end="url(#exp-tip)"'} ${double ? 'marker-start="url(#exp-tip)"' : ''}/>
        ${moving ? `<circle r="4.3" fill="var(--signal)" stroke="white" stroke-width="1.3"><animateMotion path="${d}" begin="-${(a + b) * 0.59}s" dur="${double ? 6 : 3}s" ${double ? 'keyPoints="0;1;0" keyTimes="0;0.5;1" calcMode="linear"' : ''} repeatCount="indefinite"/></circle>` : ''}</g>`;
    };

    const lines = board ? points.map((_, k) => line(k, -1, true)).join('') : edges.map(([a, b]) => line(a, b)).join('');
    $('graph').innerHTML = `<svg viewBox="0 0 ${w} ${h}" role="group" aria-label="${label('topology', t)} ${layer} map">
      <defs>
        <marker id="exp-tip" markerWidth="7" markerHeight="7" refX="5" refY="3" orient="auto-start-reverse"><path d="M1 1L5 3 1 5" stroke="var(--signal)" stroke-width="1.15" stroke-linecap="round" fill="none"/></marker>
        <filter id="exp-shadow" x="-35%" y="-35%" width="170%" height="180%"><feDropShadow dx="0" dy="3" stdDeviation="3" flood-color="var(--ink)" flood-opacity=".12"/></filter>
        <linearGradient id="exp-slate" x2="0" y2="1"><stop stop-color="#555751"/><stop offset="1" stop-color="var(--ink)"/></linearGradient>
        <linearGradient id="exp-violet" x2="0" y2="1"><stop stop-color="var(--signal)"/><stop offset="1" stop-color="var(--accent)"/></linearGradient>
      </defs>${lines}
      ${board ? `<g transform="translate(${w / 2} ${h / 2 - 9})"><rect x="-43" y="-26" width="86" height="52" rx="10" fill="var(--accent-soft)" stroke="#f19365"/><text fill="var(--accent)" font-size="15" font-weight="600" y="5" text-anchor="middle">Board</text></g>` : ''}
      ${points.map(([x, y], k) => bot(x, y, k, isLead(k), name(k), !board && focusAgent !== null && focusAgent !== k && !reachable.includes(k))).join('')}</svg>`;

    const legend = layer === 'reviews' ? 'Reviewer to author' : 'One-way message';
    $('legend').innerHTML = (two ? `<span>${icon('both')} ${layer === 'reviews' ? 'Mutual review' : 'Two-way messaging'}</span>` : '') +
      (one ? `<span>${icon('arrow')} ${legend}</span>` : '') +
      (!edges.length ? `<span>${icon(board ? 'layers' : 'minus')} ${board ? 'Shared board only' : layer === 'reviews' ? 'No peer reviews' : 'No direct messages'}</span>` : '') +
      `<span>${icon('cursor', 15)} Select an agent to inspect</span>`;

    $('inspect').hidden = focusAgent === null;
    if (focusAgent !== null) {
      const peers = reachable.map(name).join(', ') || 'No peers';
      const entry = s.roster[focusAgent];
      const meta = entry ? `${escHtml(entry.harness)} · ${escHtml(entry.model || 'default')} · effort: ${escHtml(entry.effort)}` : '';
      $('inspect').innerHTML = `<div class="exp-row"><b>${escHtml(name(focusAgent))}${meta ? ' · ' + meta : ''}</b><button aria-label="Close inspector">${icon('close')}</button></div>
        <p>${layer === 'messages' ? 'Can message' : 'Can review work by'} — ${escHtml(peers)}. ${catalog.topology[t][2]}</p>`;
    }
  }

  function selectAgent(k) {
    if (timer) { stop(); drawWalk(); }
    focusAgent = focusAgent === k ? null : k;
    drawMap();
    root.querySelector('[data-agent="' + k + '"]')?.focus({ preventScroll: true });
  }

  $('graph').onclick = event => {
    const node = event.target.closest('[data-agent]');
    if (node) selectAgent(Number(node.dataset.agent));
  };
  $('graph').onkeydown = event => {
    if ([' ', 'Enter'].includes(event.key)) {
      event.preventDefault();
      event.target.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    }
  };
  $('inspect').onclick = event => { if (event.target.closest('button')) selectAgent(focusAgent); };
  for (const key of ['messages', 'reviews']) $(key).onclick = () => { layer = key; drawMap(); };
  $('expand').onclick = () => { $('map').classList.toggle('full'); drawMap(); };
  smallMap.addEventListener('change', drawMap);

  function help(key) {
    return `<button class="exp-help" data-exp-help="${key}" aria-label="About ${dimensions[key]?.[0] || key}" title="${dimensions[key]?.[1] || 'Learn more'}">${icon('help', 14)}</button>`;
  }

  function toggle(key, title, description) {
    return `<div class="exp-toggle"><div><div class="exp-label">${title}${help(key)}</div>
      <p>${description}</p></div><button role="switch" aria-label="${title}" aria-checked="${state[key]}" data-toggle="${key}" class="exp-switch"></button></div>`;
  }

  function drawSettings() {
    const s = state;
    const errors = diagnostics(s).filter(d => d.level === 'error');
    const field = key => {
      const [name, short, , symbol] = catalog[key][s[key]];
      const description = key === 'decision' && s.decision === 'weighted'
        ? (s.weights ? 'Agent 1 has weight 2. Everyone else has 1.' : 'Every voter has weight 1 until you set weights.')
        : short;
      return `<div class="exp-field"><div class="exp-label" id="exp-label-${key}">${dimensions[key][0]}${help(key)}</div>
        <button class="exp-control ${errors.some(d => d.key === key) ? 'invalid' : ''}" id="exp-field-${key}" data-field="${key}" aria-haspopup="true" aria-expanded="false" aria-label="${dimensions[key][0]}, ${name}">${icon(symbol, 19)}${name}${icon('down', 16)}</button><p>${description}</p></div>`;
    };
    $('settings').innerHTML = `<header class="exp-row"><h2 class="exp-group">${icon('sliders', 20)}Configuration</h2>
      <button class="exp-subtle" id="exp-reset">${icon('reset', 15)}Reset</button></header>
      <div class="exp-agents exp-row"><div class="exp-label">Agents${help('agents')}</div><div class="exp-stepper">
        <button aria-label="Remove agent" data-count="-1" ${s.count === 1 ? 'disabled' : ''}>${icon('minus', 15)}</button>
        <b aria-live="polite">${s.count}</b><button aria-label="Add agent" data-count="1" ${s.count === 7 ? 'disabled' : ''}>${icon('plus', 15)}</button>
      </div></div>
      ${Object.keys(dimensions).map(field).join('')}
      ${toggle('evaluator', 'Independent evaluator', s.evaluator ? 'Document checks enabled' : 'Score and verify candidates')}
      ${s.topology === 'hybrid' ? toggle('subgraphs', 'Example subgraphs', 'Star messages and a shared board') : ''}
      ${s.decision === 'weighted' ? toggle('weights', 'Custom weights', 'Double the first agent’s vote') : ''}
      ${s.control_policy === 'static' ? toggle('script', 'Example phase script', 'Decide after the opening phase') : ''}`;
  }

  function drawNotes() {
    const s = state;
    const checks = diagnostics(s);
    const errors = checks.filter(x => x.level === 'error');
    const notes = guidance(s);
    const items = errors.length ? errors : checks;

    $('issues').innerHTML = items.map((item, k) => `<div class="exp-notice exp-${item.level}">${icon(item.level, 19)}<div>
      <h3>${item.level === 'error' ? 'Launch blocked' : 'Planner note'}</h3>
      <p>${item.message}</p>${item.key ? `<button class="exp-btn" data-fix="${k}">${item.fix}</button>` : ''}</div></div>`).join('') +
      (!errors.length && notes.length ? `<div class="exp-notice exp-warn">${icon('warn', 19)}<div><h3>During the run</h3>${notes.map(note => '<p>' + note + '</p>').join('')}</div></div>` : '');

    $('issues').onclick = event => {
      const b = event.target.closest('[data-fix]');
      if (b) {
        const item = items[b.dataset.fix];
        change({ [item.key]: item.value });
      }
    };

    drawRoster();
  }

  function drawRoster() {
    const s = state;
    const lead = hasLead(s);
    $('details').innerHTML = `
      <div class="exp-row exp-roster-head">
        <div>
          <h2>Agents · LLMs, efforts &amp; harnesses</h2>
          <p class="exp-roster-sub">Configure each agent’s harness, model, and reasoning effort. Changes sync live with the map and <b>View config</b> JSON.</p>
        </div>
        <div class="exp-group">
          <button class="exp-btn" id="exp-roster-reset" type="button">${icon('reset', 14)}Defaults</button>
          <button class="exp-btn exp-primary" id="exp-roster-add" type="button" ${s.roster.length >= 7 ? 'disabled' : ''}>${icon('plus', 15)}Add agent</button>
        </div>
      </div>
      <datalist id="exp-model-list">${modelSuggestions.map(m => `<option value="${escHtml(m)}"></option>`).join('')}</datalist>
      <div class="exp-roster-list">
        ${s.roster.map((agent, idx) => `
          <div class="exp-roster-row" data-roster-idx="${idx}">
            <label class="exp-roster-field">
              <span>Agent ID ${lead && idx === 0 ? '<em>(Lead)</em>' : ''}</span>
              <input type="text" data-roster-field="agent_id" value="${escHtml(agent.agent_id)}" placeholder="agent-${idx + 1}" aria-label="Agent ${idx + 1} ID">
            </label>
            <label class="exp-roster-field">
              <span>Harness</span>
              <select data-roster-field="harness" aria-label="Agent ${idx + 1} harness">
                ${harnessOptions.map(h => `<option value="${h}" ${agent.harness === h ? 'selected' : ''}>${h}</option>`).join('')}
              </select>
            </label>
            <label class="exp-roster-field exp-roster-model">
              <span>Model (LLM)</span>
              <input type="text" list="exp-model-list" data-roster-field="model" value="${escHtml(agent.model)}" placeholder="model id" aria-label="Agent ${idx + 1} model">
            </label>
            <label class="exp-roster-field">
              <span>Effort</span>
              <select data-roster-field="effort" aria-label="Agent ${idx + 1} effort">
                ${effortOptions.map(ef => `<option value="${ef}" ${agent.effort === ef ? 'selected' : ''}>${ef}</option>`).join('')}
              </select>
            </label>
            <button class="exp-square exp-roster-remove" type="button" data-roster-remove="${idx}" aria-label="Remove ${escHtml(agent.agent_id)}" title="Remove agent" ${s.roster.length <= 1 ? 'disabled' : ''}>${icon('close', 15)}</button>
          </div>
        `).join('')}
      </div>
      <div class="exp-roster-foot">
        <span>Showing ${s.roster.length} of 7 max agents.</span>
        <button class="exp-try" id="exp-open-config" type="button">Inspect live JSON in View config ${icon('arrow', 15)}</button>
      </div>
    `;
  }

  $('details').addEventListener('click', event => {
    const addBtn = event.target.closest('#exp-roster-add');
    if (addBtn && state.roster.length < 7) {
      const next = [...cloneRoster(state.roster), nextDefaultAgent(state.roster)];
      change({ roster: next });
      return;
    }
    const resetBtn = event.target.closest('#exp-roster-reset');
    if (resetBtn) {
      change({ roster: cloneRoster(defaultRoster) });
      return;
    }
    const removeBtn = event.target.closest('[data-roster-remove]');
    if (removeBtn && state.roster.length > 1) {
      const idx = Number(removeBtn.dataset.rosterRemove);
      const next = cloneRoster(state.roster);
      next.splice(idx, 1);
      change({ roster: next });
      return;
    }
    if (event.target.closest('#exp-open-config')) {
      $('config').click();
    }
  });

  function handleRosterInput(event) {
    const fieldEl = event.target.closest('[data-roster-field]');
    if (!fieldEl) return;
    const row = fieldEl.closest('[data-roster-idx]');
    if (!row) return;
    const idx = Number(row.dataset.rosterIdx);
    const key = fieldEl.dataset.rosterField;
    if (!state.roster[idx]) return;
    state.roster[idx][key] = fieldEl.value;
    drawMap();
  }

  $('details').addEventListener('input', handleRosterInput);
  $('details').addEventListener('change', handleRosterInput);

  function draw() {
    $('explorer').hidden = comparing;
    $('matrix').hidden = !comparing;
    $('explore').setAttribute('aria-pressed', !comparing);
    $('compare').setAttribute('aria-pressed', comparing);
    $('title').textContent = comparing ? 'Compatibility matrix' : 'Swarm explorer';
    $('subtitle').textContent = comparing
      ? 'Select a pairing to see its constraints and the resulting steps.'
      : 'Change the configuration to see how agents communicate, collaborate and decide.';
    drawSettings();
    drawNotes();
    drawMap();
    drawWalk();
    if (comparing) drawMatrix();
  }

  function change(patch) {
    stop();
    closeMenu();
    const next = { ...state, ...patch };
    if (patch.roster) {
      next.roster = cloneRoster(patch.roster);
      next.count = next.roster.length;
    } else if (patch.count !== undefined) {
      next.count = Math.max(1, Math.min(7, patch.count));
      next.roster = syncRosterToCount(state.roster, next.count);
    }
    state = next;
    step = 0;
    focusAgent = null;
    draw();
  }

  function switchView(isMatrix) {
    stop();
    closeMenu();
    comparing = isMatrix;
    draw();
  }

  $('explore').onclick = () => switchView(false);
  $('compare').onclick = () => switchView(true);

  const menu = $('menu');
  let opener = null;

  function closeMenu(focus = false) {
    menu.hidden = true;
    if (opener) {
      opener.setAttribute('aria-expanded', 'false');
      if (focus) opener.focus({ preventScroll: true });
    }
    opener = null;
  }

  function choose(field, button) {
    if (opener === button) { closeMenu(); return; }
    closeMenu();
    opener = button;
    const existing = diagnostics(state);
    const existingNotes = guidance(state);
    menu.innerHTML = Object.entries(catalog[field]).map(([id, [name, short, , symbol]]) => {
      const candidate = { ...state, [field]: id };
      const checks = diagnostics(candidate);
      const issue = checks.find(x => x.level === 'error' && (!existing.some(y => y.code === x.code) || x.key === field || id === state[field])) ||
        checks.find(x => !existing.some(y => y.code === x.code));
      const note = guidance(candidate).find(item => !existingNotes.includes(item));
      const summary = {
        evaluator_required_for_decision: 'Requires an independent evaluator.',
        isolated_incompatible_interaction: 'Isolated agents cannot coordinate in this phase.',
        blackboard_collab_needs_shared_board: 'Requires a shared board.',
        hybrid_missing_subgraphs: 'Choose subgraphs to enable this topology.',
        delegation_with_vote_decision: candidate.control_policy === 'rule_table' ? 'Adds synthesis and shared review before the vote.' : 'Arrange a joint review before voting.',
        restricted_topology_with_vote_decision: 'Voters have limited access to peer submissions.',
        weighted_missing_weights: 'All voters have equal weight by default.',
        argument_based_without_argumentation: 'Agents need to post arguments explicitly.',
        sparse_default_ring: 'Uses a one-way ring by default.'
      };
      let hint = issue ? (issue.level === 'error' ? 'Blocked · ' : 'Note · ') + (summary[issue.code] || issue.message) : note;
      const valid = !checks.some(x => x.level === 'error');
      if (valid && !hint && field !== 'topology') hint = walkthrough(candidate).map(x => x.name).join(' → ');
      if (valid && !hint && existing.some(x => x.level === 'error')) hint = 'Clears launch blockers';
      return `<button class="exp-option ${state[field] === id ? 'chosen' : ''}" data-choice="${id}">
        ${icon(symbol, 18)}<span>${name}<p>${short}</p>${hint ? `<strong class="exp-${issue?.level || (note ? 'warn' : 'accent')}">${hint}</strong>` : ''}</span>
        ${state[field] === id ? icon('check') : ''}</button>`;
    }).join('');

    const rect = button.getBoundingClientRect();
    menu.dataset.anchor = rect.top;
    const width = Math.min(398, innerWidth - 24);
    const below = innerHeight - rect.bottom - 12;
    const above = rect.top - 12;
    const down = below >= 345 || below > above;
    const height = Math.min(470, Math.max(above, below) - 6);
    Object.assign(menu.style, {
      left: Math.max(12, Math.min(innerWidth - width - 12, rect.left)) + 'px',
      width: width + 'px',
      maxHeight: height + 'px',
      top: down ? rect.bottom + 5 + 'px' : 'auto',
      bottom: down ? 'auto' : innerHeight - rect.top + 5 + 'px'
    });
    menu.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    const chosen = menu.querySelector('.chosen');
    if (chosen) {
      chosen.focus({ preventScroll: true });
      menu.scrollTop = Math.max(0, chosen.offsetTop - 85);
    }
    menu.onclick = event => {
      const option = event.target.closest('[data-choice]');
      if (option) {
        change({ [field]: option.dataset.choice });
        $('field-' + field)?.focus({ preventScroll: true });
      }
    };
  }

  menu.onkeydown = event => {
    if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const options = [...menu.children];
      const index = options.indexOf(document.activeElement);
      const target = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (index + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
      options[target].focus();
    }
  };

  document.addEventListener('pointerdown', e => {
    if (!menu.hidden && !menu.contains(e.target) && (!opener || !opener.contains(e.target))) closeMenu();
  });
  document.addEventListener('focusin', e => {
    if (!menu.hidden && !menu.contains(e.target) && (!opener || !opener.contains(e.target))) closeMenu();
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !$('dialog').open) {
      if (!menu.hidden) closeMenu(true);
      else if ($('map').classList.contains('full')) $('expand').click();
      else if (!comparing && focusAgent !== null) selectAgent(focusAgent);
    }
  });
  window.addEventListener('resize', () => closeMenu());
  window.addEventListener('scroll', () => {
    if (opener && Math.abs(opener.getBoundingClientRect().top - Number(menu.dataset.anchor)) > 3) closeMenu();
  }, { passive: true });

  $('settings').onclick = event => {
    const b = event.target.closest('button');
    if (!b) return;
    if (b.id === 'exp-reset') {
      layer = 'messages';
      change(preset(1));
      $('reset')?.focus({ preventScroll: true });
    }
    if (b.dataset.count) {
      change({ count: state.count + Number(b.dataset.count) });
      root.querySelector('[data-count="' + b.dataset.count + '"]')?.focus({ preventScroll: true });
    }
    if (b.dataset.toggle) {
      const key = b.dataset.toggle;
      change({ [key]: !state[key] });
      root.querySelector('[data-toggle="' + key + '"]')?.focus({ preventScroll: true });
    }
    if (b.dataset.field) choose(b.dataset.field, b);
  };

  const terms = {
    agents: ['Agents', 'Participants in a run. This diagram supports one to seven example agents. The actual harness takes its roster from your configuration.'],
    lead: ['Lead', 'The first agent in roster order leads unless configured otherwise. The lead can serve as hub, root, delegator, synthesizer and decision delegate.'],
    candidate: ['Candidate', 'A proposed solution. Publishing a new revision changes which approvals and evaluation results count.'],
    board: ['Blackboard', 'A place to post information and claim work. Several topologies allow some board access. The blackboard topology makes the board the main communication channel.'],
    evaluator: ['Independent evaluator', 'Checks artifacts and reports scores and constraint results. Enabling this example configures the built-in document evaluator. A policy still has to request an evaluation or use results supplied separately.'],
    subgraphs: ['Example subgraphs', 'Hybrid topology combines permissions. This example layers a star and a blackboard across the same roster, so only the hub and workers exchange direct messages but everyone can review.'],
    weights: ['Custom weights', 'In the example the first agent has two votes’ worth of weight and all others have one. Configure decision_config.weights to choose different values.'],
    script: ['Example phase script', 'The example static script decides on exit, evaluates first if enabled and proposes termination if accepted. There is no automatic peer review or lead synthesis in this script.'],
    approval: ['Approval mode', 'A separate permission gate. Supervised runs require your approval for structural proposals. Autonomous runs can apply them automatically.']
  };

  const dialog = $('dialog');

  function modal(title, html) {
    stop();
    drawWalk();
    closeMenu();
    dialog.innerHTML = `<header class="exp-row"><h2 id="exp-dialogTitle">${title}</h2><button class="exp-square" id="exp-dismiss" aria-label="Close">${icon('close')}</button></header>
      <div class="exp-content">${html}</div>`;
    $('dismiss').onclick = () => dialog.close();
    dialog.showModal();
    dialog.scrollTop = 0;
  }

  dialog.onclick = event => { if (event.target === dialog) dialog.close(); };

  function openGlossary(key) {
    if (terms[key]) {
      modal(terms[key][0], '<p>' + terms[key][1] + '</p>');
      return;
    }
    const keys = key ? [key] : Object.keys(dimensions);
    const entries = keys.map(field => `<section><h3 class="exp-section">${dimensions[field][0]}</h3><p>${dimensions[field][1]}</p>
      ${Object.entries(catalog[field]).map(([id, [name, short, long]]) => `<article class="exp-entry"><div class="exp-row"><h3>${name}</h3>
        <button class="exp-try" data-exp-use="${field}" data-exp-id="${id}">${state[field] === id ? 'Selected ' + icon('check', 15) : 'Try in explorer ' + icon('arrow', 15)}</button></div>
        <code>${id}</code><p>${short} ${long}</p></article>`).join('')}</section>`).join('');
    modal(key ? dimensions[key][0] : 'Glossary',
      (key ? '' : '<input id="exp-search" type="search" placeholder="Find a term or configuration key" aria-label="Search glossary">') +
      entries +
      (key ? '' : '<section><h3 class="exp-section">Other terms</h3>' + Object.values(terms).map(([name, desc]) => `<article class="exp-entry"><h3>${name}</h3><p>${desc}</p></article>`).join('') + '</section><p id="exp-empty" hidden>No matching terms.</p>'));
    if (!key) {
      $('search').focus();
      $('search').oninput = () => {
        const q = $('search').value.toLowerCase().trim();
        dialog.querySelectorAll('article').forEach(el => { el.hidden = !el.textContent.toLowerCase().includes(q); });
        dialog.querySelectorAll('section').forEach(el => { el.hidden = !el.querySelector('article:not([hidden])'); });
        $('empty').hidden = !!dialog.querySelector('section:not([hidden])');
      };
    }
  }

  document.addEventListener('click', event => {
    const b = event.target.closest('button');
    if (!b) return;
    if (b.dataset.expHelp) openGlossary(b.dataset.expHelp);
    if (b.dataset.expUse) {
      dialog.close();
      comparing = false;
      change({ [b.dataset.expUse]: b.dataset.expId });
      $('settings').scrollIntoView({ block: 'nearest' });
    }
    if (b.dataset.expExample) {
      dialog.close();
      comparing = false;
      layer = 'messages';
      change(preset(Number(b.dataset.expExample), state.roster));
    }
  });

  $('glossary').onclick = () => openGlossary();
  $('examples').onclick = () => modal('Load an example', examples.map(([name, description], k) =>
    `<button class="exp-option" data-exp-example="${k}">${icon(catalog.topology[examples[k][3]][3], 21)}<span>${name}<p>${description}</p></span>${icon('arrow')}</button>`).join(''));
  $('config').onclick = () => {
    const text = JSON.stringify(documentFor(state), null, 2);
    modal('Configuration preview', `<p>These are the initial settings for <code>swarm.json</code>, including your configured agents, harnesses, models, and effort levels.</p>
      <pre id="exp-json"></pre><div id="exp-checks"></div><button class="exp-btn exp-primary" id="exp-copy">${icon('copy')} Copy JSON</button>`);
    $('json').textContent = text;
    $('checks').innerHTML = diagnostics(state).map(x => `<div class="exp-entry"><code>${x.code}</code><p>${x.message}</p></div>`).join('');
    $('copy').onclick = async () => {
      try {
        await navigator.clipboard.writeText(text);
        $('copy').textContent = 'Copied';
      } catch {
        const selection = getSelection();
        selection.selectAllChildren($('json'));
        $('copy').textContent = document.execCommand('copy') ? 'Copied' : 'Selected · press Ctrl/Cmd + C';
      }
    };
  };

  const axes = [['interaction', 'topology'], ['decision', 'interaction'], ['decision', 'control_policy']];
  let pair = 0;

  function drawMatrix() {
    const [rows, cols] = axes[pair];
    const options = (set, current) => Object.entries(set).map(([id, [name]]) =>
      `<option value="${id}" ${String(current) === id ? 'selected' : ''}>${name}</option>`).join('');
    const fixed = Object.keys(dimensions).filter(k => k !== rows && k !== cols);
    const fields = {
      count: ['Agents', Object.fromEntries(Array.from({ length: 7 }, (_, k) => [k + 1, [k + 1]]))],
      evaluator: ['Evaluator', { false: ['Off'], true: ['On'] }],
      ...Object.fromEntries(fixed.map(key => [key, [dimensions[key][0], catalog[key]]]))
    };
    const sets = [];

    $('matrix').innerHTML = `<div class="exp-row"><h2>Compare options</h2>
        <select id="exp-axes" aria-label="Matrix dimensions">${options(axes.map(([a, b]) => [dimensions[a][0] + ' × ' + dimensions[b][0]]), pair)}</select></div>
      <div class="exp-fields">${Object.entries(fields).map(([key, [name, set]]) => `<label>${name}<select data-fixed="${key}">${options(set, state[key])}</select></label>`).join('')}</div>
      <div class="exp-legend"><span class="exp-ok">${icon('ok')}Compatible</span><span class="exp-warn">${icon('warn')}Allowed with notes</span><span class="exp-error">${icon('error')}Blocked</span></div>
      <div class="exp-scroll"><table aria-label="Setup compatibility"><thead><tr><th scope="col">${dimensions[rows][0]}</th>
        ${Object.values(catalog[cols]).map(([title]) => '<th scope="col">' + title + '</th>').join('')}</tr></thead>
      <tbody>${Object.entries(catalog[rows]).map(([r, [title]]) => `<tr><th scope="row">${title}</th>
        ${Object.keys(catalog[cols]).map(c => {
          const candidate = { ...state, [rows]: r, [cols]: c };
          const [level, msg] = status(candidate);
          const description = title + ' × ' + label(cols, c) + ' · ' + msg;
          const idx = sets.push(candidate) - 1;
          return `<td><button class="exp-${level}" data-cell="${idx}" aria-label="${description}" title="${description}">${icon(level, 17)}</button></td>`;
        }).join('')}</tr>`).join('')}</tbody></table></div><div class="exp-inspect" id="exp-pairing" aria-live="polite"></div>`;

    $('axes').onchange = event => {
      pair = Number(event.target.value);
      drawMatrix();
      $('axes').focus();
    };
    $('matrix').querySelectorAll('[data-fixed]').forEach(select => {
      select.onchange = () => {
        const key = select.dataset.fixed;
        change({ [key]: key === 'count' ? Number(select.value) : key === 'evaluator' ? select.value === 'true' : select.value });
        root.querySelector('[data-fixed="' + key + '"]')?.focus({ preventScroll: true });
      };
    });

    function preview(index) {
      const s = sets[index];
      $('matrix').querySelector('.picked')?.classList.remove('picked');
      $('matrix').querySelector('[data-cell="' + index + '"]')?.classList.add('picked');
      const notes = [...diagnostics(s).map(x => x.message), ...guidance(s)];
      $('pairing').innerHTML = `<div class="exp-row"><h3>${label(rows, s[rows])} × ${label(cols, s[cols])} · ${status(s)[1]}</h3>
        <button class="exp-btn exp-primary" id="exp-apply">Open in explorer ${icon('arrow')}</button></div>
        <p>${pair === 0 ? interactionFit(s) : catalog[rows][s[rows]][1] + ' ' + catalog[cols][s[cols]][1]}</p>
        ${notes.map(x => '<p>' + x + '</p>').join('')}
        ${status(s)[0] === 'error' ? '' : '<p><b>' + walkthrough(s).map(x => x.name).join(' → ') + '</b></p>'}`;
      $('apply').onclick = () => {
        comparing = false;
        change(s);
        root.scrollIntoView({ behavior: 'smooth', block: 'start' });
      };
    }

    $('matrix').onclick = event => {
      const b = event.target.closest('[data-cell]');
      if (b) {
        preview(Number(b.dataset.cell));
        $('pairing').scrollIntoView({ block: 'nearest' });
      }
    };

    const initialIdx = sets.findIndex(s => s[rows] === state[rows] && s[cols] === state[cols]);
    preview(initialIdx >= 0 ? initialIdx : 0);
  }

  draw();

  window.SwarmExplorer = {
    pause() {
      stop();
      closeMenu();
      drawWalk();
    }
  };
})();
