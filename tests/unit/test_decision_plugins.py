"""Pure reducer unit tests for all 5 v1 decision plugins + truth-wins invariant (M5-T4)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    DecisionResult,
    Done,
    Event,
    EventId,
    PhaseId,
    RunId,
)
from swarm_harness.core.kernel import ReadOnlyPluginContext
from swarm_harness.plugins.decision import (
    BestOfNDecisionPlugin,
    MajorityDecisionPlugin,
    NoneDecisionPlugin,
    TruthWinsDecisionPlugin,
    UnanimityDecisionPlugin,
)


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 7, 6, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 1.0


def _run_decision(
    plugin: Any,
    state: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    candidate_ids: list[str] | None = None,
) -> DecisionResult:
    run_id = RunId("run_dec_unit")
    ctx = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state=state,
    )
    plugin.on_activate(ctx, config or {})
    payload: dict[str, Any] = {"protocol": plugin.id}
    if candidate_ids is not None:
        payload["candidate_ids"] = candidate_ids
    ev = Event(
        event_id=EventId("ev_dec_req"),
        run_id=run_id,
        seq=10,
        type="decision.requested",
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.POLICY, id="policy:test"),
        payload=payload,
    )
    effects = plugin.on_event(ctx, ev)
    assert len(effects) == 1
    assert isinstance(effects[0], Done)
    assert isinstance(effects[0].result, DecisionResult)
    return effects[0].result


@pytest.mark.unit
def test_none_decision_preserves_all_without_selection() -> None:
    res = _run_decision(
        NoneDecisionPlugin(),
        {
            "candidates": {
                "cand-1": {"author_id": "ada", "current_revision": 1},
                "cand-2": {"author_id": "bo", "current_revision": 1},
            }
        },
    )
    assert res.protocol == "none"
    assert res.accepted is False
    assert res.selected_candidate_id is None
    assert res.preserved_candidate_ids == ("cand-1", "cand-2")


@pytest.mark.unit
def test_unanimity_requires_all_voters_on_current_revision_and_zero_objections() -> None:
    # Missing one voter -> rejected.
    res_missing = _run_decision(
        UnanimityDecisionPlugin(),
        {
            "active_agents": ["ada", "bo", "cy"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 2,
                    "approvals": {
                        "ada": {"revision": 2},
                        "bo": {"revision": 2},
                        "cy": {"revision": 1},  # stale revision!
                    },
                    "objections": [],
                }
            },
        },
    )
    assert res_missing.accepted is False

    # Objection on current revision blocks unanimity even if all approved.
    res_obj = _run_decision(
        UnanimityDecisionPlugin(),
        {
            "active_agents": ["ada", "bo"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 2,
                    "approvals": {"ada": {"revision": 2}, "bo": {"revision": 2}},
                    "objections": [{"revision": 2, "reason": "Race condition"}],
                }
            },
        },
    )
    assert res_obj.accepted is False

    # All approved on current revision, stale objection on rev 1 ignored -> accepted!
    res_ok = _run_decision(
        UnanimityDecisionPlugin(),
        {
            "active_agents": ["ada", "bo"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 2,
                    "approvals": {"ada": {"revision": 2}, "bo": {"revision": 2}},
                    "objections": [{"revision": 1, "reason": "Fixed in rev 2"}],
                }
            },
        },
    )
    assert res_ok.accepted is True
    assert res_ok.selected_candidate_id == "cand-1"


@pytest.mark.unit
def test_majority_accepts_strict_majority_and_rejects_ties() -> None:
    # 2 of 3 approve cand-2 -> accepted.
    res_win = _run_decision(
        MajorityDecisionPlugin(),
        {
            "active_agents": ["ada", "bo", "cy"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 1,
                    "approvals": {"ada": {"revision": 1}},
                },
                "cand-2": {
                    "author_id": "bo",
                    "current_revision": 1,
                    "approvals": {"bo": {"revision": 1}, "cy": {"revision": 1}},
                },
            },
        },
    )
    assert res_win.accepted is True
    assert res_win.selected_candidate_id == "cand-2"
    assert res_win.preserved_candidate_ids == ("cand-1",)

    # Tie (2 votes each among 3 voters) -> not accepted.
    res_tie = _run_decision(
        MajorityDecisionPlugin(),
        {
            "active_agents": ["ada", "bo", "cy"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 1,
                    "approvals": {"ada": {"revision": 1}, "cy": {"revision": 1}},
                },
                "cand-2": {
                    "author_id": "bo",
                    "current_revision": 1,
                    "approvals": {"bo": {"revision": 1}, "cy": {"revision": 1}},
                },
            },
        },
    )
    assert res_tie.accepted is False


@pytest.mark.unit
def test_best_of_n_ranks_by_independent_eval_scores() -> None:
    res = _run_decision(
        BestOfNDecisionPlugin(),
        {
            "candidates": {
                "cand-1": {"author_id": "ada", "current_revision": 1},
                "cand-2": {"author_id": "bo", "current_revision": 1},
                "cand-3": {"author_id": "cy", "current_revision": 1},
            },
            "evaluations": {
                "eval_1": {
                    "category": "artifact",
                    "at_seq": 9,
                    "evaluator_id": "eval:shell",
                    "candidate_revisions": {"cand-1": 1, "cand-2": 1, "cand-3": 1},
                    "artifact": {
                        "scores": {
                            "cand-1": {"composite": 0.72},
                            "cand-2": {"composite": 0.94},
                            "cand-3": {"composite": 0.85},
                        },
                        "constraints_satisfied": {"cand-1": True, "cand-2": True, "cand-3": True},
                    },
                }
            },
        },
        config={"preserve_top_k": 1},
    )
    assert res.accepted is True
    assert res.selected_candidate_id == "cand-2"
    assert res.preserved_candidate_ids == ("cand-3",)
    assert res.verified_by_eval_id == "eval_1"


@pytest.mark.unit
def test_truth_wins_cannot_accept_without_independent_constraints_satisfied() -> None:
    # 1. 100% peer applause with NO evaluation -> REJECTED!
    res_applause = _run_decision(
        TruthWinsDecisionPlugin(),
        {
            "active_agents": ["ada", "bo"],
            "candidates": {
                "cand-1": {
                    "author_id": "ada",
                    "current_revision": 1,
                    "approvals": {"ada": {"revision": 1}, "bo": {"revision": 1}},
                }
            },
            "evaluations": {},
        },
    )
    assert res_applause.accepted is False
    assert res_applause.selected_candidate_id is None
    assert res_applause.requires_independent_eval is True

    # 2. High score but constraints_satisfied == False -> REJECTED!
    res_false_constraint = _run_decision(
        TruthWinsDecisionPlugin(),
        {
            "candidates": {"cand-1": {"author_id": "ada", "current_revision": 1}},
            "evaluations": {
                "eval_fail": {
                    "category": "artifact",
                    "at_seq": 5,
                    "evaluator_id": "eval:shell",
                    "candidate_revisions": {"cand-1": 1},
                    "artifact": {
                        "scores": {"cand-1": {"composite": 0.99}},
                        "constraints_satisfied": {"cand-1": False},
                    },
                }
            },
        },
    )
    assert res_false_constraint.accepted is False

    # 3. Self-evaluation (evaluator_id == author_id) -> REJECTED!
    res_self = _run_decision(
        TruthWinsDecisionPlugin(),
        {
            "candidates": {"cand-1": {"author_id": "ada", "current_revision": 1}},
            "evaluations": {
                "eval_self": {
                    "category": "artifact",
                    "at_seq": 6,
                    "evaluator_id": "ada",
                    "candidate_revisions": {"cand-1": 1},
                    "artifact": {
                        "scores": {"cand-1": {"composite": 1.0}},
                        "constraints_satisfied": {"cand-1": True},
                    },
                }
            },
        },
    )
    assert res_self.accepted is False

    # 4. Stale candidate revision -> REJECTED!
    res_stale = _run_decision(
        TruthWinsDecisionPlugin(),
        {
            "candidates": {"cand-1": {"author_id": "ada", "current_revision": 2}},
            "evaluations": {
                "eval_old": {
                    "category": "artifact",
                    "at_seq": 7,
                    "evaluator_id": "eval:shell",
                    "candidate_revisions": {"cand-1": 1},
                    "artifact": {
                        "scores": {"cand-1": {"composite": 0.95}},
                        "constraints_satisfied": {"cand-1": True},
                    },
                }
            },
        },
    )
    assert res_stale.accepted is False

    # 5. Independent artifact evaluation with constraints_satisfied == True -> ACCEPTED!
    res_ok = _run_decision(
        TruthWinsDecisionPlugin(),
        {
            "candidates": {
                "cand-1": {"author_id": "ada", "current_revision": 2},
                "cand-2": {"author_id": "bo", "current_revision": 1},
            },
            "evaluations": {
                "eval_good": {
                    "category": "artifact",
                    "at_seq": 8,
                    "evaluator_id": "eval:shell",
                    "candidate_revisions": {"cand-1": 2, "cand-2": 1},
                    "artifact": {
                        "scores": {
                            "cand-1": {"composite": 0.94},
                            "cand-2": {"composite": 0.99},  # higher score, fails constraints!
                        },
                        "constraints_satisfied": {"cand-1": True, "cand-2": False},
                    },
                }
            },
        },
    )
    assert res_ok.accepted is True
    assert res_ok.selected_candidate_id == "cand-1"
    assert res_ok.verified_by_eval_id == "eval_good"
