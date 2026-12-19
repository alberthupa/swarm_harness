"""Unit tests for M6-T3: pure recovery ladder and staleness thresholds (ADR 0011)."""

from __future__ import annotations

from typing import Any

import pytest

from swarmh.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    PhaseId,
    ProposedPrimitive,
    RunId,
    StalenessThresholds,
)
from swarmh.core.kernel import ManualClock
from swarmh.core.kernel.plugins import ReadOnlyPluginContext
from swarmh.plugins.policy import RecoveryLadder, StaticPhaseScriptPolicy

RUN = RunId("run_ladder")


def _ctx(state: dict[str, Any] | None = None) -> ReadOnlyPluginContext:
    return ReadOnlyPluginContext(
        run_id=RUN,
        phase_id=PhaseId("phase_1"),
        clock=ManualClock(),
        state=state or {"active_agents": ["a", "b"], "candidates": {}},
    )


_SEQ = [0]


def _health(agent: str, new_state: str, reason: str = "r") -> Event:
    _SEQ[0] += 1
    return Event(
        event_id=EventId(f"ev_{_SEQ[0]:04d}"),
        run_id=RUN,
        seq=_SEQ[0],
        type="agent.health.changed",
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="health_monitor"),
        payload={
            "agent_id": agent,
            "previous_state": "healthy",
            "new_state": new_state,
            "reason": reason,
        },
    )


def _params(effects: Any) -> dict[str, Any]:
    (first,) = effects
    assert isinstance(first, ProposedPrimitive)
    return dict(first.primitive.params)


def _names(effects: Any) -> list[str]:
    return [e.primitive.name for e in effects if isinstance(e, ProposedPrimitive)]


@pytest.mark.unit
def test_default_stalled_ladder_order_and_reset() -> None:
    ladder = RecoveryLadder()
    ladder.activate(RUN, {"recovery": {"min_agents": 1}})
    ctx = _ctx()
    seen = [_names(ladder.on_event(ctx, _health("a", "stalled"))) for _ in range(5)]
    # replace is skipped: no configured replacement.
    assert seen == [
        ["agent.nudge"],
        ["agent.nudge"],
        ["agent.restart"],
        ["agents.reduce"],
        ["escalate"],
    ]
    # Ladder exhausted: one critical escalation, then silence.
    tail = ladder.on_event(ctx, _health("a", "stalled"))
    assert _names(tail) == ["escalate"]
    assert _params(tail)["severity"] == "critical"
    assert ladder.on_event(ctx, _health("a", "stalled")) == ()
    # healthy resets.
    assert ladder.on_event(ctx, _health("a", "healthy")) == ()
    assert _names(ladder.on_event(ctx, _health("a", "stalled"))) == ["agent.nudge"]


@pytest.mark.unit
def test_rungs_are_per_agent_and_reduce_respects_min_agents() -> None:
    ladder = RecoveryLadder()
    ladder.activate(
        RUN, {"recovery": {"ladders": {"stalled": ["reduce", "escalate"]}, "min_agents": 2}}
    )
    ctx = _ctx()
    assert _names(ladder.on_event(ctx, _health("a", "stalled"))) == ["escalate"]
    assert _names(ladder.on_event(ctx, _health("b", "stalled"))) == ["escalate"]
    assert ladder.rung_state(RUN) == {"a": 2, "b": 2}


@pytest.mark.unit
def test_unknown_rungs_are_dropped_and_none_is_a_noop() -> None:
    ladder = RecoveryLadder()
    ladder.activate(RUN, {"recovery": {"ladders": {"stalled": ["explode", "none", "nudge"]}}})
    ctx = _ctx()
    assert ladder.on_event(ctx, _health("a", "stalled")) == ()
    assert _names(ladder.on_event(ctx, _health("a", "stalled"))) == ["agent.nudge"]


@pytest.mark.unit
def test_abort_if_unapproved_checks_current_revision_stances() -> None:
    approved = {
        "candidates": {
            "c": {
                "candidate_id": "c",
                "current_revision": 2,
                "approvals": {"a": {"revision": 2, "at_seq": 5}},
                "objections": [],
            }
        },
        "active_agents": ["a", "b"],
    }
    ladder = RecoveryLadder()
    cfg = {"recovery": {"ladders": {"unresponsive": ["abort_if_unapproved"]}}}
    ladder.activate(RUN, cfg)
    assert ladder.on_event(_ctx(approved), _health("a", "unresponsive")) == ()
    ladder.activate(RUN, cfg)
    effects = ladder.on_event(_ctx(approved), _health("b", "unresponsive"))
    assert _names(effects) == ["run.terminate"]
    assert _params(effects)["outcome"] == "aborted"


@pytest.mark.unit
def test_static_policy_routes_health_events_to_ladder() -> None:
    policy = StaticPhaseScriptPolicy()
    ctx = _ctx()
    policy.on_activate(ctx, {"phases": [{}], "recovery": {"ladders": {"blocked": ["escalate"]}}})
    assert _names(policy.on_event(ctx, _health("a", "blocked"))) == ["escalate"]


@pytest.mark.unit
def test_thresholds_protocol_override() -> None:
    th = StalenessThresholds(
        idle_no_progress_s=60.0, by_protocol={"x": {"idle_no_progress_s": 5.0}}
    )
    assert th.for_protocol("x").idle_no_progress_s == 5.0
    assert th.for_protocol("y") is th
    assert th.for_protocol(None) is th
    over = th.with_overrides({"no_liveness_s": 1800, "idle_no_progress_s": 900})
    assert over.no_liveness_s == 1800.0
    assert over.idle_no_progress_s == 900.0


@pytest.mark.unit
def test_state_transition_from_stalled_to_unresponsive_starts_at_rung_zero() -> None:
    ladder = RecoveryLadder()
    ladder.activate(RUN, {"recovery": {"min_agents": 1}})
    ctx = _ctx()
    # First stalled alert advances stalled ladder to rung 1 (nudge).
    assert _names(ladder.on_event(ctx, _health("a", "stalled"))) == ["agent.nudge"]
    # Escalating to unresponsive must start at unresponsive[0] (restart), NOT skip to reduce!
    assert _names(ladder.on_event(ctx, _health("a", "unresponsive"))) == ["agent.restart"]
