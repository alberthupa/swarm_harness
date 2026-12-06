"""Versioned domain event contract (arch_summary.md §3.2, §8.5, §13.1)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from swarm_harness.core.domain.actor import Actor
from swarm_harness.core.domain.ids import EventId, PhaseId, RunId


@dataclass(frozen=True, slots=True)
class Event:
    """Immutable, append-only event record carrying full provenance."""

    event_id: EventId
    run_id: RunId
    seq: int
    type: str
    timestamp: str
    actor: Actor
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1
    phase_id: PhaseId | None = None
    cause: EventId | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "event_id": str(self.event_id),
            "run_id": str(self.run_id),
            "seq": self.seq,
            "type": self.type,
            "schema_version": self.schema_version,
            "timestamp": self.timestamp,
            "actor": self.actor.to_dict(),
            "payload": dict(self.payload),
        }
        if self.phase_id is not None:
            data["phase_id"] = str(self.phase_id)
        if self.cause is not None:
            data["cause"] = str(self.cause)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Event:
        raw_phase = data.get("phase_id")
        raw_cause = data.get("cause")
        return cls(
            event_id=EventId(str(data["event_id"])),
            run_id=RunId(str(data["run_id"])),
            seq=int(data["seq"]),
            type=str(data["type"]),
            schema_version=int(data.get("schema_version", 1)),
            timestamp=str(data["timestamp"]),
            actor=Actor.from_dict(data["actor"]),
            payload=dict(data.get("payload", {})),
            phase_id=PhaseId(str(raw_phase)) if raw_phase is not None else None,
            cause=EventId(str(raw_cause)) if raw_cause is not None else None,
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> Event:
        parsed: dict[str, Any] = json.loads(raw)
        return cls.from_dict(parsed)


__all__ = ["Event"]
