"""Envelope parsing, schema validation, and revision checking (M1-T2, arch §8.1-§8.2)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain.actor import Actor, ActorKind
from swarm_harness.core.domain.errors import (
    EnvelopeValidationError,
    InvalidParamsError,
    StaleRevisionError,
)
from swarm_harness.core.domain.ids import CommandId, EnvelopeId, EventId, RunId
from swarm_harness.core.domain.primitives import Envelope, PrimitiveMode
from swarm_harness.core.domain.registry import ParamSchema, ParamType, PrimitiveSpec
from swarm_harness.core.kernel.registry import PrimitiveRegistry


def _require_non_empty_str(data: Mapping[str, Any], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise EnvelopeValidationError(
            f"Envelope field '{field}' must be a non-empty string",
            details=(f"{field}: expected non-empty string",),
        )
    return value


def _parse_optional_str(data: Mapping[str, Any], field: str) -> str | None:
    if field not in data or data[field] is None:
        return None
    value = data[field]
    if not isinstance(value, str) or not value.strip():
        raise EnvelopeValidationError(
            f"Envelope field '{field}' must be a non-empty string when provided",
            details=(f"{field}: expected non-empty string",),
        )
    return value


def _parse_expected_revision(raw: Any) -> dict[str, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise EnvelopeValidationError(
            "Envelope field 'expected_revision' must be a mapping of str -> int",
            details=("expected_revision: expected mapping",),
        )
    parsed: dict[str, int] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise EnvelopeValidationError(
                "expected_revision keys must be non-empty strings",
                details=("expected_revision: invalid key",),
            )
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise EnvelopeValidationError(
                f"expected_revision['{k}'] must be a non-negative integer",
                details=(f"expected_revision.{k}: expected non-negative int",),
            )
        parsed[k] = v
    return parsed


def parse_envelope(raw: Envelope | Mapping[str, Any]) -> Envelope:
    """Parse and structurally validate an Envelope (without registry lookup)."""
    if isinstance(raw, Envelope):
        # Validate even pre-built Envelope instances so malformed objects cannot slip through.
        if not str(raw.envelope_id).strip():
            raise EnvelopeValidationError("envelope_id must be non-empty")
        if not str(raw.command_id).strip():
            raise EnvelopeValidationError("command_id must be non-empty")
        if not str(raw.run_id).strip():
            raise EnvelopeValidationError("run_id must be non-empty")
        if not raw.actor.id.strip():
            raise EnvelopeValidationError("actor.id must be non-empty")
        if not raw.primitive.strip():
            raise EnvelopeValidationError("primitive must be non-empty")
        if not isinstance(raw.params, Mapping):
            raise EnvelopeValidationError("params must be a mapping")
        _parse_expected_revision(raw.expected_revision)
        if raw.idempotency_key is not None and not raw.idempotency_key.strip():
            raise EnvelopeValidationError("idempotency_key must be non-empty when provided")
        return raw

    if not isinstance(raw, Mapping):
        raise EnvelopeValidationError("Envelope must be an Envelope instance or mapping")

    envelope_id = EnvelopeId(_require_non_empty_str(raw, "envelope_id"))
    command_id = CommandId(_require_non_empty_str(raw, "command_id"))
    run_id = RunId(_require_non_empty_str(raw, "run_id"))
    primitive = _require_non_empty_str(raw, "primitive")

    raw_actor = raw.get("actor")
    if not isinstance(raw_actor, Mapping):
        raise EnvelopeValidationError("Envelope field 'actor' must be a mapping")
    raw_kind = raw_actor.get("kind")
    try:
        actor_kind = ActorKind(str(raw_kind))
    except ValueError as exc:
        raise EnvelopeValidationError(
            f"Invalid actor.kind '{raw_kind}'",
            details=(f"actor.kind: invalid value '{raw_kind}'",),
        ) from exc
    actor_id = _require_non_empty_str(raw_actor, "id")
    actor = Actor(kind=actor_kind, id=actor_id)

    raw_mode = raw.get("mode", PrimitiveMode.COMMAND.value)
    try:
        mode = PrimitiveMode(str(raw_mode))
    except ValueError as exc:
        raise EnvelopeValidationError(
            f"Invalid envelope mode '{raw_mode}'",
            details=(f"mode: invalid value '{raw_mode}'",),
        ) from exc

    raw_params = raw.get("params", {})
    if not isinstance(raw_params, Mapping):
        raise EnvelopeValidationError(
            "Envelope field 'params' must be a mapping",
            details=("params: expected mapping",),
        )

    expected_revision = _parse_expected_revision(raw.get("expected_revision"))
    raw_cause = _parse_optional_str(raw, "cause")
    cause = EventId(raw_cause) if raw_cause is not None else None
    idempotency_key = _parse_optional_str(raw, "idempotency_key")

    raw_justification = raw.get("justification")
    if raw_justification is not None and not isinstance(raw_justification, str):
        raise EnvelopeValidationError(
            "Envelope field 'justification' must be a string when provided",
            details=("justification: expected string",),
        )

    return Envelope(
        envelope_id=envelope_id,
        command_id=command_id,
        run_id=run_id,
        actor=actor,
        mode=mode,
        primitive=primitive,
        params=dict(raw_params),
        expected_revision=expected_revision,
        cause=cause,
        idempotency_key=idempotency_key,
        justification=raw_justification,
    )


def _matches_param_type(value: Any, expected: ParamType) -> bool:
    if expected is ParamType.ANY:
        return True
    if expected is ParamType.STRING:
        return isinstance(value, str)
    if expected is ParamType.BOOLEAN:
        return isinstance(value, bool)
    if expected is ParamType.INTEGER:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is ParamType.NUMBER:
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value)
    if expected is ParamType.OBJECT:
        return isinstance(value, Mapping)
    return isinstance(value, list)


def _validate_single_param(schema: ParamSchema, value: Any) -> list[str]:
    if value is None:
        if schema.nullable:
            return []
        return [f"param '{schema.name}' cannot be null"]

    if not _matches_param_type(value, schema.type):
        return [
            f"param '{schema.name}' expected type '{schema.type.value}', got {type(value).__name__}"
        ]

    errors: list[str] = []
    if schema.enum and value not in schema.enum:
        allowed = ", ".join(repr(item) for item in schema.enum)
        errors.append(f"param '{schema.name}' value {value!r} not in allowed enum [{allowed}]")

    if schema.type is ParamType.ARRAY and schema.items_type is not None and isinstance(value, list):
        for idx, item in enumerate(value):
            if not _matches_param_type(item, schema.items_type):
                errors.append(
                    f"param '{schema.name}[{idx}]' expected '{schema.items_type.value}', "
                    f"got {type(item).__name__}"
                )

    return errors


def validate_params(params: Mapping[str, Any], spec: PrimitiveSpec) -> dict[str, Any]:
    """Validate envelope params against a PrimitiveSpec; raise InvalidParamsError on mismatch."""
    param_map = spec.param_map()
    errors: list[str] = []

    for schema in spec.params:
        if schema.required and schema.name not in params:
            errors.append(f"missing required param '{schema.name}'")

    if not spec.allow_additional_params:
        for key in sorted(params.keys()):
            if key not in param_map:
                errors.append(f"unknown param '{key}'")

    for key, value in params.items():
        schema_opt = param_map.get(key)
        if schema_opt is not None:
            errors.extend(_validate_single_param(schema_opt, value))

    if errors:
        raise InvalidParamsError(spec.name, tuple(errors))

    return dict(params)


def parse_and_validate_envelope(
    raw: Envelope | Mapping[str, Any],
    registry: PrimitiveRegistry,
) -> tuple[Envelope, PrimitiveSpec]:
    """Parse an envelope, resolve its primitive in the registry, and validate all params."""
    envelope = parse_envelope(raw)
    spec = registry.require(envelope.primitive)
    validate_params(envelope.params, spec)
    return envelope, spec


def validate_expected_revision(
    envelope: Envelope,
    current_revisions: Mapping[str, int],
) -> None:
    """Ensure every revision key in envelope.expected_revision matches current_revisions."""
    if not envelope.expected_revision:
        return
    mismatches: dict[str, int] = {}
    for scope, expected_val in envelope.expected_revision.items():
        actual_val = current_revisions.get(scope, 0)
        if actual_val != expected_val:
            mismatches[scope] = actual_val
    if mismatches:
        raise StaleRevisionError(
            expected=envelope.expected_revision,
            actual={k: current_revisions.get(k, 0) for k in envelope.expected_revision},
        )


__all__ = [
    "parse_and_validate_envelope",
    "parse_envelope",
    "validate_expected_revision",
    "validate_params",
]
