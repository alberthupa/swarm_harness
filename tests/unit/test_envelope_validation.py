"""Unit tests for envelope parsing, param validation, and revision checking (M1-T2)."""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    EnvelopeValidationError,
    EventId,
    InvalidParamsError,
    PrimitiveMode,
    RunId,
    StaleRevisionError,
    UnknownPrimitiveError,
)
from swarm_harness.core.kernel.registry import load_primitive_registry
from swarm_harness.core.kernel.validation import (
    parse_and_validate_envelope,
    validate_expected_revision,
)


def _valid_raw_envelope(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "envelope_id": "env_001",
        "command_id": "cmd_001",
        "run_id": "run_001",
        "actor": {"kind": "swarm_agent", "id": "bo"},
        "mode": "proposal",
        "primitive": "interaction.switch",
        "params": {"protocol": "adversarial_reasoning", "preserve_competing": True},
        "expected_revision": {"phase": 3, "config": 7},
        "cause": "ev_eval_009",
        "idempotency_key": "bo-turn-4-adv-switch",
        "justification": "Need adversarial pass before converging.",
    }
    base.update(overrides)
    return base


def test_parse_and_validate_valid_envelope_mapping() -> None:
    registry = load_primitive_registry()
    envelope, spec = parse_and_validate_envelope(_valid_raw_envelope(), registry)

    assert envelope.envelope_id == EnvelopeId("env_001")
    assert envelope.command_id == CommandId("cmd_001")
    assert envelope.run_id == RunId("run_001")
    assert envelope.actor == Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    assert envelope.mode is PrimitiveMode.PROPOSAL
    assert envelope.expected_revision == {"phase": 3, "config": 7}
    assert envelope.cause == EventId("ev_eval_009")
    assert envelope.idempotency_key == "bo-turn-4-adv-switch"
    assert spec.name == "interaction.switch"


def test_parse_and_validate_unknown_primitive_rejected() -> None:
    registry = load_primitive_registry()
    raw = _valid_raw_envelope(primitive="teleport.agents", params={})
    with pytest.raises(UnknownPrimitiveError) as exc_info:
        parse_and_validate_envelope(raw, registry)
    assert exc_info.value.primitive == "teleport.agents"


@pytest.mark.parametrize(
    ("primitive", "bad_params", "expected_fragment"),
    [
        ("topology.reconfigure", {}, "missing required param 'graph'"),
        ("topology.reconfigure", {"graph": 123}, "expected type 'string'"),
        ("topology.reconfigure", {"graph": "mesh", "extra": 1}, "unknown param 'extra'"),
        ("run.terminate", {"outcome": "invalid_state"}, "not in allowed enum"),
        ("agent.usage", {"agent_id": "a1", "input_tokens": True, "output_tokens": 5}, "integer"),
        ("agents.reduce", {"agent_ids": ["a1", 42]}, "agent_ids[1]"),
        ("budget.set", {"max_cost_usd": float("nan")}, "expected type 'number'"),
    ],
)
def test_parse_and_validate_bad_params_rejected(
    primitive: str,
    bad_params: dict[str, Any],
    expected_fragment: str,
) -> None:
    registry = load_primitive_registry()
    raw = _valid_raw_envelope(primitive=primitive, params=bad_params)
    with pytest.raises(InvalidParamsError) as exc_info:
        parse_and_validate_envelope(raw, registry)
    assert exc_info.value.primitive == primitive
    assert expected_fragment in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_raw",
    [
        _valid_raw_envelope(envelope_id=""),
        _valid_raw_envelope(command_id="   "),
        _valid_raw_envelope(actor={"kind": "alien", "id": "x"}),
        _valid_raw_envelope(mode="telepathy"),
        _valid_raw_envelope(expected_revision={"phase": True}),
        _valid_raw_envelope(expected_revision={"phase": -1}),
        _valid_raw_envelope(idempotency_key=""),
    ],
)
def test_parse_and_validate_malformed_envelope_rejected(bad_raw: dict[str, Any]) -> None:
    registry = load_primitive_registry()
    with pytest.raises(EnvelopeValidationError):
        parse_and_validate_envelope(bad_raw, registry)


def test_validate_expected_revision_passes_and_rejects_stale() -> None:
    env = Envelope(
        envelope_id=EnvelopeId("env_1"),
        command_id=CommandId("cmd_1"),
        run_id=RunId("run_1"),
        actor=Actor(kind=ActorKind.USER, id="u1"),
        mode=PrimitiveMode.COMMAND,
        primitive="topology.reconfigure",
        params={"graph": "mesh"},
        expected_revision={"phase": 2, "topology": 1},
    )

    validate_expected_revision(env, {"phase": 2, "topology": 1, "config": 5})

    with pytest.raises(StaleRevisionError) as exc_info:
        validate_expected_revision(env, {"phase": 3, "topology": 1})
    assert exc_info.value.expected == {"phase": 2, "topology": 1}
    assert exc_info.value.actual == {"phase": 3, "topology": 1}
