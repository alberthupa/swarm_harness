"""Pure domain contracts for atomic persistence, pending effects, and reconciliation (M2)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from swarm_harness.core.domain.bus import CommandReply, CommandStatus
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CommandId, EnvelopeId, EventId, RunId


class PendingEffectStatus(StrEnum):
    """Lifecycle status of an outbox pending effect committed atomically with events."""

    PENDING = "pending"
    DISPATCHING = "dispatching"
    COMPLETED = "completed"
    AMBIGUOUS = "ambiguous"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class PendingEffect:
    """Durable post-commit side effect with stable identity for restart reconciliation."""

    effect_id: str
    run_id: RunId
    at_seq: int
    kind: str
    target_id: str
    payload: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    supports_dedup: bool = False
    status: PendingEffectStatus = PendingEffectStatus.PENDING
    attempts: int = 0
    last_error: str | None = None
    revision: int = 0

    def __post_init__(self) -> None:
        if not self.effect_id.strip():
            msg = "PendingEffect.effect_id must be non-empty"
            raise ValueError(msg)
        if not self.kind.strip():
            msg = "PendingEffect.kind must be non-empty"
            raise ValueError(msg)
        if not self.target_id.strip():
            msg = "PendingEffect.target_id must be non-empty"
            raise ValueError(msg)
        if self.at_seq < 0:
            msg = f"PendingEffect.at_seq must be >= 0, got {self.at_seq}"
            raise ValueError(msg)
        if self.attempts < 0:
            msg = f"PendingEffect.attempts must be >= 0, got {self.attempts}"
            raise ValueError(msg)
        if not isinstance(self.payload, MappingProxyType):
            object.__setattr__(
                self,
                "payload",
                MappingProxyType(copy.deepcopy(dict(self.payload))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect_id": self.effect_id,
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "kind": self.kind,
            "target_id": self.target_id,
            "payload": copy.deepcopy(dict(self.payload)),
            "supports_dedup": self.supports_dedup,
            "status": self.status.value,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PendingEffect:
        raw_error = data.get("last_error")
        return cls(
            effect_id=str(data["effect_id"]),
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data["at_seq"]),
            kind=str(data["kind"]),
            target_id=str(data["target_id"]),
            payload=dict(data.get("payload", {})),
            supports_dedup=bool(data.get("supports_dedup", False)),
            status=PendingEffectStatus(str(data.get("status", PendingEffectStatus.PENDING.value))),
            attempts=int(data.get("attempts", 0)),
            last_error=str(raw_error) if raw_error is not None else None,
            revision=int(data.get("revision", 0)),
        )


@dataclass(frozen=True, slots=True)
class CommandOutcomeRecord:
    """Durable record of a command's outcome for cross-restart idempotent replay."""

    command_id: CommandId
    envelope_id: EnvelopeId
    run_id: RunId
    status: CommandStatus
    event_ids: tuple[EventId, ...] = ()
    at_seq: int = 0
    idempotency_key: str | None = None
    reason: str | None = None
    error_code: str | None = None
    result: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.result, MappingProxyType):
            object.__setattr__(
                self,
                "result",
                MappingProxyType(copy.deepcopy(dict(self.result))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": str(self.command_id),
            "envelope_id": str(self.envelope_id),
            "run_id": str(self.run_id),
            "status": self.status.value,
            "event_ids": [str(eid) for eid in self.event_ids],
            "at_seq": self.at_seq,
            "idempotency_key": self.idempotency_key,
            "reason": self.reason,
            "error_code": self.error_code,
            "result": copy.deepcopy(dict(self.result)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CommandOutcomeRecord:
        raw_idem = data.get("idempotency_key")
        raw_reason = data.get("reason")
        raw_err = data.get("error_code")
        return cls(
            command_id=CommandId(str(data["command_id"])),
            envelope_id=EnvelopeId(str(data["envelope_id"])),
            run_id=RunId(str(data["run_id"])),
            status=CommandStatus(str(data["status"])),
            event_ids=tuple(EventId(str(eid)) for eid in data.get("event_ids", ())),
            at_seq=int(data.get("at_seq", 0)),
            idempotency_key=str(raw_idem) if raw_idem is not None else None,
            reason=str(raw_reason) if raw_reason is not None else None,
            error_code=str(raw_err) if raw_err is not None else None,
            result=dict(data.get("result", {})),
        )

    @classmethod
    def from_reply(
        cls,
        reply: CommandReply,
        *,
        idempotency_key: str | None = None,
    ) -> CommandOutcomeRecord:
        at_seq = reply.events[-1].seq if reply.events else 0
        return cls(
            command_id=reply.command_id,
            envelope_id=reply.envelope_id,
            run_id=reply.run_id,
            status=reply.status,
            event_ids=reply.event_ids,
            at_seq=at_seq,
            idempotency_key=idempotency_key,
            reason=reply.reason,
            error_code=reply.error_code,
            result=dict(reply.result),
        )

    def to_reply(self, *, events: tuple[Event, ...] = (), replayed: bool = False) -> CommandReply:
        return CommandReply(
            command_id=self.command_id,
            envelope_id=self.envelope_id,
            run_id=self.run_id,
            status=self.status,
            event_ids=self.event_ids,
            events=events,
            reason=self.reason,
            error_code=self.error_code,
            replayed=replayed,
            result=dict(self.result),
        )


@dataclass(frozen=True, slots=True)
class CommitBatch:
    """Single atomic persistence unit: events + projections + pending effects + command outcome."""

    run_id: RunId
    expected_last_seq: int
    events: tuple[Event, ...] = ()
    projections: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    pending_effects: tuple[PendingEffect, ...] = ()
    command_outcome: CommandOutcomeRecord | None = None

    def __post_init__(self) -> None:
        if self.expected_last_seq < 0:
            msg = f"CommitBatch.expected_last_seq must be >= 0, got {self.expected_last_seq}"
            raise ValueError(msg)
        if not isinstance(self.projections, MappingProxyType):
            frozen_proj = {
                str(name): copy.deepcopy(dict(data)) for name, data in self.projections.items()
            }
            object.__setattr__(self, "projections", MappingProxyType(frozen_proj))


class ExternalTargetState(StrEnum):
    """Observed state of an external session/job during restart reconciliation."""

    NOT_FOUND = "not_found"
    ACTIVE = "active"
    COMPLETED = "completed"
    UNKNOWN = "unknown"


@runtime_checkable
class ReconciliationProbe(Protocol):
    """Port used on startup to inspect whether an external session/job already exists."""

    def inspect(self, effect: PendingEffect) -> ExternalTargetState: ...


@runtime_checkable
class EffectDispatcher(Protocol):
    """Port used strictly after commit to execute external side effects."""

    def dispatch(self, effect: PendingEffect) -> None: ...


@runtime_checkable
class LogRepairable(Protocol):
    """Optional storage capability to repair/sync append-only log files on startup."""

    def sync_events_jsonl(self, run_id: RunId | None = None) -> int: ...


@dataclass(frozen=True, slots=True)
class AmbiguousDelivery:
    """Recorded delivery whose external completion could not be proven after a crash."""

    effect_id: str
    run_id: RunId
    kind: str
    target_id: str
    reason: str
    attempts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect_id": self.effect_id,
            "run_id": str(self.run_id),
            "kind": self.kind,
            "target_id": self.target_id,
            "reason": self.reason,
            "attempts": self.attempts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AmbiguousDelivery:
        return cls(
            effect_id=str(data["effect_id"]),
            run_id=RunId(str(data["run_id"])),
            kind=str(data["kind"]),
            target_id=str(data["target_id"]),
            reason=str(data["reason"]),
            attempts=int(data["attempts"]),
        )


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Summary returned by RestartReconciler after recovering persisted runs and pending effects."""

    runs_checked: tuple[RunId, ...] = ()
    projections_rebuilt: tuple[RunId, ...] = ()
    reconciled_completed: tuple[str, ...] = ()
    retried_completed: tuple[str, ...] = ()
    ambiguous_deliveries: tuple[AmbiguousDelivery, ...] = ()
    failed_effects: tuple[str, ...] = ()


__all__ = [
    "AmbiguousDelivery",
    "CommandOutcomeRecord",
    "CommitBatch",
    "EffectDispatcher",
    "ExternalTargetState",
    "LogRepairable",
    "PendingEffect",
    "PendingEffectStatus",
    "ReconciliationProbe",
    "ReconciliationReport",
]
