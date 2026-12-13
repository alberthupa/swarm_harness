"""Authenticated actor identity types (arch_summary.md §8.1, §8.4)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ActorKind(StrEnum):
    """Principal class submitting a primitive or emitting an event."""

    USER = "user"
    OPERATOR = "operator"
    SWARM_AGENT = "swarm_agent"
    POLICY = "policy"
    SERVICE = "service"


@dataclass(frozen=True, slots=True)
class Actor:
    """Authenticated principal identity carried on envelopes and events."""

    kind: ActorKind
    id: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "id": self.id}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Actor:
        return cls(kind=ActorKind(str(data["kind"])), id=str(data["id"]))


__all__ = ["Actor", "ActorKind"]
