"""Command-bus reply and status value types (arch_summary.md §8.2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CommandId, EnvelopeId, EventId, RunId


class CommandStatus(StrEnum):
    """Outcome status of dispatching an envelope through the command bus."""

    ACCEPTED = "accepted"
    PENDING_APPROVAL = "pending_approval"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class CommandReply:
    """Immutable outcome returned by the command bus and cached for idempotent replay."""

    command_id: CommandId
    envelope_id: EnvelopeId
    run_id: RunId
    status: CommandStatus
    event_ids: tuple[EventId, ...] = ()
    events: tuple[Event, ...] = ()
    reason: str | None = None
    error_code: str | None = None
    replayed: bool = False
    result: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.result, MappingProxyType):
            object.__setattr__(self, "result", MappingProxyType(dict(self.result)))

    def as_replayed(self) -> CommandReply:
        """Return an equivalent reply flagged as an idempotent replay."""
        return CommandReply(
            command_id=self.command_id,
            envelope_id=self.envelope_id,
            run_id=self.run_id,
            status=self.status,
            event_ids=self.event_ids,
            events=self.events,
            reason=self.reason,
            error_code=self.error_code,
            replayed=True,
            result=self.result,
        )


__all__ = ["CommandReply", "CommandStatus"]
