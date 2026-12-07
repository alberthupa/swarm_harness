"""Unit tests proving internal primitives require their corresponding service principal (M1-T7)."""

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
    PermissionRule,
    PrimitiveCategory,
    PrimitiveMode,
    PrimitiveSpec,
    RunId,
)
from swarm_harness.core.kernel import (
    AuthorityGuard,
    CommandBus,
    InMemoryAuthorityStateView,
    PrimitiveRegistry,
)

INTERNAL_PRIMITIVE_CASES: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        "observe_session",
        "session_observer",
        {"session_id": "sess_1", "agent_id": "bo", "state": "working"},
    ),
    (
        "agent.heartbeat",
        "health_monitor",
        {"agent_id": "bo", "session_id": "sess_1", "status": "alive"},
    ),
    (
        "agent.health.changed",
        "health_monitor",
        {
            "agent_id": "bo",
            "previous_state": "healthy",
            "new_state": "stalled",
            "reason": "No progress for 120s",
        },
    ),
    (
        "agent.usage",
        "usage_meter",
        {"agent_id": "bo", "input_tokens": 1200, "output_tokens": 350, "cost_usd": 0.02},
    ),
    (
        "limit.detected",
        "limit_watcher",
        {"agent_id": "bo", "limit_kind": "rate_limit", "detail": "HTTP 429"},
    ),
    (
        "evaluation.completed",
        "evaluator_service",
        {"eval_id": "eval_1", "category": "artifact", "at_seq": 5},
    ),
    (
        "deadline.reached",
        "scheduler",
        {"timer_id": "timer_1", "kind": "phase_timeout"},
    ),
)

NON_SERVICE_ACTORS: tuple[ActorKind, ...] = (
    ActorKind.USER,
    ActorKind.OPERATOR,
    ActorKind.SWARM_AGENT,
    ActorKind.POLICY,
)


@pytest.mark.parametrize(("primitive", "_principal", "params"), INTERNAL_PRIMITIVE_CASES)
@pytest.mark.parametrize("actor_kind", NON_SERVICE_ACTORS)
def test_non_service_actors_rejected_for_internal_primitives(
    primitive: str,
    _principal: str,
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


@pytest.mark.parametrize(("primitive", "expected_principal", "params"), INTERNAL_PRIMITIVE_CASES)
def test_unrelated_and_cross_service_principals_rejected(
    primitive: str,
    expected_principal: str,
    params: dict[str, Any],
) -> None:
    bus = CommandBus()
    run_id = RunId("run_internal_wrong_svc")
    wrong_principal = "scheduler" if expected_principal != "scheduler" else "health_monitor"

    for bad_svc in ("totally_unrelated_service", wrong_principal):
        reply = bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{primitive}_{bad_svc}"),
                command_id=CommandId(f"cmd_{primitive}_{bad_svc}"),
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id=bad_svc),
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params,
            )
        )
        assert reply.status is CommandStatus.REJECTED
        assert reply.error_code == "service_principal_not_allowed"
        assert reply.events[0].type == "primitive.rejected"


@pytest.mark.parametrize(("primitive", "expected_principal", "params"), INTERNAL_PRIMITIVE_CASES)
def test_corresponding_service_principal_allowed_for_internal_primitives(
    primitive: str,
    expected_principal: str,
    params: dict[str, Any],
) -> None:
    bus = CommandBus()
    run_id = RunId("run_internal_ok")
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId(f"env_{primitive}_svc"),
            command_id=CommandId(f"cmd_{primitive}_svc"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SERVICE, id=expected_principal),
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
            actor=Actor(kind=ActorKind.SERVICE, id="session_observer"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
        )
    )
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "service_cannot_call_non_internal"


def test_registry_and_guard_fail_closed_when_internal_principals_missing() -> None:
    with pytest.raises(ValueError, match="allowed_service_principals"):
        PrimitiveRegistry.from_schema_dict(
            {
                "version": 1,
                "primitives": [
                    {
                        "name": "internal.unbound",
                        "category": "internal",
                        "internal_only": True,
                        "default_permissions": {k.value: "deny" for k in ActorKind}
                        | {"service": "allow"},
                        "params": [],
                    }
                ],
            }
        )

    unbound_spec = PrimitiveSpec(
        name="internal.unbound",
        category=PrimitiveCategory.INTERNAL,
        description="Unbound internal primitive",
        internal_only=True,
        allowed_service_principals=(),
        default_permissions={
            ActorKind.USER: PermissionRule.DENY,
            ActorKind.OPERATOR: PermissionRule.DENY,
            ActorKind.SWARM_AGENT: PermissionRule.DENY,
            ActorKind.POLICY: PermissionRule.DENY,
            ActorKind.SERVICE: PermissionRule.ALLOW,
        },
    )
    env = Envelope(
        envelope_id=EnvelopeId("env_unbound"),
        command_id=CommandId("cmd_unbound"),
        run_id=RunId("run_unbound"),
        actor=Actor(kind=ActorKind.SERVICE, id="any_service"),
        mode=PrimitiveMode.COMMAND,
        primitive="internal.unbound",
        params={},
    )
    decision = AuthorityGuard().authorize(env, unbound_spec, InMemoryAuthorityStateView())
    assert decision.is_denied
    assert decision.code == "service_principal_not_configured"
