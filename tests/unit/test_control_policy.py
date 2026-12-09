"""Pure unit tests for control-policy plugins: rule table, static script, hybrid (M5-T3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    PhaseId,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)
from swarm_harness.core.kernel import ReadOnlyPluginContext
from swarm_harness.plugins.policy import (
    DEFAULT_ADAPTIVE_RULES,
    HybridControlPolicy,
    PolicyRule,
    RuleTableControlPolicy,
    StaticPhaseScriptPolicy,
    evaluate_rule_table,
)


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 7, 6, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 10.0


def _ctx(state: dict[str, Any], *, run_id: str = "run_pol_1") -> ReadOnlyPluginContext:
    return ReadOnlyPluginContext(
        run_id=RunId(run_id),
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state=state,
    )


def _ev(
    event_type: str,
    payload: dict[str, Any],
    *,
    seq: int = 1,
    run_id: str = "run_pol_1",
) -> Event:
    return Event(
        event_id=EventId(f"ev_{seq:04d}"),
        run_id=RunId(run_id),
        seq=seq,
        type=event_type,
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.POLICY, id="test"),
        payload=payload,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("state", "event", "expected_primitives"),
    [
        (
            {"interaction_protocol": "independent_exploration", "topology": "isolated"},
            _ev(
                "phase.exit_condition_met",
                {"protocol": "independent_exploration", "reason": "candidates_ready"},
            ),
            [
                ("topology.reconfigure", {"graph": "blackboard"}),
                ("interaction.switch", {"protocol": "peer_review"}),
            ],
        ),
        (
            {"interaction_protocol": "peer_review", "topology": "blackboard"},
            _ev(
                "phase.exit_condition_met",
                {"protocol": "peer_review", "reason": "unanimous_approval"},
            ),
            [("evaluation.request", {"category": "artifact"})],
        ),
        (
            {"interaction_protocol": "peer_review"},
            _ev(
                "evaluation.completed",
                {
                    "eval_id": "eval_1",
                    "category": "artifact",
                    "artifact": {
                        "constraints_satisfied": {"cand-1": True},
                        "scores": {"cand-1": {"composite": 0.95}},
                    },
                },
            ),
            [("decision.request", {"reason": "evaluation_completed"})],
        ),
        (
            {"decision_protocol": "truth_wins"},
            _ev(
                "decision.completed",
                {
                    "protocol": "truth_wins",
                    "accepted": True,
                    "selected_candidate_id": "cand-1",
                    "rationale": "Passed tests",
                },
            ),
            [
                (
                    "run.terminate",
                    {
                        "outcome": "accepted",
                        "selected_candidate_id": "cand-1",
                        "reason": "Decision protocol accepted verified candidate",
                    },
                )
            ],
        ),
        (
            {"decision_protocol": "truth_wins"},
            _ev(
                "decision.completed",
                {
                    "protocol": "truth_wins",
                    "accepted": False,
                    "rationale": "Constraints not satisfied",
                },
            ),
            [],
        ),
    ],
)
def test_rule_table_maps_state_and_evidence_to_expected_primitives(
    state: dict[str, Any],
    event: Event,
    expected_primitives: list[tuple[str, dict[str, Any]]],
) -> None:
    proposals = evaluate_rule_table(DEFAULT_ADAPTIVE_RULES, state, event)
    assert [(p.primitive.name, dict(p.primitive.params)) for p in proposals] == expected_primitives


@pytest.mark.unit
def test_custom_evidence_rule_table_predicates_and_once_guard() -> None:
    rules = (
        PolicyRule(
            name="high_score_accept",
            event_type="evaluation.completed",
            when={"constraints_satisfied": True, "min_composite_score": 0.85, "min_candidates": 1},
            actions=({"primitive": "decision.request", "params": {"reason": "threshold_met"}},),
            once=True,
        ),
    )
    plugin = RuleTableControlPolicy()
    ctx_low = _ctx({"candidates": {"cand-1": {}}})
    plugin.on_activate(ctx_low, {"rules": list(rules)})

    # Below threshold -> no proposal.
    low_ev = _ev(
        "evaluation.completed",
        {
            "category": "artifact",
            "artifact": {
                "constraints_satisfied": {"cand-1": True},
                "scores": {"cand-1": {"composite": 0.60}},
            },
        },
        seq=1,
    )
    assert plugin.on_event(ctx_low, low_ev) == ()

    # High score but constraints_satisfied False -> no proposal.
    bad_ev = _ev(
        "evaluation.completed",
        {
            "category": "artifact",
            "artifact": {
                "constraints_satisfied": {"cand-1": False},
                "scores": {"cand-1": {"composite": 0.99}},
            },
        },
        seq=2,
    )
    assert plugin.on_event(ctx_low, bad_ev) == ()

    # Meets both constraints and threshold -> emits once only.
    good_ev = _ev(
        "evaluation.completed",
        {
            "category": "artifact",
            "artifact": {
                "constraints_satisfied": {"cand-1": True},
                "scores": {"cand-1": {"composite": 0.92}},
            },
        },
        seq=3,
    )
    effects = plugin.on_event(ctx_low, good_ev)
    assert len(effects) == 1
    assert isinstance(effects[0], ProposedPrimitive)
    assert effects[0].primitive.name == "decision.request"

    # Second identical event suppressed by `once=True`.
    assert plugin.on_event(ctx_low, good_ev) == ()


@pytest.mark.unit
def test_static_phase_script_policy_advances_and_terminates() -> None:
    plugin = StaticPhaseScriptPolicy()
    assert plugin.kind is PluginKind.CONTROL_POLICY
    ctx = _ctx({"status": "running"})
    plugin.on_activate(
        ctx,
        {
            "phases": [
                {"topology": "isolated", "interaction": "independent_exploration"},
                {
                    "topology": "blackboard",
                    "interaction": "peer_review",
                    "decision": "truth_wins",
                    "evaluate_on_exit": True,
                    "decide_on_exit": True,
                    "terminate_on_decision": True,
                },
            ]
        },
    )

    # Exit phase 1 -> switches to phase 2.
    eff1 = plugin.on_event(
        ctx, _ev("phase.exit_condition_met", {"protocol": "independent_exploration"})
    )
    names1 = [e.primitive.name for e in eff1 if isinstance(e, ProposedPrimitive)]
    assert names1 == ["topology.reconfigure", "decision.switch", "interaction.switch"]

    # Exit phase 2 -> requests evaluation.
    eff2 = plugin.on_event(ctx, _ev("phase.exit_condition_met", {"protocol": "peer_review"}))
    assert [e.primitive.name for e in eff2 if isinstance(e, ProposedPrimitive)] == [
        "evaluation.request"
    ]

    # Evaluation completed -> requests decision.
    eff3 = plugin.on_event(ctx, _ev("evaluation.completed", {"category": "artifact"}))
    assert [e.primitive.name for e in eff3 if isinstance(e, ProposedPrimitive)] == [
        "decision.request"
    ]

    # Decision accepted -> requests termination.
    eff4 = plugin.on_event(
        ctx,
        _ev("decision.completed", {"accepted": True, "selected_candidate_id": "cand-a"}),
    )
    assert len(eff4) == 1
    assert isinstance(eff4[0], ProposedPrimitive)
    assert eff4[0].primitive.name == "run.terminate"
    assert eff4[0].primitive.params["selected_candidate_id"] == "cand-a"


@pytest.mark.unit
def test_hybrid_policy_vets_agent_proposals_and_handles_recommendations() -> None:
    plugin = HybridControlPolicy()
    ctx = _ctx({"status": "running"})
    plugin.on_activate(ctx, {"rules": []})

    allowed = plugin.evaluate_agent_proposal(
        ctx,
        agent_id="ada",
        primitive=Primitive(name="interaction.switch", params={"protocol": "peer_review"}),
        justification="Ready to review",
    )
    assert len(allowed) == 1
    assert allowed[0].primitive.name == "interaction.switch"

    # Unlisted privileged primitive (e.g. run.terminate) is not auto-forwarded by hybrid allowlist.
    disallowed = plugin.evaluate_agent_proposal(
        ctx,
        agent_id="ada",
        primitive=Primitive(name="run.terminate", params={"outcome": "accepted"}),
    )
    assert disallowed == ()


@pytest.mark.unit
def test_rule_table_recursively_resolves_candidate_placeholder_in_nested_config() -> None:
    rules = (
        PolicyRule(
            name="synth_to_targeted_review",
            event_type="phase.exit_condition_met",
            when={"interaction_protocol": "synthesis"},
            actions=(
                {
                    "primitive": "interaction.switch",
                    "params": {
                        "protocol": "peer_review",
                        "config": {
                            "candidate_ids": ["$candidate_id"],
                            "count_author_approval": True,
                        },
                    },
                },
            ),
            once=True,
        ),
    )
    ev = _ev(
        "phase.exit_condition_met",
        {"protocol": "synthesis", "candidate_id": "cand-synth-1"},
        seq=10,
    )
    proposals = evaluate_rule_table(rules, {"interaction_protocol": "synthesis"}, ev)
    assert len(proposals) == 1
    assert proposals[0].primitive.name == "interaction.switch"
    assert dict(proposals[0].primitive.params) == {
        "protocol": "peer_review",
        "config": {"candidate_ids": ["cand-synth-1"], "count_author_approval": True},
    }
