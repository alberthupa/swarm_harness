"""Module tests driving primitives end-to-end through CommandBus pipeline (M1-T4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EventId,
    PhaseId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
)


class _FakeClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 12, 6, 15, 0, 0, tzinfo=UTC)
        self._mono = 100.0

    def now(self) -> datetime:
        current = self._now
        self._now += timedelta(seconds=1)
        return current

    def monotonic(self) -> float:
        current = self._mono
        self._mono += 1.0
        return current


@pytest.mark.module
def test_command_bus_drives_lifecycle_and_emits_ordered_events() -> None:
    clock = _FakeClock()
    bus = CommandBus(clock=clock)
    run_id = RunId("run_mod_01")

    # 1. User creates run (default supervised mode)
    r1 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_1"),
            command_id=CommandId("cmd_1"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.create",
            params={"aim": "Optimize SQLite query planner"},
        )
    )
    assert r1.status is CommandStatus.ACCEPTED
    assert len(r1.events) == 1
    assert r1.events[0].type == "run.created"
    assert r1.events[0].seq == 1
    assert r1.events[0].timestamp == "2026-12-06T15:00:00Z"
    assert bus.state_store.snapshot(run_id)["approval_mode"] == "supervised"

    # 2. User reconfigures topology
    r2 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_2"),
            command_id=CommandId("cmd_2"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
            cause=r1.event_ids[0],
        )
    )
    assert r2.status is CommandStatus.ACCEPTED
    assert r2.events[0].type == "topology.reconfigured"
    assert r2.events[0].seq == 2
    assert r2.events[0].cause == r1.event_ids[0]
    assert bus.state_store.snapshot(run_id)["topology_graph"] == "mesh"
    assert bus.state_store.revisions(run_id)["topology"] == 1

    # 3. Swarm agent proposes interaction switch in supervised mode -> pending_approval
    r3 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_3"),
            command_id=CommandId("cmd_3"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
            mode=PrimitiveMode.PROPOSAL,
            primitive="interaction.switch",
            params={"protocol": "adversarial_reasoning", "preserve_competing": True},
            cause=r2.event_ids[0],
        )
    )
    assert r3.status is CommandStatus.PENDING_APPROVAL
    assert r3.events[0].type == "primitive.pending_approval"
    assert r3.events[0].seq == 3
    assert "cmd_3" in bus.state_store.snapshot(run_id)["pending_approvals"]

    # 4. User locks topology; swarm agent attempt is rejected and audited
    r4 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_4"),
            command_id=CommandId("cmd_4"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="lock.set",
            params={"dimension": "topology", "reason": "Keep mesh fixed for benchmark"},
        )
    )
    assert r4.status is CommandStatus.ACCEPTED
    assert "topology" in bus.state_store.snapshot(run_id)["locks"]

    r5 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_5"),
            command_id=CommandId("cmd_5"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
            mode=PrimitiveMode.PROPOSAL,
            primitive="topology.reconfigure",
            params={"graph": "star"},
        )
    )
    assert r5.status is CommandStatus.REJECTED
    assert r5.error_code == "dimension_locked"
    assert r5.events[0].type == "primitive.rejected"
    assert bus.state_store.snapshot(run_id)["topology_graph"] == "mesh"

    # 5. Full ordered event sequence recorded in event log
    all_events = bus.event_log.events(run_id)
    assert [e.type for e in all_events] == [
        "run.created",
        "topology.reconfigured",
        "primitive.pending_approval",
        "lock.updated",
        "primitive.rejected",
    ]
    assert [e.seq for e in all_events] == [1, 2, 3, 4, 5]


@pytest.mark.module
def test_command_bus_supports_custom_typed_handler() -> None:
    bus = CommandBus(clock=_FakeClock())
    run_id = RunId("run_custom_01")

    def handle_blackboard_post(ctx: CommandContext) -> HandlerOutput:
        return HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="blackboard.posted",
                    payload={
                        "topic": ctx.envelope.params["topic"],
                        "body": ctx.envelope.params["body"],
                    },
                    phase_id=PhaseId("phase_explore"),
                ),
            ),
            result={"posted_topic": ctx.envelope.params["topic"]},
        )

    bus.register_handler("blackboard.post", handle_blackboard_post)

    reply = bus.dispatch(
        {
            "envelope_id": "env_bb_1",
            "command_id": "cmd_bb_1",
            "run_id": str(run_id),
            "actor": {"kind": "swarm_agent", "id": "ada"},
            "mode": "command",
            "primitive": "blackboard.post",
            "params": {"topic": "perf", "body": "Profiled hot loop"},
            "cause": str(EventId("ev_trigger_1")),
        }
    )

    assert reply.status is CommandStatus.ACCEPTED
    assert reply.result["posted_topic"] == "perf"
    assert reply.events[0].type == "blackboard.posted"
    assert reply.events[0].phase_id == PhaseId("phase_explore")
    assert reply.events[0].cause == EventId("ev_trigger_1")
    assert reply.events[0].actor == Actor(kind=ActorKind.SWARM_AGENT, id="ada")


@pytest.mark.module
def test_unregistered_state_changing_primitive_is_rejected_not_silently_accepted() -> None:
    bus = CommandBus(clock=_FakeClock())
    run_id = RunId("run_unhandled_01")

    rejected = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_term_1"),
            command_id=CommandId("cmd_term_1"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.terminate",
            params={"outcome": "aborted", "reason": "manual stop"},
        )
    )
    assert rejected.status is CommandStatus.REJECTED
    assert rejected.error_code == "handler_not_implemented"
    assert len(rejected.events) == 1
    assert rejected.events[0].type == "primitive.rejected"
    assert rejected.events[0].payload["error_code"] == "handler_not_implemented"

    # Read-only queries work without emitting fake mutation events.
    status_reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_status_1"),
            command_id=CommandId("cmd_status_1"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.status",
            params={},
        )
    )
    assert status_reply.status is CommandStatus.ACCEPTED
    assert status_reply.events == ()
    assert status_reply.result["snapshot"]["run_id"] == str(run_id)

    # Once a typed handler is registered, the state-changing primitive succeeds cleanly.
    bus.register_handler(
        "run.terminate",
        lambda ctx: HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="run.terminated",
                    payload={"outcome": ctx.envelope.params["outcome"]},
                ),
            ),
            result={"outcome": ctx.envelope.params["outcome"]},
        ),
    )
    accepted = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_term_2"),
            command_id=CommandId("cmd_term_2"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.terminate",
            params={"outcome": "aborted"},
        )
    )
    assert accepted.status is CommandStatus.ACCEPTED
    assert accepted.events[0].type == "run.terminated"
    assert accepted.result["outcome"] == "aborted"
