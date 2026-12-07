"""Unit tests for M6-T4: limit ladder, continuation brief, governor, registry enum (ADR 0012)."""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    InvalidParamsError,
    LimitKind,
    PhaseId,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, ManualClock
from swarm_harness.core.kernel.plugins import ReadOnlyPluginContext
from swarm_harness.plugins.policy import DEFAULT_LIMIT_LADDERS, KNOWN_LIMIT_RUNGS, LimitLadder
from swarm_harness.plugins.policy.limits import budget_exhausted, continuation_prompt

RUN = RunId("run_limit_units")


def _ctx(**state: Any) -> ReadOnlyPluginContext:
    base: dict[str, Any] = {
        "active_agents": ["a", "b"],
        "candidates": {},
        "roster": {
            "a": {"harness": "claude", "model": "opus", "cwd": "/w", "limit_fallbacks": None}
        },
        "pairing_health": {},
        "budget": {},
    }
    base.update(state)
    return ReadOnlyPluginContext(
        run_id=RUN, phase_id=PhaseId("p1"), clock=ManualClock(), state=base
    )


_SEQ = [0]


def _limit(kind: str, agent: str = "a", **extra: Any) -> Event:
    _SEQ[0] += 1
    return Event(
        event_id=EventId(f"ev_{_SEQ[0]:04d}"),
        run_id=RUN,
        seq=_SEQ[0],
        type="limit.detected",
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="limit_watcher"),
        payload={
            "agent_id": agent,
            "limit_kind": kind,
            "detail": "d",
            "harness": "claude",
            "model": "opus",
            **extra,
        },
    )


def _first(effects: Any) -> ProposedPrimitive:
    first = effects[0]
    assert isinstance(first, ProposedPrimitive)
    return first


@pytest.mark.unit
def test_default_ladders_cover_every_limit_kind_with_known_rungs() -> None:
    assert set(DEFAULT_LIMIT_LADDERS) == {k.value for k in LimitKind}
    for rungs in DEFAULT_LIMIT_LADDERS.values():
        assert set(rungs) <= KNOWN_LIMIT_RUNGS
        assert rungs[-1] == "escalate"


@pytest.mark.unit
def test_reroute_skips_unhealthy_and_current_alternates() -> None:
    ladder = LimitLadder()
    ladder.activate(
        RUN,
        {
            "limits": {
                "alternates": {
                    "a": [
                        {"harness": "claude", "model": "opus"},
                        {"harness": "codex", "model": "sol"},
                        {"harness": "agy", "model": "neon", "effort": "high"},
                    ]
                }
            }
        },
    )
    ctx = _ctx(pairing_health={"codex|sol|/w": "unhealthy"})
    prop = _first(ladder.on_event(ctx, _limit("model_unavailable")))
    assert prop.primitive.name == "pairing.replace"
    assert (prop.primitive.params["harness"], prop.primitive.params["effort"]) == ("agy", "high")


@pytest.mark.unit
def test_budget_helper_and_redispatch_skip() -> None:
    assert not budget_exhausted({"budget": {"max_cost_usd": None, "used_cost_usd": 9}})
    assert budget_exhausted({"budget": {"max_turns": 3, "used_turns": 3}})
    ladder = LimitLadder()
    ladder.activate(RUN, {})
    effects = ladder.on_event(
        _ctx(budget={"max_tokens": 10, "used_total_tokens": 10}), _limit("context_window_exceeded")
    )
    assert [e.primitive.name for e in effects if isinstance(e, ProposedPrimitive)] == [
        "escalate",
        "run.pause",
    ]


@pytest.mark.unit
def test_retry_fires_only_for_pending_agent_on_its_timer() -> None:
    ladder = LimitLadder()
    ladder.activate(RUN, {})
    ctx = _ctx()
    prop = _first(ladder.on_event(ctx, _limit("rate_limit", retry_after_seconds=7)))
    assert prop.primitive.params["delay_seconds"] == 7.0
    timer = Event(
        event_id=EventId("ev_timer"),
        run_id=RUN,
        seq=999,
        type="deadline.reached",
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="scheduler"),
        payload={"timer_id": "limit_retry:a", "kind": "limit_retry", "target_id": "a"},
    )
    assert _first(ladder.on_event(ctx, timer)).primitive.name == "agent.restart"
    assert ladder.on_event(ctx, timer) == (), "a stale timer does not restart twice"


@pytest.mark.unit
def test_continuation_prompt_mentions_candidates_and_own_open_objections() -> None:
    text = continuation_prompt(
        {
            "candidates": {
                "c": {
                    "current_revision": 2,
                    "summary": "s2",
                    "objections": [
                        {"actor_id": "a", "revision": 2, "reason": "missing tests"},
                        {"actor_id": "b", "revision": 2, "reason": "other"},
                        {"actor_id": "a", "revision": 1, "reason": "old"},
                    ],
                }
            }
        },
        "a",
        "context_window_exceeded",
    )
    assert "candidate 'c' at revision 2: s2" in text
    assert "missing tests" in text
    assert "other" not in text and "old" not in text
    assert "no candidates" in continuation_prompt({}, "a", "rate_limit")


@pytest.mark.unit
def test_limit_detected_enum_matches_domain_limit_kind() -> None:
    bus = CommandBus()
    env = Envelope(
        envelope_id=EnvelopeId("env_1"),
        command_id=CommandId("cmd_1"),
        run_id=RUN,
        actor=Actor(kind=ActorKind.SERVICE, id="limit_watcher"),
        mode=PrimitiveMode.COMMAND,
        primitive="limit.detected",
        params={"agent_id": "a", "limit_kind": "auth_error", "detail": "d"},
    )
    with pytest.raises(InvalidParamsError):
        bus.dispatch(env)
    spec = bus.registry.get("limit.detected")
    assert spec is not None
    enum = next(p for p in spec.params if p.name == "limit_kind").enum
    assert set(enum or ()) == {k.value for k in LimitKind}
