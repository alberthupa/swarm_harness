"""Checker reproduction tests for M1 findings (project.md §7).

These are NOT part of the required suite; they demonstrate defects the checker
found while auditing M1. They are expected to FAIL against the m1-done tag,
proving the findings. The implementer fixes the production code; do not change
these assertions to make them pass.
"""

from __future__ import annotations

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

# M1-T7 / arch §8.3: internal primitives are callable only by the CORRESPONDING
# service principal. An unrelated service principal must be rejected.
_INTERNAL_TO_PRINCIPAL = {
    "observe_session": "session_observer",
    "agent.heartbeat": "health_monitor",
    "agent.health.changed": "health_monitor",
    "agent.usage": "usage_meter",
    "limit.detected": "limit_watcher",
    "evaluation.completed": "evaluator_service",
    "deadline.reached": "scheduler",
}

_VALID_INTERNAL_PARAMS = {
    "observe_session": {"session_id": "s", "agent_id": "a", "state": "working"},
    "agent.heartbeat": {"agent_id": "a", "session_id": "s", "status": "alive"},
    "agent.health.changed": {
        "agent_id": "a",
        "previous_state": "healthy",
        "new_state": "stalled",
        "reason": "r",
    },
    "agent.usage": {"agent_id": "a", "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0},
    "limit.detected": {"agent_id": "a", "limit_kind": "rate_limit", "detail": "d"},
    "evaluation.completed": {"eval_id": "e", "category": "artifact", "at_seq": 1},
    "deadline.reached": {"timer_id": "t", "kind": "phase_timeout"},
}


@pytest.mark.parametrize(("primitive", "params"), _VALID_INTERNAL_PARAMS.items())
def test_unrelated_service_principal_cannot_call_internal_primitive(
    primitive: str, params: dict[str, object]
) -> None:
    bus = CommandBus()
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId(f"env_unrelated_{primitive}"),
            command_id=CommandId(f"cmd_unrelated_{primitive}"),
            run_id=RunId("run_checker_m1"),
            actor=Actor(kind=ActorKind.SERVICE, id="totally_unrelated_service"),
            mode=PrimitiveMode.COMMAND,
            primitive=primitive,
            params=params,
        )
    )
    assert reply.status is CommandStatus.REJECTED, (
        f"'{primitive}' accepted from unrelated service principal; arch §8.3 requires the "
        f"corresponding service principal only ({_INTERNAL_TO_PRINCIPAL[primitive]})"
    )


def test_state_changing_primitive_without_typed_handler_does_not_silently_succeed() -> None:
    # run.terminate is a state-changing primitive with no typed handler in M1.
    # The generic fallback emits 'primitive.applied' and the command reports
    # ACCEPTED, which lets an unimplemented state change masquerade as done.
    bus = CommandBus()
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_term"),
            command_id=CommandId("cmd_term"),
            run_id=RunId("run_checker_m1_term"),
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.terminate",
            params={"outcome": "aborted"},
        )
    )
    assert reply.events[0].type != "primitive.applied", (
        "run.terminate fell through to the generic stub handler and reported success; "
        "state-changing primitives must have a real typed handler (M1-T4)"
    )
