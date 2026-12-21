"""Conformance + completion-trigger contract tests for the M9 interaction protocols (M9-T2).

Each protocol must (1) pass the shared plugin conformance kit, (2) emit exactly one
`phase.exit_condition_met` once its arch §10.4 completion trigger holds, and (3) stay silent
while the trigger does not hold.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from swarmh.core.domain import (
    Actor,
    ActorKind,
    Emit,
    Event,
    EventId,
    PluginInterface,
    PluginKind,
    ProposedPrimitive,
    RunId,
)
from swarmh.core.kernel import validate_plugin_effects
from swarmh.plugins.interaction import (
    AdversarialReasoningPlugin,
    BlackboardCollaborationPlugin,
    CompetitionPlugin,
    DelegationPlugin,
    EmergentCoordinationPlugin,
    NegotiationPlugin,
    SynthesisPlugin,
    create_builtin_interaction_plugins,
)
from tests.contract.plugin_conformance import (
    assert_interaction_exit_condition,
    assert_plugin_conforms,
    make_plugin_context,
)

AGENTS = ["lead", "ada", "bo"]


def _ev(
    etype: str,
    payload: Mapping[str, Any],
    *,
    seq: int = 50,
    actor: str = "ada",
    kind: ActorKind = ActorKind.SWARM_AGENT,
    run: str = "run_m9_proto",
) -> Event:
    return Event(
        event_id=EventId(f"ev_{etype}_{seq}"),
        run_id=RunId(run),
        seq=seq,
        type=etype,
        timestamp="2026-12-07T18:00:00Z",
        actor=Actor(kind=kind, id=actor),
        payload=dict(payload),
    )


def _post(
    pid: str, topic: str, author: str, seq: int, *tags: str, body: str = ""
) -> dict[str, Any]:
    return {
        "post_id": pid,
        "topic": topic,
        "author_id": author,
        "at_seq": seq,
        "tags": list(tags),
        "body": body or f"{topic} by {author}",
    }


def _cand(
    cid: str, author: str, *, tree_commit: str | None = None, parents: list[str] | None = None
) -> dict[str, Any]:
    rev: dict[str, Any] = {"revision": 1, "summary": cid, "tree_commit": tree_commit}
    if parents is not None:
        rev["parent_candidate_ids"] = parents
    return {
        "candidate_id": cid,
        "author_id": author,
        "current_revision": 1,
        "tree_commit": tree_commit,
        "revisions": [rev],
        "approvals": {},
        "objections": [],
    }


def _state(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "aim": "Speed up the parser",
        "active_agents": list(AGENTS),
        "roster": {a: {"agent_id": a, "role": "lead" if a == "lead" else None} for a in AGENTS},
        "candidates": {},
        "hypotheses": {},
        "posts": [],
        "claims": {},
        "trees": {},
        "evaluations": {},
    }
    base.update(extra)
    return base


def _exits(effects: Any) -> list[Emit]:
    return [
        e for e in effects if isinstance(e, Emit) and e.event_type == "phase.exit_condition_met"
    ]


M9_PROTOCOLS = (
    "competition",
    "delegation",
    "blackboard_collaboration",
    "negotiation",
    "adversarial_reasoning",
    "synthesis",
    "emergent",
)


@pytest.mark.contract
def test_all_ten_arch_interaction_protocols_are_registered() -> None:
    ids = {p.id for p in create_builtin_interaction_plugins()}
    assert ids == {"independent_exploration", "deliberation", "peer_review", *M9_PROTOCOLS}


@pytest.mark.contract
@pytest.mark.parametrize(
    "plugin",
    [p for p in create_builtin_interaction_plugins() if p.id in M9_PROTOCOLS],
    ids=lambda p: p.id,
)
def test_m9_interaction_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.INTERACTION, initial_state=_state())


# --------------------------------------------------------------------------- delegation
DELEG_TASKS = [_post("p1", "task", "lead", 10, "t-parse"), _post("p2", "task", "lead", 11, "t-lex")]


@pytest.mark.contract
def test_delegation_completes_when_every_task_is_claimed_and_resolved_by_its_claimer() -> None:
    claims = {
        "t-parse": {"item_id": "t-parse", "claimer_id": "ada"},
        "t-lex": {"item_id": "t-lex", "claimer_id": "bo"},
    }
    cands = {"t-parse": _cand("t-parse", "ada"), "t-lex": _cand("t-lex", "bo")}
    exit_emit = assert_interaction_exit_condition(
        DelegationPlugin(),
        activation_config={},
        initial_state=_state(),
        trigger_state=_state(posts=DELEG_TASKS, claims=claims, candidates=cands),
        trigger_event=_ev("candidate.published", {"candidate_id": "t-lex"}, actor="bo"),
    )
    assert exit_emit.payload["reason"] == "all_delegated_tasks_resolved"
    assert exit_emit.payload["assignments"] == {"t-lex": "bo", "t-parse": "ada"}


@pytest.mark.contract
def test_delegation_stays_open_for_unclaimed_or_hijacked_tasks() -> None:
    plugin = DelegationPlugin()
    validate_plugin_effects(plugin.on_activate(make_plugin_context(_state()), {}))
    # bo resolved a task ada claimed: does not count.
    st = _state(
        posts=DELEG_TASKS,
        claims={
            "t-parse": {"item_id": "t-parse", "claimer_id": "ada"},
            "t-lex": {"claimer_id": "bo"},
        },
        candidates={"t-parse": _cand("t-parse", "bo"), "t-lex": _cand("t-lex", "bo")},
    )
    assert _exits(plugin.on_event(make_plugin_context(st), _ev("candidate.published", {}))) == []
    # Tasks posted by a non-delegator are not delegated tasks.
    st2 = _state(posts=[_post("p9", "task", "ada", 12, "t-x")])
    assert _exits(plugin.on_event(make_plugin_context(st2), _ev("blackboard.posted", {}))) == []


# --------------------------------------------------------------------------- competition
@pytest.mark.contract
def test_competition_needs_k_runnable_candidates_from_distinct_authors() -> None:
    plugin = CompetitionPlugin()
    validate_plugin_effects(plugin.on_activate(make_plugin_context(_state()), {"k": 2}))
    not_runnable = _state(
        candidates={
            "a1": _cand("a1", "ada", tree_commit="c1"),
            "a2": _cand("a2", "ada", tree_commit="c2"),
            "b1": _cand("b1", "bo"),
        }
    )
    assert (
        _exits(plugin.on_event(make_plugin_context(not_runnable), _ev("candidate.published", {})))
        == []
    )

    exit_emit = assert_interaction_exit_condition(
        CompetitionPlugin(),
        activation_config={"k": 2},
        initial_state=_state(),
        trigger_state=_state(
            candidates={
                "a1": _cand("a1", "ada", tree_commit="c1"),
                "b1": _cand("b1", "bo", tree_commit="c3"),
            }
        ),
        trigger_event=_ev("candidate.published", {"candidate_id": "b1"}, actor="bo"),
    )
    assert exit_emit.payload["candidate_ids"] == ["a1", "b1"]


# --------------------------------------------------------------------------- blackboard collab
TREES = {
    "integration": {"tree_id": "integration", "kind": "integration", "branch": "swarm/integration"},
    "t-ada": {
        "tree_id": "t-ada",
        "kind": "agent",
        "branch": "swarm/t-ada",
        "owner_agent_id": "ada",
    },
    "t-bo": {"tree_id": "t-bo", "kind": "agent", "branch": "swarm/t-bo", "owner_agent_id": "bo"},
}
CLAIMS = {
    "lexer": {"item_id": "lexer", "claimer_id": "ada"},
    "parser": {"item_id": "parser", "claimer_id": "bo"},
}


def _merge(source: str, seq: int) -> Event:
    return _ev(
        "tree.merged",
        {"tree_id": "integration", "status": "merged", "source_ref": source, "commit": f"m{seq}"},
        seq=seq,
        kind=ActorKind.SERVICE,
        actor="workspace_manager",
    )


@pytest.mark.contract
def test_blackboard_collaboration_requests_smoke_then_exits_only_after_it_passes() -> None:
    plugin = BlackboardCollaborationPlugin()
    st = _state(trees=TREES, claims=CLAIMS)
    ctx = make_plugin_context(st)
    validate_plugin_effects(plugin.on_activate(ctx, {}))

    assert list(plugin.on_event(ctx, _merge("swarm/t-ada", 20))) == []  # bo not merged yet
    effects = list(plugin.on_event(ctx, _merge("refs/heads/swarm/t-bo", 21)))
    assert _exits(effects) == []
    proposals = [e for e in effects if isinstance(e, ProposedPrimitive)]
    assert [p.primitive.name for p in proposals] == ["evaluation.request"]

    failed = _ev(
        "evaluation.completed",
        {"artifact": {"constraints_satisfied": {"integration": False}}},
        seq=22,
    )
    assert list(plugin.on_event(ctx, failed)) == []  # smoke already requested for this wave
    # A new merge after the smoke run invalidates it; a fresh pass is required.
    passed_early = _ev("evaluation.completed", {"artifact": {"passed": True}}, seq=23)
    plugin.on_event(ctx, _merge("swarm/t-ada", 24))
    assert _exits(plugin.on_event(ctx, passed_early)) == []

    passed = _ev("evaluation.completed", {"artifact": {"passed": True}}, seq=26)
    exits = _exits(plugin.on_event(ctx, passed))
    assert len(exits) == 1
    assert exits[0].payload["reason"] == "integration_smoke_passed"
    assert exits[0].payload["claimers"] == ["ada", "bo"]
    assert _exits(plugin.on_event(ctx, passed)) == []  # exactly once


@pytest.mark.contract
def test_blackboard_collaboration_without_workspace_uses_candidates_and_avoids_tree_tools() -> None:
    from swarmh.core.domain import AgentDirective

    plugin = BlackboardCollaborationPlugin()
    st = _state(claims=CLAIMS)
    ctx = make_plugin_context(st)
    act_effects = validate_plugin_effects(plugin.on_activate(ctx, {}))
    directives = [e for e in act_effects if isinstance(e, AgentDirective)]
    assert directives
    for d in directives:
        assert "tree.merge" not in d.text
        assert "candidate_publish" in d.text

    brief = plugin.brief_for(ctx, "ada", {})
    assert "tree_merge" not in brief["required_outputs"]
    assert "candidate_publish" in brief["required_outputs"]
    assert "tree_merge" not in brief["text"]

    # Partial approval (only bo approved; lead hasn't) does not exit yet.
    cand_partial = {
        **_cand("cand-1", "ada"),
        "current_revision": 1,
        "approvals": {"bo": {"actor_kind": "swarm_agent", "revision": 1}},
        "objections": [],
    }
    ctx_partial = make_plugin_context(_state(claims=CLAIMS, candidates={"cand-1": cand_partial}))
    assert _exits(plugin.on_event(ctx_partial, _ev("candidate.approved", {}, actor="bo"))) == []

    # Once all active peers approve with zero objections, phase exit triggers cleanly.
    cand_approved = {
        **cand_partial,
        "approvals": {
            "bo": {"actor_kind": "swarm_agent", "revision": 1},
            "lead": {"actor_kind": "swarm_agent", "revision": 1},
        },
    }
    ctx_done = make_plugin_context(_state(claims=CLAIMS, candidates={"cand-1": cand_approved}))
    exits = _exits(plugin.on_event(ctx_done, _ev("candidate.approved", {}, actor="lead")))
    assert len(exits) == 1
    assert exits[0].payload["reason"] == "blackboard_candidates_approved"
    assert exits[0].payload["candidate_id"] == "cand-1"


# --------------------------------------------------------------------------- negotiation
@pytest.mark.contract
def test_negotiation_reaches_compromise_on_latest_accept_stances() -> None:
    proposal = _post("prop1", "proposal", "ada", 10, "cand-a", body="Ship lexer now, parser next")
    exit_emit = assert_interaction_exit_condition(
        NegotiationPlugin(),
        activation_config={},
        initial_state=_state(),
        trigger_state=_state(
            candidates={"cand-a": _cand("cand-a", "ada")},
            posts=[
                proposal,
                _post("x1", "reject", "bo", 11, "prop1"),
                _post("x2", "accept", "lead", 12, "prop1"),
                _post("x3", "accept", "bo", 13, "prop1"),  # bo changed their mind
            ],
        ),
        trigger_event=_ev("blackboard.posted", {"post_id": "x3"}, actor="bo"),
    )
    assert exit_emit.payload["acceptors"] == ["bo", "lead"]
    assert exit_emit.payload["candidate_ids"] == ["cand-a"]


@pytest.mark.contract
def test_negotiation_stays_open_while_a_required_party_rejects() -> None:
    plugin = NegotiationPlugin()
    st = _state(
        posts=[
            _post("prop1", "proposal", "ada", 10),
            _post("x1", "accept", "bo", 11, "prop1"),
            _post("x2", "accept", "lead", 12, "prop1"),
            _post("x3", "reject", "bo", 13, "prop1"),  # latest stance wins
        ]
    )
    validate_plugin_effects(plugin.on_activate(make_plugin_context(st), {}))
    assert _exits(plugin.on_event(make_plugin_context(st), _ev("blackboard.posted", {}))) == []
    # A lower quorum accepts with lead alone.
    plugin2 = NegotiationPlugin()
    validate_plugin_effects(plugin2.on_activate(make_plugin_context(st), {"quorum_fraction": 0.5}))
    assert len(_exits(plugin2.on_event(make_plugin_context(st), _ev("blackboard.posted", {})))) == 1


# --------------------------------------------------------------------------- adversarial
HYPS = {
    "H1": {"hypothesis_id": "H1", "author_id": "ada", "status": "open"},
    "H2": {"hypothesis_id": "H2", "author_id": "bo", "status": "dismissed"},
}


@pytest.mark.contract
def test_adversarial_reasoning_completes_when_survivors_rebut_their_latest_attack() -> None:
    attacks = [
        _post("a1", "falsification", "bo", 10, "H1"),
        _post("a2", "counterexample", "ada", 11, "H2"),
    ]
    plugin = AdversarialReasoningPlugin()
    validate_plugin_effects(plugin.on_activate(make_plugin_context(_state()), {}))
    # H1 attacked but not yet rebutted.
    st = _state(hypotheses=HYPS, posts=attacks)
    assert _exits(plugin.on_event(make_plugin_context(st), _ev("blackboard.posted", {}))) == []
    # A rebuttal that predates the attack does not count.
    stale = _state(hypotheses=HYPS, posts=[_post("r0", "rebuttal", "ada", 9, "H1"), *attacks])
    assert _exits(plugin.on_event(make_plugin_context(stale), _ev("blackboard.posted", {}))) == []

    exit_emit = assert_interaction_exit_condition(
        AdversarialReasoningPlugin(),
        activation_config={},
        initial_state=_state(),
        trigger_state=_state(
            hypotheses=HYPS, posts=[*attacks, _post("r1", "rebuttal", "ada", 12, "H1")]
        ),
        trigger_event=_ev("blackboard.posted", {"post_id": "r1"}),
    )
    assert exit_emit.payload["reason"] == "survivors_withstood_suite"
    assert exit_emit.payload["surviving_hypothesis_ids"] == ["H1"]
    assert exit_emit.payload["falsified_hypothesis_ids"] == ["H2"]


@pytest.mark.contract
def test_adversarial_self_attacks_do_not_count() -> None:
    plugin = AdversarialReasoningPlugin()
    validate_plugin_effects(plugin.on_activate(make_plugin_context(_state()), {}))
    st = _state(
        hypotheses={"H1": HYPS["H1"]},
        posts=[
            _post("a1", "falsification", "ada", 10, "H1"),
            _post("r1", "rebuttal", "ada", 11, "H1"),
        ],
    )
    assert _exits(plugin.on_event(make_plugin_context(st), _ev("blackboard.posted", {}))) == []


# --------------------------------------------------------------------------- synthesis
@pytest.mark.contract
def test_synthesis_completes_when_a_candidate_cites_parents_from_two_authors() -> None:
    base = {
        "cand-a": _cand("cand-a", "ada"),
        "cand-b": _cand("cand-b", "bo"),
        "cand-a2": _cand("cand-a2", "ada"),
    }
    plugin = SynthesisPlugin()
    validate_plugin_effects(plugin.on_activate(make_plugin_context(_state()), {}))
    one_author = _state(
        candidates={**base, "syn": _cand("syn", "lead", parents=["cand-a", "cand-a2"])}
    )
    ev = _ev("candidate.published", {"candidate_id": "syn"}, actor="lead")
    assert _exits(plugin.on_event(make_plugin_context(one_author), ev)) == []

    exit_emit = assert_interaction_exit_condition(
        SynthesisPlugin(),
        activation_config={"required_parents": ["cand-b"]},
        initial_state=_state(),
        trigger_state=_state(
            candidates={**base, "syn": _cand("syn", "lead", parents=["cand-a", "cand-b"])}
        ),
        trigger_event=ev,
    )
    assert exit_emit.payload["parent_candidate_ids"] == ["cand-a", "cand-b"]
    assert exit_emit.payload["parent_authors"] == ["ada", "bo"]


# --------------------------------------------------------------------------- emergent
@pytest.mark.contract
def test_emergent_coordination_closes_when_the_swarm_itself_requests_evaluation() -> None:
    plugin = EmergentCoordinationPlugin()
    st = _state(claims=CLAIMS, posts=[_post("r1", "role", "ada", 5, body="tester")])
    validate_plugin_effects(plugin.on_activate(make_plugin_context(st), {}))
    # A policy/user request is not the swarm self-organizing.
    by_policy = _ev("evaluation.requested", {}, kind=ActorKind.POLICY, actor="rule_table")
    assert _exits(plugin.on_event(make_plugin_context(st), by_policy)) == []

    exit_emit = assert_interaction_exit_condition(
        EmergentCoordinationPlugin(),
        activation_config={},
        initial_state=st,
        trigger_state=st,
        trigger_event=_ev(
            "primitive.pending_approval", {"primitive": "decision.request"}, actor="bo"
        ),
    )
    assert exit_emit.payload["reason"] == "swarm_proposed_decision"
    assert exit_emit.payload["proposer"] == "bo"
    assert exit_emit.payload["roles"] == {"ada": "tester"}


@pytest.mark.contract
@pytest.mark.parametrize(
    "plugin",
    [p for p in create_builtin_interaction_plugins() if p.id in M9_PROTOCOLS],
    ids=lambda p: p.id,
)
def test_m9_protocols_exit_on_deadline_exactly_once(plugin: PluginInterface) -> None:
    ctx = make_plugin_context(_state())
    validate_plugin_effects(plugin.on_activate(ctx, {}))
    deadline = _ev(
        "deadline.reached", {"timer_id": "phase"}, kind=ActorKind.SERVICE, actor="scheduler"
    )
    exits = _exits(validate_plugin_effects(plugin.on_event(ctx, deadline)))
    assert len(exits) == 1 and exits[0].payload["reason"] == "timeout"
    assert _exits(plugin.on_event(ctx, deadline)) == []
