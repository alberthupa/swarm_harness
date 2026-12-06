"""Event and Envelope schema compatibility contract tests."""

from __future__ import annotations

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PhaseId,
    PrimitiveMode,
    RunId,
)


@pytest.mark.schema
def test_event_v1_contract_required_fields() -> None:
    raw = {
        "event_id": "ev_0001",
        "run_id": "run_0001",
        "seq": 1,
        "type": "run.created",
        "schema_version": 1,
        "timestamp": "2026-12-06T12:00:00Z",
        "actor": {"kind": "user", "id": "albert"},
        "payload": {"aim": "Optimize parser"},
        "phase_id": "phase_01",
        "cause": "ev_0000",
    }
    event = Event.from_dict(raw)
    assert event.event_id == EventId("ev_0001")
    assert event.run_id == RunId("run_0001")
    assert event.phase_id == PhaseId("phase_01")
    assert event.cause == EventId("ev_0000")
    assert event.schema_version == 1
    assert event.to_dict() == raw


@pytest.mark.schema
def test_envelope_v1_contract_required_fields() -> None:
    raw = {
        "envelope_id": "env_0001",
        "command_id": "cmd_0001",
        "run_id": "run_0001",
        "actor": {"kind": "swarm_agent", "id": "bo"},
        "mode": "proposal",
        "primitive": "interaction.switch",
        "params": {"protocol": "deliberation"},
    }
    envelope = Envelope.from_dict(raw)
    assert envelope.envelope_id == EnvelopeId("env_0001")
    assert envelope.command_id == CommandId("cmd_0001")
    assert envelope.actor == Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    assert envelope.mode is PrimitiveMode.PROPOSAL
    assert envelope.to_dict() == raw
