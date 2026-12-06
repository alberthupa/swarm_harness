"""Unit tests for command idempotency and conditional expected_revision apply (M1-T6)."""

from __future__ import annotations

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus


def test_replaying_command_id_returns_recorded_outcome_without_duplicate_events() -> None:
    bus = CommandBus()
    run_id = RunId("run_idem_1")

    env = Envelope(
        envelope_id=EnvelopeId("env_1"),
        command_id=CommandId("cmd_same_1"),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive="topology.reconfigure",
        params={"graph": "mesh"},
    )

    first = bus.dispatch(env)
    second = bus.dispatch(env)

    assert first.status is CommandStatus.ACCEPTED
    assert first.replayed is False
    assert second.status is CommandStatus.ACCEPTED
    assert second.replayed is True
    assert second.event_ids == first.event_ids
    assert second.events == first.events
    assert second.result == first.result
    assert bus.event_log.count(run_id) == 1
    assert bus.state_store.revisions(run_id)["topology"] == 1


def test_idempotency_key_deduplicates_within_run_only() -> None:
    bus = CommandBus()
    run_1 = RunId("run_idem_a")
    run_2 = RunId("run_idem_b")

    first = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_a1"),
            command_id=CommandId("cmd_a1"),
            run_id=run_1,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
            idempotency_key="step-1-mesh",
        )
    )
    retry_same_run = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_a2"),
            command_id=CommandId("cmd_a2_retry"),
            run_id=run_1,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
            idempotency_key="step-1-mesh",
        )
    )
    other_run = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_b1"),
            command_id=CommandId("cmd_b1"),
            run_id=run_2,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
            idempotency_key="step-1-mesh",
        )
    )

    assert retry_same_run.replayed is True
    assert retry_same_run.event_ids == first.event_ids
    assert bus.event_log.count(run_1) == 1

    assert other_run.replayed is False
    assert bus.event_log.count(run_2) == 1


def test_replaying_rejected_and_pending_command_ids_returns_recorded_outcome() -> None:
    bus = CommandBus()
    run_id = RunId("run_idem_outcomes")

    pending_env = Envelope(
        envelope_id=EnvelopeId("env_p1"),
        command_id=CommandId("cmd_p1"),
        run_id=run_id,
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
        mode=PrimitiveMode.PROPOSAL,
        primitive="topology.reconfigure",
        params={"graph": "star"},
    )
    p1 = bus.dispatch(pending_env)
    p2 = bus.dispatch(pending_env)
    assert p1.status is CommandStatus.PENDING_APPROVAL
    assert p2.status is CommandStatus.PENDING_APPROVAL
    assert p2.replayed is True
    assert p2.event_ids == p1.event_ids
    assert bus.event_log.count(run_id) == 1

    denied_env = Envelope(
        envelope_id=EnvelopeId("env_d1"),
        command_id=CommandId("cmd_d1"),
        run_id=run_id,
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
        mode=PrimitiveMode.COMMAND,
        primitive="approval.grant",
        params={"command_id": "cmd_p1"},
    )
    d1 = bus.dispatch(denied_env)
    d2 = bus.dispatch(denied_env)
    assert d1.status is CommandStatus.REJECTED
    assert d2.status is CommandStatus.REJECTED
    assert d2.replayed is True
    assert d2.event_ids == d1.event_ids
    assert bus.event_log.count(run_id) == 2


def test_expected_revision_conditional_apply_and_stale_rejection() -> None:
    bus = CommandBus()
    run_id = RunId("run_rev_1")

    # Initial topology revision is 0 -> matching expected_revision succeeds.
    r1 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_r1"),
            command_id=CommandId("cmd_r1"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "star"},
            expected_revision={"topology": 0},
        )
    )
    assert r1.status is CommandStatus.ACCEPTED
    assert bus.state_store.revisions(run_id)["topology"] == 1

    # Stale expected_revision (still expecting 0) is rejected and logged.
    r2 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_r2"),
            command_id=CommandId("cmd_r2"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
            expected_revision={"topology": 0},
        )
    )
    assert r2.status is CommandStatus.REJECTED
    assert r2.error_code == "stale_revision"
    assert r2.events[0].type == "primitive.rejected"
    assert bus.state_store.snapshot(run_id)["topology_graph"] == "star"
    assert bus.state_store.revisions(run_id)["topology"] == 1

    # Matching revision 1 succeeds.
    env_r3 = Envelope(
        envelope_id=EnvelopeId("env_r3"),
        command_id=CommandId("cmd_r3"),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive="topology.reconfigure",
        params={"graph": "mesh"},
        expected_revision={"topology": 1},
    )
    r3 = bus.dispatch(env_r3)
    assert r3.status is CommandStatus.ACCEPTED
    assert bus.state_store.snapshot(run_id)["topology_graph"] == "mesh"
    assert bus.state_store.revisions(run_id)["topology"] == 2

    # Retrying cmd_r3 with its original expected_revision=1 returns recorded ACCEPTED outcome.
    r3_retry = bus.dispatch(env_r3)
    assert r3_retry.status is CommandStatus.ACCEPTED
    assert r3_retry.replayed is True
    assert r3_retry.event_ids == r3.event_ids
    assert bus.state_store.revisions(run_id)["topology"] == 2
