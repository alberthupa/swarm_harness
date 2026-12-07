"""Contract tests for the M9 decision protocols (M9-T3, arch §9, §11.2).

Each plugin passes the conformance kit and decides the fixture states below as its rule says.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    DecisionResult,
    Done,
    Event,
    EventId,
    PluginInterface,
    PluginKind,
    ProposedPrimitive,
    RunId,
)
from swarm_harness.core.kernel import validate_plugin_effects
from swarm_harness.plugins.decision import (
    AgenticSubrunDecisionPlugin,
    ArgumentBasedDecisionPlugin,
    DelegatedDecisionPlugin,
    ParetoDecisionPlugin,
    SatisficingDecisionPlugin,
    WeightedDecisionPlugin,
    create_all_decision_plugins,
    create_m9_decision_plugins,
    grounded_extension,
)
from tests.contract.plugin_conformance import assert_plugin_conforms, make_plugin_context

RUN = RunId("run_m9_decide")


def _cand(
    cid: str,
    author: str,
    *,
    approvers: tuple[str, ...] = (),
    objectors: tuple[str, ...] = (),
    seq: int = 1,
) -> dict[str, Any]:
    return {
        "candidate_id": cid,
        "author_id": author,
        "current_revision": 1,
        "revisions": [{"revision": 1, "at_seq": seq}],
        "approvals": {a: {"revision": 1, "at_seq": 10} for a in approvers},
        "objections": [
            {"actor_id": o, "revision": 1, "at_seq": 11, "reason": "no"} for o in objectors
        ],
    }


def _eval(
    eid: str,
    scores: Mapping[str, Mapping[str, float]],
    *,
    evaluator: str = "shell",
    ok: tuple[str, ...] = (),
    seq: int = 20,
) -> dict[str, Any]:
    return {
        "eval_id": eid,
        "category": "artifact",
        "evaluator_id": evaluator,
        "at_seq": seq,
        "candidate_revisions": {c: 1 for c in scores},
        "artifact": {
            "scores": {c: dict(v) for c, v in scores.items()},
            "constraints_satisfied": {c: (c in ok) for c in scores},
        },
    }


def _request(**payload: Any) -> Event:
    return Event(
        event_id=EventId("ev_req"),
        run_id=RUN,
        seq=30,
        type="decision.requested",
        timestamp="2026-12-07T18:00:00Z",
        actor=Actor(kind=ActorKind.USER, id="albert"),
        payload={"protocol": "x", **payload},
    )


def _decide(
    plugin: PluginInterface, state: Mapping[str, Any], config: Mapping[str, Any] | None = None
) -> DecisionResult:
    st = {"active_agents": ["ada", "bo", "cy"], "at_seq": 29, **state}
    ctx = make_plugin_context(st, run_id=RUN)
    validate_plugin_effects(plugin.on_activate(ctx, dict(config or {})))
    effects = validate_plugin_effects(plugin.on_event(ctx, _request()))
    (done,) = [e for e in effects if isinstance(e, Done)]
    assert isinstance(done.result, DecisionResult)
    return done.result


@pytest.mark.contract
def test_every_arch_decision_protocol_is_registered() -> None:
    ids = {p.id for p in create_all_decision_plugins()}
    assert ids == {
        "none", "unanimity", "majority", "best_of_n", "truth_wins",
        "weighted", "pareto", "satisficing", "delegated", "argument_based", "agentic_subrun",
    }  # fmt: skip


@pytest.mark.contract
@pytest.mark.parametrize("plugin", create_m9_decision_plugins(), ids=lambda p: p.id)
def test_m9_decision_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.DECISION)


# ------------------------------------------------------------------ weighted
@pytest.mark.contract
def test_weighted_vote_lets_weight_beat_headcount() -> None:
    cands = {"a": _cand("a", "x", approvers=("ada", "bo")), "b": _cand("b", "y", approvers=("cy",))}
    plain = _decide(WeightedDecisionPlugin(), {"candidates": cands})
    assert plain.selected_candidate_id == "a"  # 2/3 by headcount
    weighted = _decide(WeightedDecisionPlugin(), {"candidates": cands}, {"weights": {"cy": 3.0}})
    assert weighted.accepted and weighted.selected_candidate_id == "b"  # 3/5 of the weight
    assert weighted.scores == {"a": 0.4, "b": 0.6}


@pytest.mark.contract
def test_weighted_vote_counts_objections_and_refuses_ties() -> None:
    cands = {
        "a": _cand("a", "x", approvers=("ada", "bo"), objectors=("cy",)),
        "b": _cand("b", "y", approvers=("cy",)),
    }
    res = _decide(WeightedDecisionPlugin(), {"candidates": cands}, {"objections_count": True})
    assert not res.accepted  # a: (2-1)/3, b: 1/3 -> tie below the bar
    tie = {"a": _cand("a", "x", approvers=("ada",)), "b": _cand("b", "y", approvers=("bo",))}
    assert not _decide(
        WeightedDecisionPlugin(), {"candidates": tie}, {"quorum_fraction": 0.2}
    ).accepted


# ------------------------------------------------------------------ pareto
PARETO_CANDS = {c: _cand(c, f"au-{c}") for c in ("fast", "small", "both", "worse")}
PARETO_EVALS = {
    "e1": _eval(
        "e1",
        {
            "fast": {"speed": 9.0, "size": 50.0},
            "small": {"speed": 3.0, "size": 10.0},
            "both": {"speed": 6.0, "size": 20.0},
            "worse": {"speed": 5.0, "size": 30.0},  # dominated by "both"
        },
    )
}


@pytest.mark.contract
def test_pareto_preserves_the_non_dominated_front_without_a_tie_break() -> None:
    res = _decide(
        ParetoDecisionPlugin(),
        {"candidates": PARETO_CANDS, "evaluations": PARETO_EVALS},
        {"objectives": {"speed": "max", "size": "min"}},
    )
    assert not res.accepted
    assert res.preserved_candidate_ids == ("both", "fast", "small")
    assert res.metadata["front"] == ["both", "fast", "small"]


@pytest.mark.contract
def test_pareto_selects_by_tie_break_or_a_single_front_member() -> None:
    res = _decide(
        ParetoDecisionPlugin(),
        {"candidates": PARETO_CANDS, "evaluations": PARETO_EVALS},
        {"objectives": {"speed": "max", "size": "min"}, "tie_break": "size"},
    )
    assert res.accepted and res.selected_candidate_id == "small"
    single = _decide(
        ParetoDecisionPlugin(),
        {"candidates": PARETO_CANDS, "evaluations": PARETO_EVALS},
        {"objectives": {"speed": "max"}},
    )
    assert single.selected_candidate_id == "fast"


@pytest.mark.contract
def test_pareto_ignores_self_evaluations() -> None:
    evals = {"e1": _eval("e1", {"fast": {"speed": 9.0}}, evaluator="au-fast")}
    res = _decide(
        ParetoDecisionPlugin(),
        {"candidates": PARETO_CANDS, "evaluations": evals},
        {"objectives": {"speed": "max"}},
    )
    assert not res.accepted


# ------------------------------------------------------------------ satisficing
@pytest.mark.contract
def test_satisficing_takes_the_first_good_enough_verified_candidate_not_the_best() -> None:
    cands = {
        "early": _cand("early", "ada", seq=3),
        "best": _cand("best", "bo", seq=5),
        "unverified": _cand("unverified", "cy", seq=1),
    }
    evals = {
        "e1": _eval(
            "e1",
            {
                "early": {"composite": 0.7},
                "best": {"composite": 0.95},
                "unverified": {"composite": 0.99},
            },
            ok=("early", "best"),
        )
    }
    res = _decide(
        SatisficingDecisionPlugin(),
        {"candidates": cands, "evaluations": evals},
        {"thresholds": {"composite": 0.6}},
    )
    assert res.accepted and res.selected_candidate_id == "early"
    assert res.requires_independent_eval and res.verified_by_eval_id == "e1"
    strict = _decide(
        SatisficingDecisionPlugin(),
        {"candidates": cands, "evaluations": evals},
        {"thresholds": {"composite": 0.9}},
    )
    assert strict.selected_candidate_id == "best"


@pytest.mark.contract
def test_satisficing_never_accepts_on_self_or_peer_assertion() -> None:
    cands = {"a": _cand("a", "ada", approvers=("bo", "cy"))}
    self_eval = {"e1": _eval("e1", {"a": {"composite": 1.0}}, evaluator="ada", ok=("a",))}
    assert not _decide(
        SatisficingDecisionPlugin(), {"candidates": cands, "evaluations": self_eval}
    ).accepted
    assert not _decide(SatisficingDecisionPlugin(), {"candidates": cands}).accepted


# ------------------------------------------------------------------ delegated
@pytest.mark.contract
def test_delegated_authority_follows_the_delegate_only() -> None:
    cands = {"a": _cand("a", "x", approvers=("ada", "bo")), "b": _cand("b", "y", approvers=("cy",))}
    res = _decide(DelegatedDecisionPlugin(), {"candidates": cands}, {"delegate": "cy"})
    assert res.accepted and res.selected_candidate_id == "b"
    assert not _decide(DelegatedDecisionPlugin(), {"candidates": cands}).accepted
    both = {"a": _cand("a", "x", approvers=("cy",)), "b": _cand("b", "y", approvers=("cy",))}
    assert not _decide(DelegatedDecisionPlugin(), {"candidates": both}, {"delegate": "cy"}).accepted


# ------------------------------------------------------------------ argument-based
def _post(pid: str, topic: str, *tags: str) -> dict[str, Any]:
    return {"post_id": pid, "topic": topic, "tags": list(tags), "author_id": "ada", "body": pid}


@pytest.mark.unit
def test_grounded_extension_reinstates_arguments_whose_attackers_are_defeated() -> None:
    # c attacks b, b attacks a: c stands, b falls, a is reinstated.
    attacks = {"c": {"b"}, "b": {"a"}}
    assert grounded_extension(attacks, {"a", "b", "c"}) == {"a", "c"}
    # Mutual attack: neither is in the grounded extension.
    assert grounded_extension({"x": {"y"}, "y": {"x"}}, {"x", "y"}) == set()


@pytest.mark.contract
def test_argument_based_selection_follows_standing_arguments() -> None:
    cands = {"a": _cand("a", "ada"), "b": _cand("b", "bo")}
    posts = [
        _post("p1", "argument", "a", "pro"),
        _post("p2", "argument", "b", "pro"),
        _post("p3", "argument", "b", "pro"),
        _post("k1", "attack", "p2"),  # defeats p2 ...
        _post("k2", "attack", "p3"),  # ... and p3: b has no standing pro
    ]
    res = _decide(ArgumentBasedDecisionPlugin(), {"candidates": cands, "posts": posts})
    assert res.accepted and res.selected_candidate_id == "a"
    assert res.metadata["defeated_arguments"] == ["p2", "p3"]
    # A counter-attack on k1 reinstates p2; a vs b is then 1:1 -> no decision.
    posts.append(_post("k3", "attack", "k1"))
    tied = _decide(ArgumentBasedDecisionPlugin(), {"candidates": cands, "posts": posts})
    assert not tied.accepted and tied.scores == {"a": 1.0, "b": 1.0}


# ------------------------------------------------------------------ agentic sub-run
@pytest.mark.contract
def test_agentic_subrun_proposes_a_decision_fork_then_adopts_the_reported_result() -> None:
    plugin = AgenticSubrunDecisionPlugin()
    state = {"candidates": {"a": _cand("a", "ada"), "b": _cand("b", "bo")}, "at_seq": 29}
    ctx = make_plugin_context(state, run_id=RUN)
    cfg = {"inner_protocol": "argument_based", "budget_slice": {"max_turns": 5}}
    validate_plugin_effects(plugin.on_activate(ctx, cfg))

    (prop,) = validate_plugin_effects(plugin.on_event(ctx, _request()))
    assert isinstance(prop, ProposedPrimitive)
    params = prop.primitive.params
    assert prop.primitive.name == "run.fork"
    assert (params["purpose"], params["at_seq"], params["candidate_ids"]) == (
        "decision",
        29,
        ["a", "b"],
    )
    assert params["config_overrides"]["decision"]["protocol"] == "argument_based"
    assert params["budget_slice"] == {"max_turns": 5}
    assert params["apply"][0]["primitive"] == "decision.request"

    report = Event(
        event_id=EventId("ev_rep"),
        run_id=RUN,
        seq=40,
        type="subrun.reported",
        timestamp="2026-12-07T18:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="fork_service"),
        payload={
            "child_run_id": "child",
            "accepted": True,
            "selected_candidate_id": "b",
            "rationale": "args",
        },
    )
    (done,) = validate_plugin_effects(plugin.on_event(ctx, report))
    assert isinstance(done, Done) and isinstance(done.result, DecisionResult)
    assert done.result.selected_candidate_id == "b"
    assert done.result.metadata["child_run_id"] == "child"
    # A second (or unsolicited) report is ignored.
    assert validate_plugin_effects(plugin.on_event(ctx, report)) == ()
