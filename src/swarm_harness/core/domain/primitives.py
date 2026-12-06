"""Primitive and Envelope value types (arch_summary.md §8.1)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from swarm_harness.core.domain.actor import Actor
from swarm_harness.core.domain.ids import CommandId, EnvelopeId, EventId, RunId


class PrimitiveMode(StrEnum):
    """Whether a primitive is submitted as a direct command or a proposal."""

    COMMAND = "command"
    PROPOSAL = "proposal"


@dataclass(frozen=True, slots=True)
class Primitive:
    """A named swarm action and its structured parameters."""

    name: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Primitive:
        raw_params = data.get("params", {})
        return cls(name=str(data["name"]), params=dict(raw_params))


@dataclass(frozen=True, slots=True)
class Envelope:
    """Authenticated, idempotent command-bus envelope (arch_summary.md §8.1)."""

    envelope_id: EnvelopeId
    command_id: CommandId
    run_id: RunId
    actor: Actor
    mode: PrimitiveMode
    primitive: str
    params: dict[str, Any] = field(default_factory=dict)
    expected_revision: dict[str, int] | None = None
    cause: EventId | None = None
    idempotency_key: str | None = None
    justification: str | None = None

    def to_primitive(self) -> Primitive:
        """Return the enclosed Primitive value object."""
        return Primitive(name=self.primitive, params=dict(self.params))

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "envelope_id": str(self.envelope_id),
            "command_id": str(self.command_id),
            "run_id": str(self.run_id),
            "actor": self.actor.to_dict(),
            "mode": self.mode.value,
            "primitive": self.primitive,
            "params": dict(self.params),
        }
        if self.expected_revision is not None:
            data["expected_revision"] = dict(self.expected_revision)
        if self.cause is not None:
            data["cause"] = str(self.cause)
        if self.idempotency_key is not None:
            data["idempotency_key"] = self.idempotency_key
        if self.justification is not None:
            data["justification"] = self.justification
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Envelope:
        raw_expected = data.get("expected_revision")
        expected_revision = (
            {str(k): int(v) for k, v in raw_expected.items()} if raw_expected is not None else None
        )
        raw_cause = data.get("cause")
        raw_idem = data.get("idempotency_key")
        raw_just = data.get("justification")
        return cls(
            envelope_id=EnvelopeId(str(data["envelope_id"])),
            command_id=CommandId(str(data["command_id"])),
            run_id=RunId(str(data["run_id"])),
            actor=Actor.from_dict(data["actor"]),
            mode=PrimitiveMode(str(data["mode"])),
            primitive=str(data["primitive"]),
            params=dict(data.get("params", {})),
            expected_revision=expected_revision,
            cause=EventId(str(raw_cause)) if raw_cause is not None else None,
            idempotency_key=str(raw_idem) if raw_idem is not None else None,
            justification=str(raw_just) if raw_just is not None else None,
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> Envelope:
        parsed: dict[str, Any] = json.loads(raw)
        return cls.from_dict(parsed)


__all__ = ["Envelope", "Primitive", "PrimitiveMode"]
