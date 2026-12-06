"""Unit tests proving internal primitives are callable only by service principals (M1-T7)."""

from __future__ import annotations

from typing import Any

import pytest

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

INTERNAL_PRIMITIVES_WITH_VALID_PARAMS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "observe_session",
        {"session_id": "sess_1", "agent_id": "bo", "state": "working"},
    ),
    (
        "agent.heartbeat",
        {"agent_id": "bo", "session_id": "sess_1", "status": "alive"},
    ),
    (
        "agent.health.changed",
        {
            "agent_id": "bo",
            "previous_state": "healthy",
            "new_state": "stale",
            "reason": "No progress for 120s",
        },
    ),
    (
        "agent.usage",
        {"agent_id": "bo", "input_tokens": 1200, "output_tokens": 350, "cost_usd": 0.02},
    ),
    (
        "limit.detected",
        {"agent_id": "bo", "limit_kind": "rate_limit", "detail": "HTTP 429"},
    ),
    (
        "evaluation.completed",
        {"eval_id": "eval_1", "category": "artifact", "at_seq": 5},
    ),
    (
        "deadline.reached",
        {"timer_id": "timer_1", "kind": "phase_timeout"},
    ),
)

NON_SERVICE_ACTORS: tuple[ActorKind, ...] = (
    ActorKind.USER,
    ActorKind.OPERATOR,
    ActorKind.SWARM_AGENT,
    ActorKind.POLICY,
)


@pytest.mark.parametrize(("primitive", "params"), INTERNAL_PRIMITIVES_WITH_VALID_PARAMS)
@pytest.mark.parametrize("actor_kind", NON_SERVICE_ACTORS)
def test_non_service_actors_rejected_for_internal_primitives(
    primitive: str,
    params: dict[str, Any],
    actor_kind: ActorKind,
) -> None:
    bus = CommandBus()
    run_id = RunId("run_internal_guard")
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId(f"env_{primitive}_{actor_kind.value}"),
            command_id=CommandId(f"cmd_{primitive}_{actor_kind.value}"),
            run_id=run_id,
            actor=Actor(kind=actor_kind, id="not_a_service"),
            mode=PrimitiveMode.COMMAND,
            primitive=primitive,
            params=params,
        )
    )
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "internal_principal_required"
    assert reply.events[0].type == "primitive.rejected"


@pytest.mark.parametrize(("primitive", "params"), INTERNAL_PRIMITIVES_WITH_VALID_PARAMS)
def test_service_principal_allowed_for_internal_primitives(
    primitive: str,
    params: dict[str, Any],
) -> None:
    bus = CommandBus()
    run_id = RunId("run_internal_ok")
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId(f"env_{primitive}_svc"),
            command_id=CommandId(f"cmd_{primitive}_svc"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SERVICE, id="health_monitor"),
            mode=PrimitiveMode.COMMAND,
            primitive=primitive,
            params=params,
        )
    )
    assert reply.status is CommandStatus.ACCEPTED
    assert reply.events[0].type == "internal.signal.recorded"
    assert reply.events[0].payload["primitive"] == primitive


def test_service_principal_cannot_call_non_internal_primitives() -> None:
    bus = CommandBus()
    run_id = RunId("run_svc_blocked")
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_svc_bad"),
            command_id=CommandId("cmd_svc_bad"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SERVICE, id="session_adapter"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
        )
    )
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "service_cannot_call_non_internal"
