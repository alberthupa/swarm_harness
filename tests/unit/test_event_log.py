"""Unit tests for the append-only, per-run in-memory event log (M1-T5)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    BusOnlyMutationError,
    CommandId,
    Envelope,
    EnvelopeId,
    EventId,
    PhaseId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, EmittedEvent, HandlerOutput


class _FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 6, 15, 30, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 42.0


def test_event_log_per_run_sequences_and_provenance() -> None:
    bus = CommandBus(clock=_FixedClock())
    bus.register_handler(
        "blackboard.post",
        lambda ctx: HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="blackboard.posted",
                    payload={"topic": ctx.envelope.params["topic"], "nested": {"k": "v"}},
                    phase_id=PhaseId("phase_01"),
                ),
            )
        ),
    )

    run_a = RunId("run_a")
    run_b = RunId("run_b")

    r_a1 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_a1"),
            command_id=CommandId("cmd_a1"),
            run_id=run_a,
            actor=Actor(kind=ActorKind.USER, id="alice"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.create",
            params={"aim": "Run A"},
        )
    )
    r_b1 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_b1"),
            command_id=CommandId("cmd_b1"),
            run_id=run_b,
            actor=Actor(kind=ActorKind.USER, id="bob"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.create",
            params={"aim": "Run B"},
        )
    )
    r_a2 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_a2"),
            command_id=CommandId("cmd_a2"),
            run_id=run_a,
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
            mode=PrimitiveMode.COMMAND,
            primitive="blackboard.post",
            params={"topic": "ideas", "body": "Use hash index"},
            cause=r_a1.event_ids[0],
        )
    )

    assert bus.event_log.last_seq(run_a) == 2
    assert bus.event_log.last_seq(run_b) == 1
    assert set(bus.event_log.run_ids()) == {run_a, run_b}

    events_a = bus.event_log.events(run_a)
    assert [e.seq for e in events_a] == [1, 2]
    assert events_a[1].actor == Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    assert events_a[1].cause == r_a1.event_ids[0]
    assert events_a[1].run_id == run_a
    assert events_a[1].phase_id == PhaseId("phase_01")
    assert events_a[1].schema_version == 1

    # after_seq filtering
    tail_a = bus.event_log.events(run_a, after_seq=1)
    assert len(tail_a) == 1
    assert tail_a[0].event_id == r_a2.event_ids[0]

    # Lookup by event_id
    fetched = bus.event_log.get_event(run_b, r_b1.event_ids[0])
    assert fetched is not None
    assert fetched.seq == 1
    assert bus.event_log.get_event(run_b, EventId("ev_missing")) is None

    # Mutating returned event payload cannot alter stored log (immutability)
    tail_a[0].payload["nested"]["k"] = "corrupted"
    refetched = bus.event_log.get_event(run_a, r_a2.event_ids[0])
    assert refetched is not None
    assert refetched.payload["nested"]["k"] == "v"


def test_event_log_rejects_forged_token_append() -> None:
    bus = CommandBus(clock=_FixedClock())
    with pytest.raises(BusOnlyMutationError):
        bus.event_log._append_with_token(
            object(),
            run_id=RunId("run_x"),
            event_type="rogue.event",
            actor=Actor(kind=ActorKind.USER, id="mallory"),
            payload={},
            timestamp="2026-12-06T15:30:00Z",
        )
