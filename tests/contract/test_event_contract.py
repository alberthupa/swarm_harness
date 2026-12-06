"""Event and Envelope schema compatibility contract tests (M0-T3, M1-T5)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm_harness.core.domain import (
    CORE_EVENT_SCHEMAS,
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    Event,
    EventFieldSpec,
    EventId,
    EventSchemaCompatibilityError,
    EventSchemaSpec,
    PhaseId,
    PrimitiveMode,
    RunId,
    assert_schema_compatible,
    check_schema_compatibility,
)

GOLDEN_SCHEMA_PATH = Path(__file__).resolve().parent / "golden" / "event_schemas_v1.json"


def _load_golden_schemas() -> dict[str, EventSchemaSpec]:
    raw = json.loads(GOLDEN_SCHEMA_PATH.read_text(encoding="utf-8"))
    return {name: EventSchemaSpec.from_dict(spec) for name, spec in raw.items()}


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


@pytest.mark.schema
def test_core_event_schemas_match_golden_file_and_stay_compatible() -> None:
    golden = _load_golden_schemas()
    assert set(CORE_EVENT_SCHEMAS.keys()) == set(golden.keys())
    for name, expected in golden.items():
        assert CORE_EVENT_SCHEMAS[name].to_dict() == expected.to_dict()
    assert_schema_compatible(golden, CORE_EVENT_SCHEMAS)


@pytest.mark.schema
def test_event_schema_version_bump_lint_catches_incompatible_changes() -> None:
    golden = _load_golden_schemas()

    # 1. Removing a field without version bump MUST fail.
    broken_removed_field = dict(golden)
    broken_removed_field["run.created"] = EventSchemaSpec(
        event_type="run.created",
        schema_version=1,
        fields=(EventFieldSpec("aim", "string", required=True),),
    )
    with pytest.raises(EventSchemaCompatibilityError, match="removed field 'approval_mode'"):
        assert_schema_compatible(golden, broken_removed_field)

    # 2. Changing a field type without version bump MUST fail.
    broken_type_change = dict(golden)
    broken_type_change["run.created"] = EventSchemaSpec(
        event_type="run.created",
        schema_version=1,
        fields=(
            EventFieldSpec("aim", "integer", required=True),
            EventFieldSpec("approval_mode", "string", required=True),
        ),
    )
    violations = check_schema_compatibility(golden, broken_type_change)
    assert any("changed field 'aim' type" in v for v in violations)

    # 3. Adding a required field without version bump MUST fail.
    broken_new_required = dict(golden)
    broken_new_required["run.created"] = EventSchemaSpec(
        event_type="run.created",
        schema_version=1,
        fields=(
            EventFieldSpec("aim", "string", required=True),
            EventFieldSpec("approval_mode", "string", required=True),
            EventFieldSpec("tenant_id", "string", required=True),
        ),
    )
    with pytest.raises(EventSchemaCompatibilityError, match="added required field 'tenant_id'"):
        assert_schema_compatible(golden, broken_new_required)

    # 4. Adding an optional field at v1 is backward-compatible and passes.
    compatible_optional = dict(golden)
    compatible_optional["run.created"] = EventSchemaSpec(
        event_type="run.created",
        schema_version=1,
        fields=(
            EventFieldSpec("aim", "string", required=True),
            EventFieldSpec("approval_mode", "string", required=True),
            EventFieldSpec("tags", "array", required=False),
        ),
    )
    assert_schema_compatible(golden, compatible_optional)

    # 5. Breaking change WITH an explicit schema_version bump (1 -> 2) passes.
    bumped_version = dict(golden)
    bumped_version["run.created"] = EventSchemaSpec(
        event_type="run.created",
        schema_version=2,
        fields=(EventFieldSpec("objective_aim", "string", required=True),),
    )
    assert_schema_compatible(golden, bumped_version)
