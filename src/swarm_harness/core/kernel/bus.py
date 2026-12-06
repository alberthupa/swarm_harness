"""Command bus: the single validated, authorized, audited write path (M1-T4, M1-T6, M1-T7)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain.authority import ApprovalMode, BudgetHook
from swarm_harness.core.domain.bus import CommandReply, CommandStatus
from swarm_harness.core.domain.errors import StaleRevisionError
from swarm_harness.core.domain.event_schemas import EVENT_SCHEMA_VERSION
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CommandId, PhaseId, RunId
from swarm_harness.core.domain.ports import Clock
from swarm_harness.core.domain.primitives import Envelope
from swarm_harness.core.domain.registry import PrimitiveSpec
from swarm_harness.core.kernel.authority import AuthorityGuard
from swarm_harness.core.kernel.eventlog import InMemoryEventLog, _BusWriteToken
from swarm_harness.core.kernel.registry import PrimitiveRegistry, load_primitive_registry
from swarm_harness.core.kernel.state import KernelStateStore
from swarm_harness.core.kernel.validation import (
    parse_and_validate_envelope,
    validate_expected_revision,
)


class SystemClock:
    """Default wall + monotonic clock implementation."""

    def now(self) -> datetime:
        return datetime.now(tz=UTC)

    def monotonic(self) -> float:
        return time.monotonic()


@dataclass(frozen=True, slots=True)
class CommandContext:
    """Read-only context supplied to a typed command handler inside CommandBus."""

    envelope: Envelope
    spec: PrimitiveSpec
    state_snapshot: Mapping[str, Any]
    revisions: Mapping[str, int]
    current_phase_id: PhaseId | None


@dataclass(frozen=True, slots=True)
class EmittedEvent:
    """Event payload produced by a command handler for atomic bus commit."""

    event_type: str
    payload: Mapping[str, Any]
    schema_version: int = EVENT_SCHEMA_VERSION
    phase_id: PhaseId | None = None


@dataclass(frozen=True, slots=True)
class HandlerOutput:
    """Typed return value of a command handler (events to emit + optional reply payload)."""

    events: tuple[EmittedEvent, ...]
    result: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


CommandHandler = Callable[[CommandContext], HandlerOutput]


def _default_handler_for_run_create(ctx: CommandContext) -> HandlerOutput:
    approval_mode = str(ctx.envelope.params.get("approval_mode", ApprovalMode.SUPERVISED.value))
    payload = {
        "aim": ctx.envelope.params["aim"],
        "approval_mode": approval_mode,
    }
    return HandlerOutput(
        events=(EmittedEvent(event_type="run.created", payload=payload),),
        result={"run_id": str(ctx.envelope.run_id), "approval_mode": approval_mode},
    )


def _default_handler_for_topology_reconfigure(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {"graph": ctx.envelope.params["graph"]}
    if "edges" in ctx.envelope.params:
        payload["edges"] = ctx.envelope.params["edges"]
    if "roles" in ctx.envelope.params:
        payload["roles"] = ctx.envelope.params["roles"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="topology.reconfigured", payload=payload),),
        result={"graph": payload["graph"]},
    )


def _default_handler_for_interaction_switch(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {"protocol": ctx.envelope.params["protocol"]}
    if "preserve_competing" in ctx.envelope.params:
        payload["preserve_competing"] = ctx.envelope.params["preserve_competing"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="interaction.switched", payload=payload),),
        result={"protocol": payload["protocol"]},
    )


def _default_handler_for_lock_set(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {
        "dimension": ctx.envelope.params["dimension"],
        "locked": True,
    }
    if "reason" in ctx.envelope.params:
        payload["reason"] = ctx.envelope.params["reason"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="lock.updated", payload=payload),),
        result={"dimension": payload["dimension"], "locked": True},
    )


def _default_handler_for_lock_clear(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {
        "dimension": ctx.envelope.params["dimension"],
        "locked": False,
    }
    if "reason" in ctx.envelope.params:
        payload["reason"] = ctx.envelope.params["reason"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="lock.updated", payload=payload),),
        result={"dimension": payload["dimension"], "locked": False},
    )


def _default_handler_for_approval_grant(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {"command_id": ctx.envelope.params["command_id"]}
    if "note" in ctx.envelope.params:
        payload["note"] = ctx.envelope.params["note"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="approval.granted", payload=payload),),
        result={"command_id": payload["command_id"], "granted": True},
    )


def _default_handler_for_approval_deny(ctx: CommandContext) -> HandlerOutput:
    payload: dict[str, Any] = {
        "command_id": ctx.envelope.params["command_id"],
        "reason": ctx.envelope.params["reason"],
    }
    return HandlerOutput(
        events=(EmittedEvent(event_type="approval.denied", payload=payload),),
        result={"command_id": payload["command_id"], "granted": False},
    )


def _default_handler_for_internal_signal(ctx: CommandContext) -> HandlerOutput:
    return HandlerOutput(
        events=(
            EmittedEvent(
                event_type="internal.signal.recorded",
                payload={
                    "primitive": ctx.envelope.primitive,
                    "params": dict(ctx.envelope.params),
                },
            ),
        ),
        result={"primitive": ctx.envelope.primitive},
    )


def _default_read_only_query_handler(ctx: CommandContext) -> HandlerOutput:
    return HandlerOutput(
        events=(),
        result={"primitive": ctx.envelope.primitive, "snapshot": dict(ctx.state_snapshot)},
    )


_BUILTIN_HANDLERS: Mapping[str, CommandHandler] = MappingProxyType(
    {
        "run.create": _default_handler_for_run_create,
        "topology.reconfigure": _default_handler_for_topology_reconfigure,
        "interaction.switch": _default_handler_for_interaction_switch,
        "lock.set": _default_handler_for_lock_set,
        "lock.clear": _default_handler_for_lock_clear,
        "approval.grant": _default_handler_for_approval_grant,
        "approval.deny": _default_handler_for_approval_deny,
        "observe_session": _default_handler_for_internal_signal,
        "agent.heartbeat": _default_handler_for_internal_signal,
        "agent.health.changed": _default_handler_for_internal_signal,
        "agent.usage": _default_handler_for_internal_signal,
        "limit.detected": _default_handler_for_internal_signal,
        "evaluation.completed": _default_handler_for_internal_signal,
        "deadline.reached": _default_handler_for_internal_signal,
    }
)


class CommandBus:
    """Single choke point: parse -> validate -> idempotency -> revision -> authorize -> apply."""

    def __init__(
        self,
        *,
        registry: PrimitiveRegistry | None = None,
        authority_guard: AuthorityGuard | None = None,
        clock: Clock | None = None,
        budget_hook: BudgetHook | None = None,
    ) -> None:
        self._write_token = _BusWriteToken()
        self._registry = registry if registry is not None else load_primitive_registry()
        self._guard = authority_guard if authority_guard is not None else AuthorityGuard()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._budget_hook = budget_hook
        self._event_log = InMemoryEventLog(owner_token=self._write_token)
        self._state = KernelStateStore(owner_token=self._write_token)
        self._handlers: dict[str, CommandHandler] = dict(_BUILTIN_HANDLERS)
        self._outcomes_by_command_id: dict[CommandId, CommandReply] = {}
        self._outcomes_by_idem_key: dict[tuple[RunId, str], CommandReply] = {}

    @property
    def registry(self) -> PrimitiveRegistry:
        return self._registry

    @property
    def event_log(self) -> InMemoryEventLog:
        return self._event_log

    @property
    def state_store(self) -> KernelStateStore:
        return self._state

    def register_handler(self, primitive_name: str, handler: CommandHandler) -> None:
        """Register or replace a typed command handler for a registered primitive."""
        self._registry.require(primitive_name)
        self._handlers[primitive_name] = handler

    def _now_iso(self) -> str:
        ts = self._clock.now().astimezone(UTC).replace(microsecond=0).isoformat()
        return ts.replace("+00:00", "Z")

    def _commit_events(
        self,
        envelope: Envelope,
        emitted: tuple[EmittedEvent, ...],
        *,
        default_phase_id: PhaseId | None,
    ) -> tuple[Event, ...]:
        timestamp = self._now_iso()
        committed: list[Event] = []
        for item in emitted:
            ev = self._event_log._append_with_token(
                self._write_token,
                run_id=envelope.run_id,
                event_type=item.event_type,
                actor=envelope.actor,
                payload=item.payload,
                timestamp=timestamp,
                phase_id=item.phase_id if item.phase_id is not None else default_phase_id,
                cause=envelope.cause,
                schema_version=item.schema_version,
            )
            self._state._apply_event_with_token(self._write_token, ev)
            committed.append(ev)
        return tuple(committed)

    def _record_outcome(self, envelope: Envelope, reply: CommandReply) -> CommandReply:
        self._outcomes_by_command_id[envelope.command_id] = reply
        if envelope.idempotency_key is not None:
            self._outcomes_by_idem_key[(envelope.run_id, envelope.idempotency_key)] = reply
        return reply

    def dispatch(self, raw: Envelope | Mapping[str, Any]) -> CommandReply:
        """Execute the full command-bus pipeline for one primitive envelope."""
        # 1. Parse + validate against registry (raises typed errors on malformed/unknown input).
        envelope, spec = parse_and_validate_envelope(raw, self._registry)

        # 2. Idempotent replay check (command_id or run-scoped idempotency_key).
        prior = self._outcomes_by_command_id.get(envelope.command_id)
        if prior is None and envelope.idempotency_key is not None:
            prior = self._outcomes_by_idem_key.get((envelope.run_id, envelope.idempotency_key))
        if prior is not None:
            return prior.as_replayed()

        current_phase_id = self._state.current_phase_id(envelope.run_id)

        # 3. Conditional apply (expected_revision check).
        try:
            validate_expected_revision(envelope, self._state.revisions(envelope.run_id))
        except StaleRevisionError as exc:
            events = self._commit_events(
                envelope,
                (
                    EmittedEvent(
                        event_type="primitive.rejected",
                        payload={
                            "command_id": str(envelope.command_id),
                            "envelope_id": str(envelope.envelope_id),
                            "primitive": envelope.primitive,
                            "reason": str(exc),
                            "error_code": "stale_revision",
                        },
                    ),
                ),
                default_phase_id=current_phase_id,
            )
            reply = CommandReply(
                command_id=envelope.command_id,
                envelope_id=envelope.envelope_id,
                run_id=envelope.run_id,
                status=CommandStatus.REJECTED,
                event_ids=tuple(e.event_id for e in events),
                events=events,
                reason=str(exc),
                error_code="stale_revision",
            )
            return self._record_outcome(envelope, reply)

        # 4. Authority guard (actor rights, approval mode, locks, budget, internal principals).
        state_view = self._state.authority_view(envelope.run_id)
        decision = self._guard.authorize(envelope, spec, state_view, budget_hook=self._budget_hook)

        if decision.is_denied:
            events = self._commit_events(
                envelope,
                (
                    EmittedEvent(
                        event_type="primitive.rejected",
                        payload={
                            "command_id": str(envelope.command_id),
                            "envelope_id": str(envelope.envelope_id),
                            "primitive": envelope.primitive,
                            "reason": decision.reason,
                            "error_code": decision.code,
                        },
                    ),
                ),
                default_phase_id=current_phase_id,
            )
            reply = CommandReply(
                command_id=envelope.command_id,
                envelope_id=envelope.envelope_id,
                run_id=envelope.run_id,
                status=CommandStatus.REJECTED,
                event_ids=tuple(e.event_id for e in events),
                events=events,
                reason=decision.reason,
                error_code=decision.code,
            )
            return self._record_outcome(envelope, reply)

        if decision.is_pending:
            events = self._commit_events(
                envelope,
                (
                    EmittedEvent(
                        event_type="primitive.pending_approval",
                        payload={
                            "command_id": str(envelope.command_id),
                            "envelope_id": str(envelope.envelope_id),
                            "primitive": envelope.primitive,
                            "params": dict(envelope.params),
                            "reason": decision.reason,
                            "code": decision.code,
                        },
                    ),
                ),
                default_phase_id=current_phase_id,
            )
            reply = CommandReply(
                command_id=envelope.command_id,
                envelope_id=envelope.envelope_id,
                run_id=envelope.run_id,
                status=CommandStatus.PENDING_APPROVAL,
                event_ids=tuple(e.event_id for e in events),
                events=events,
                reason=decision.reason,
                error_code=decision.code,
            )
            return self._record_outcome(envelope, reply)

        # 5. Resolve typed handler; never silently accept unimplemented state-changing primitives.
        handler = self._handlers.get(envelope.primitive)
        if handler is None:
            if spec.read_only:
                handler = _default_read_only_query_handler
            else:
                reason = (
                    f"No typed handler registered for state-changing primitive "
                    f"'{envelope.primitive}'"
                )
                events = self._commit_events(
                    envelope,
                    (
                        EmittedEvent(
                            event_type="primitive.rejected",
                            payload={
                                "command_id": str(envelope.command_id),
                                "envelope_id": str(envelope.envelope_id),
                                "primitive": envelope.primitive,
                                "reason": reason,
                                "error_code": "handler_not_implemented",
                            },
                        ),
                    ),
                    default_phase_id=current_phase_id,
                )
                reply = CommandReply(
                    command_id=envelope.command_id,
                    envelope_id=envelope.envelope_id,
                    run_id=envelope.run_id,
                    status=CommandStatus.REJECTED,
                    event_ids=tuple(e.event_id for e in events),
                    events=events,
                    reason=reason,
                    error_code="handler_not_implemented",
                )
                return self._record_outcome(envelope, reply)

        ctx = CommandContext(
            envelope=envelope,
            spec=spec,
            state_snapshot=self._state.snapshot(envelope.run_id),
            revisions=self._state.revisions(envelope.run_id),
            current_phase_id=current_phase_id,
        )
        output = handler(ctx)
        events = self._commit_events(
            envelope,
            output.events,
            default_phase_id=current_phase_id,
        )
        reply = CommandReply(
            command_id=envelope.command_id,
            envelope_id=envelope.envelope_id,
            run_id=envelope.run_id,
            status=CommandStatus.ACCEPTED,
            event_ids=tuple(e.event_id for e in events),
            events=events,
            result=output.result,
        )
        return self._record_outcome(envelope, reply)


__all__ = [
    "CommandBus",
    "CommandContext",
    "CommandHandler",
    "EmittedEvent",
    "HandlerOutput",
    "SystemClock",
]
