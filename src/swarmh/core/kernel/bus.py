"""Command bus: the single validated, authorized, audited write path (M1-T4, M1-T6, M1-T7, M2)."""

from __future__ import annotations

import copy
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.actor import Actor, ActorKind
from swarmh.core.domain.authority import (
    ApprovalMode,
    AuthDecision,
    AuthorityStateView,
    BudgetHook,
)
from swarmh.core.domain.bus import CommandReply, CommandStatus
from swarmh.core.domain.errors import AuthorizationError, StaleRevisionError
from swarmh.core.domain.event_schemas import EVENT_SCHEMA_VERSION
from swarmh.core.domain.events import Event
from swarmh.core.domain.ids import CommandId, EnvelopeId, EventId, PhaseId, RunId
from swarmh.core.domain.persistence import (
    CommandOutcomeRecord,
    CommitBatch,
    EffectDispatcher,
    PendingEffect,
    PendingEffectStatus,
)
from swarmh.core.domain.ports import Clock, StoragePort
from swarmh.core.domain.primitives import Envelope, PrimitiveMode
from swarmh.core.domain.projections import RunProjectionSet
from swarmh.core.domain.registry import PermissionRule, PrimitiveSpec
from swarmh.core.kernel.authority import AuthorityGuard, InMemoryAuthorityStateView
from swarmh.core.kernel.eventlog import InMemoryEventLog, _BusWriteToken
from swarmh.core.kernel.ids import approved_command_ids
from swarmh.core.kernel.projections import (
    apply_event_to_projections,
    fold_events,
    load_projection_set,
)
from swarmh.core.kernel.registry import PrimitiveRegistry, load_primitive_registry
from swarmh.core.kernel.state import KernelStateStore
from swarmh.core.kernel.validation import (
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
    projections: RunProjectionSet | None = None


@dataclass(frozen=True, slots=True)
class EmittedEvent:
    """Event payload produced by a command handler for atomic bus commit."""

    event_type: str
    payload: Mapping[str, Any]
    schema_version: int = EVENT_SCHEMA_VERSION
    phase_id: PhaseId | None = None


@dataclass(frozen=True, slots=True)
class PendingEffectSpec:
    """Pending external side effect declared by a handler for atomic commit & post-commit run."""

    kind: str
    target_id: str
    payload: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    supports_dedup: bool = False
    effect_id: str | None = None
    revision: int = 0


@dataclass(frozen=True, slots=True)
class HandlerOutput:
    """Typed return value of a command handler (events, pending effects, optional reply payload)."""

    events: tuple[EmittedEvent, ...]
    result: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    pending_effects: tuple[PendingEffectSpec, ...] = ()
    status: CommandStatus = CommandStatus.ACCEPTED
    reason: str | None = None
    error_code: str | None = None


CommandHandler = Callable[[CommandContext], HandlerOutput]
EventSubscriber = Callable[[Event], None]

ALLOWED_PLUGIN_EMIT_EVENTS: frozenset[str] = frozenset(
    {
        "phase.exit_condition_met",
        "phase.started",
        "phase.ended",
        "diagnostic.raised",
        "agent.health.changed",
        "agent.stalled",
        "run.intake.started",
        "rsi.advice.recorded",
    }
)


def _default_handler_for_run_create(ctx: CommandContext) -> HandlerOutput:
    approval_mode = str(ctx.envelope.params.get("approval_mode", ApprovalMode.SUPERVISED.value))
    payload: dict[str, Any] = {
        "aim": ctx.envelope.params["aim"],
        "approval_mode": approval_mode,
    }
    if "budget" in ctx.envelope.params:
        payload["budget"] = ctx.envelope.params["budget"]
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


def _reject(ctx: CommandContext, reason: str, code: str) -> HandlerOutput:
    """Handler-level rejection that is still logged as `primitive.rejected` (arch §8.2)."""
    return HandlerOutput(
        events=(
            EmittedEvent(
                event_type="primitive.rejected",
                payload={
                    "command_id": str(ctx.envelope.command_id),
                    "envelope_id": str(ctx.envelope.envelope_id),
                    "primitive": ctx.envelope.primitive,
                    "reason": reason,
                    "error_code": code,
                },
            ),
        ),
        status=CommandStatus.REJECTED,
        reason=reason,
        error_code=code,
    )


def _pending_record(ctx: CommandContext, command_id: str) -> Mapping[str, Any] | None:
    if ctx.projections is None:
        return None
    return ctx.projections.run_state.pending_approvals.get(command_id)


def _default_handler_for_approval_grant(ctx: CommandContext) -> HandlerOutput:
    command_id = str(ctx.envelope.params["command_id"])
    record = _pending_record(ctx, command_id)
    if record is None:
        return _reject(
            ctx, f"No pending approval for command '{command_id}'", "approval_not_pending"
        )
    payload: dict[str, Any] = {"command_id": command_id, "primitive": record.get("primitive")}
    if "note" in ctx.envelope.params:
        payload["note"] = ctx.envelope.params["note"]
    return HandlerOutput(
        events=(EmittedEvent(event_type="approval.granted", payload=payload),),
        result={"command_id": command_id, "granted": True},
    )


def _default_handler_for_approval_deny(ctx: CommandContext) -> HandlerOutput:
    command_id = str(ctx.envelope.params["command_id"])
    record = _pending_record(ctx, command_id)
    if record is None:
        return _reject(
            ctx, f"No pending approval for command '{command_id}'", "approval_not_pending"
        )
    payload: dict[str, Any] = {
        "command_id": command_id,
        "primitive": record.get("primitive"),
        "reason": ctx.envelope.params["reason"],
    }
    return HandlerOutput(
        events=(EmittedEvent(event_type="approval.denied", payload=payload),),
        result={"command_id": command_id, "granted": False},
    )


def _default_handler_for_approval_expire(ctx: CommandContext) -> HandlerOutput:
    """Supervised auto-approve after a timeout (arch §8.4, ADR 0016)."""
    command_id = str(ctx.envelope.params["command_id"])
    record = _pending_record(ctx, command_id)
    if record is None or ctx.projections is None:
        return _reject(
            ctx, f"No pending approval for command '{command_id}'", "approval_not_pending"
        )
    rs = ctx.projections.run_state
    if rs.approval_mode is not ApprovalMode.SUPERVISED or rs.auto_approve_after_seconds is None:
        return _reject(
            ctx,
            "Auto-approve applies only to supervised runs with a configured timeout",
            "auto_approve_disabled",
        )
    payload: dict[str, Any] = {
        "command_id": command_id,
        "primitive": record.get("primitive"),
        "auto": True,
        "after_seconds": rs.auto_approve_after_seconds,
    }
    return HandlerOutput(
        events=(EmittedEvent(event_type="approval.granted", payload=payload),),
        result={"command_id": command_id, "granted": True, "auto": True},
    )


_OVERRIDABLE_ACTOR_KINDS = frozenset({ActorKind.OPERATOR, ActorKind.SWARM_AGENT, ActorKind.POLICY})


def _make_approval_configure_handler(registry: PrimitiveRegistry) -> CommandHandler:
    def _handler(ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        payload: dict[str, Any] = {}
        if params.get("approval_mode") is not None:
            payload["approval_mode"] = str(params["approval_mode"])
        if "auto_approve_after_seconds" in params:
            raw_after = params["auto_approve_after_seconds"]
            if raw_after is not None and float(raw_after) < 0:
                return _reject(ctx, "auto_approve_after_seconds must be >= 0", "invalid_params")
            payload["auto_approve_after_seconds"] = (
                float(raw_after) if raw_after is not None else None
            )
        if params.get("permission_overrides") is not None:
            overrides: dict[str, str] = {}
            for item in params["permission_overrides"]:
                try:
                    kind = ActorKind(str(item["actor_kind"]))
                    rule = PermissionRule(str(item["rule"]))
                    primitive = str(item["primitive"])
                except (KeyError, ValueError) as exc:
                    return _reject(ctx, f"Malformed permission override: {exc}", "invalid_params")
                if kind not in _OVERRIDABLE_ACTOR_KINDS:
                    return _reject(
                        ctx,
                        f"Rights of actor class '{kind.value}' cannot be overridden per run",
                        "invalid_params",
                    )
                spec = registry.get(primitive)
                if spec is None or spec.internal_only:
                    return _reject(
                        ctx,
                        f"'{primitive}' is not an overridable registry primitive",
                        "invalid_params",
                    )
                overrides[f"{kind.value}:{primitive}"] = rule.value
            payload["permission_overrides"] = dict(sorted(overrides.items()))
        if params.get("operator_denied_primitives") is not None:
            denied = sorted({str(x) for x in params["operator_denied_primitives"]})
            unknown = [name for name in denied if name not in registry]
            if unknown:
                return _reject(ctx, f"Unknown primitives: {unknown}", "invalid_params")
            payload["operator_denied_primitives"] = denied
        if not payload:
            return _reject(ctx, "approval.configure needs at least one setting", "invalid_params")
        return HandlerOutput(
            events=(EmittedEvent(event_type="approval.configured", payload=payload),),
            result=dict(payload),
        )

    return _handler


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
        "approval.expire": _default_handler_for_approval_expire,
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
    """Single choke point: parse -> validate -> idempotency -> revision -> authorize -> apply.

    When wired with a `StoragePort`:
    - Every change, its events, updated projections, pending effects, and command outcome commit
      atomically in a single `StoragePort.commit(CommitBatch)` transaction.
    - External effects (`EffectDispatcher`) run strictly AFTER commit succeeds, outside the commit
      lock, and strictly in per-run commit sequence order.
    """

    def __init__(
        self,
        *,
        registry: PrimitiveRegistry | None = None,
        authority_guard: AuthorityGuard | None = None,
        clock: Clock | None = None,
        budget_hook: BudgetHook | None = None,
        storage: StoragePort | None = None,
        effect_dispatcher: EffectDispatcher | None = None,
    ) -> None:
        self._write_token = _BusWriteToken()
        self._registry = registry if registry is not None else load_primitive_registry()
        self._guard = authority_guard if authority_guard is not None else AuthorityGuard()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._budget_hook = budget_hook
        self._storage = storage
        self._effect_dispatcher = effect_dispatcher
        self._event_log = InMemoryEventLog(owner_token=self._write_token)
        self._state = KernelStateStore(owner_token=self._write_token)
        self._handlers: dict[str, CommandHandler] = dict(_BUILTIN_HANDLERS)
        self._handlers["approval.configure"] = _make_approval_configure_handler(self._registry)
        self._outcomes_by_command_id: dict[tuple[RunId, CommandId], CommandReply] = {}
        self._outcomes_by_idem_key: dict[tuple[RunId, str], CommandReply] = {}

        # Per-run synchronization primitives guaranteeing atomic commit + ordered post-commit work.
        self._locks_guard = threading.Lock()
        self._commit_locks: dict[RunId, threading.Lock] = {}
        self._dispatch_locks: dict[RunId, threading.Lock] = {}
        self._dispatch_queues: dict[RunId, deque[PendingEffect]] = {}
        self._hydrated_runs: set[RunId] = set()
        self._subscribers: list[EventSubscriber] = []

        if self._storage is not None:
            for run_id in self._storage.list_runs():
                self._hydrate_run_locked(run_id)

    @property
    def registry(self) -> PrimitiveRegistry:
        return self._registry

    @property
    def event_log(self) -> InMemoryEventLog:
        return self._event_log

    @property
    def state_store(self) -> KernelStateStore:
        return self._state

    @property
    def storage(self) -> StoragePort | None:
        return self._storage

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def effect_dispatcher(self) -> EffectDispatcher | None:
        return self._effect_dispatcher

    def set_effect_dispatcher(self, dispatcher: EffectDispatcher | None) -> None:
        """Attach or replace the post-commit EffectDispatcher (composition root / plane wiring)."""
        self._effect_dispatcher = dispatcher

    def subscribe(self, listener: EventSubscriber) -> Callable[[], None]:
        """Register a post-commit event listener and return an unsubscribe callback."""
        with self._locks_guard:
            self._subscribers.append(listener)

        def _unsubscribe() -> None:
            with self._locks_guard:
                if listener in self._subscribers:
                    self._subscribers.remove(listener)

        return _unsubscribe

    def _notify_subscribers(self, events: tuple[Event, ...]) -> None:
        if not events:
            return
        with self._locks_guard:
            listeners = tuple(self._subscribers)
        for ev in events:
            for listener in listeners:
                listener(ev)

    def record_plugin_event(
        self,
        run_id: RunId,
        *,
        event_type: str,
        payload: Mapping[str, Any],
        actor: Actor,
        cause: EventId | None = None,
        phase_id: PhaseId | None = None,
        schema_version: int = EVENT_SCHEMA_VERSION,
    ) -> Event:
        """Atomically record a plugin-emitted internal domain event (arch §9 Emit effect)."""
        if actor.kind not in {ActorKind.POLICY, ActorKind.SERVICE}:
            msg = (
                f"Plugin event '{event_type}' may only be recorded by policy/service actors, "
                f"got '{actor.kind.value}'"
            )
            raise AuthorizationError(msg, code="plugin_principal_required")
        if event_type not in ALLOWED_PLUGIN_EMIT_EVENTS:
            msg = f"Event type '{event_type}' is not an allowed plugin-emitted event"
            raise AuthorizationError(msg, code="disallowed_plugin_event")

        commit_lock = self._get_commit_lock(run_id)
        with commit_lock:
            self._hydrate_run_locked(run_id)
            timestamp = self._now_iso()
            base_seq = self._event_log.last_seq(run_id)
            next_seq = base_seq + 1
            resolved_phase_id = (
                phase_id if phase_id is not None else self._state.current_phase_id(run_id)
            )
            ev = Event(
                event_id=EventId(f"ev_{run_id}_{next_seq:06d}"),
                run_id=run_id,
                seq=next_seq,
                type=event_type,
                schema_version=schema_version,
                timestamp=timestamp,
                actor=actor,
                payload=copy.deepcopy(dict(payload)),
                phase_id=resolved_phase_id,
                cause=cause,
            )
            candidate_projections = apply_event_to_projections(self._state.projections(run_id), ev)
            if self._storage is not None:
                batch = CommitBatch(
                    run_id=run_id,
                    expected_last_seq=base_seq,
                    events=(ev,),
                    projections=candidate_projections.as_projection_map(),
                )
                self._storage.commit(batch)
            self._event_log._hydrate_events_with_token(self._write_token, run_id, (ev,))
            self._state._set_projections_with_token(self._write_token, candidate_projections)

        self._notify_subscribers((ev,))
        return ev

    def seed_forked_run(
        self,
        child_run_id: RunId,
        *,
        parent_run_id: RunId,
        at_seq: int,
        seeded_payload: Mapping[str, Any],
        actor: Actor,
    ) -> tuple[Event, ...]:
        """Atomically seed a counterfactual fork from the parent's log prefix (M9-T5, ADR 0018).

        The child's log becomes the parent's events `1..at_seq` (same type, payload, actor,
        timestamp and phase; ids and causes re-keyed to the child) followed by one
        `run.fork.seeded` event. Folding the copied prefix reproduces the parent's projections
        as of `at_seq` exactly; everything after `run.fork.seeded` is the child's own history.

        Idempotent: if the child already has events, nothing is written and its existing
        prefix is returned. Only service principals may seed (the fork service).
        """
        if actor.kind is not ActorKind.SERVICE:
            msg = f"Fork seeding requires a service principal, got '{actor.kind.value}'"
            raise AuthorizationError(msg, code="service_principal_required")
        if child_run_id == parent_run_id:
            msg = "A fork must have its own run id"
            raise ValueError(msg)
        self.ensure_hydrated(parent_run_id)
        parent_events = tuple(e for e in self._event_log.events(parent_run_id) if e.seq <= at_seq)
        if at_seq < 1 or len(parent_events) != at_seq:
            msg = (
                f"Cannot fork run '{parent_run_id}' at seq {at_seq}: "
                f"log has {self._event_log.last_seq(parent_run_id)} events"
            )
            raise ValueError(msg)

        parent_prefix = f"ev_{parent_run_id}_"
        child_prefix = f"ev_{child_run_id}_"

        def _rekey(event_id: EventId | None) -> EventId | None:
            if event_id is None:
                return None
            raw = str(event_id)
            return (
                EventId(child_prefix + raw[len(parent_prefix) :])
                if raw.startswith(parent_prefix)
                else event_id
            )

        commit_lock = self._get_commit_lock(child_run_id)
        with commit_lock:
            self._hydrate_run_locked(child_run_id)
            if self._event_log.last_seq(child_run_id) > 0:
                return tuple(self._event_log.events(child_run_id))
            copied = [
                Event(
                    event_id=EventId(f"{child_prefix}{ev.seq:06d}"),
                    run_id=child_run_id,
                    seq=ev.seq,
                    type=ev.type,
                    schema_version=ev.schema_version,
                    timestamp=ev.timestamp,
                    actor=ev.actor,
                    payload=copy.deepcopy(dict(ev.payload)),
                    phase_id=ev.phase_id,
                    cause=_rekey(ev.cause),
                )
                for ev in parent_events
            ]
            seed = Event(
                event_id=EventId(f"{child_prefix}{at_seq + 1:06d}"),
                run_id=child_run_id,
                seq=at_seq + 1,
                type="run.fork.seeded",
                timestamp=self._now_iso(),
                actor=actor,
                payload={
                    **copy.deepcopy(dict(seeded_payload)),
                    "parent_run_id": str(parent_run_id),
                    "at_seq": at_seq,
                },
                phase_id=parent_events[-1].phase_id,
                cause=_rekey(parent_events[-1].event_id),
            )
            events = (*copied, seed)
            projections = self._state.projections(child_run_id)
            for ev in events:
                projections = apply_event_to_projections(projections, ev)
            if self._storage is not None:
                self._storage.commit(
                    CommitBatch(
                        run_id=child_run_id,
                        expected_last_seq=0,
                        events=events,
                        projections=projections.as_projection_map(),
                    )
                )
            self._event_log._hydrate_events_with_token(self._write_token, child_run_id, events)
            self._state._set_projections_with_token(self._write_token, projections)

        self._notify_subscribers((seed,))
        return events

    def register_handler(self, primitive_name: str, handler: CommandHandler) -> None:
        """Register or replace a typed command handler for a registered primitive."""
        self._registry.require(primitive_name)
        self._handlers[primitive_name] = handler

    def has_handler(self, primitive_name: str) -> bool:
        """Whether a typed handler is registered for `primitive_name` (architecture guards)."""
        return primitive_name in self._handlers

    def authorize_spec(
        self,
        run_id: RunId | None,
        actor: Actor,
        spec: PrimitiveSpec,
        *,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> AuthDecision:
        """Pure read-only authority check for a primitive spec via the bus's AuthorityGuard."""
        target_run = run_id if run_id is not None else RunId("__auth_probe__")
        if run_id is not None:
            self.ensure_hydrated(run_id)
            state_view: AuthorityStateView = self._state.authority_view(run_id)
        else:
            state_view = InMemoryAuthorityStateView()
        probe = Envelope(
            envelope_id=EnvelopeId("auth_probe"),
            command_id=CommandId("auth_probe"),
            run_id=target_run,
            actor=actor,
            mode=mode,
            primitive=spec.name,
            params={},
        )
        return self._guard.authorize(probe, spec, state_view)

    def _get_commit_lock(self, run_id: RunId) -> threading.Lock:
        with self._locks_guard:
            lock = self._commit_locks.get(run_id)
            if lock is None:
                lock = threading.Lock()
                self._commit_locks[run_id] = lock
            return lock

    def _get_dispatch_lock(self, run_id: RunId) -> threading.Lock:
        with self._locks_guard:
            lock = self._dispatch_locks.get(run_id)
            if lock is None:
                lock = threading.Lock()
                self._dispatch_locks[run_id] = lock
            return lock

    def _get_dispatch_queue(self, run_id: RunId) -> deque[PendingEffect]:
        with self._locks_guard:
            queue = self._dispatch_queues.get(run_id)
            if queue is None:
                queue = deque()
                self._dispatch_queues[run_id] = queue
            return queue

    def ensure_hydrated(self, run_id: RunId) -> None:
        """Load `run_id`'s durable events/projections into memory now (crash recovery, M6-T5)."""
        with self._get_commit_lock(run_id):
            self._hydrate_run_locked(run_id)

    def _hydrate_run_locked(self, run_id: RunId) -> None:
        """Hydrate in-memory event log and projection cache for `run_id` from durable storage."""
        if self._storage is None or run_id in self._hydrated_runs:
            return
        events = tuple(self._storage.load_events(run_id))
        if events:
            self._event_log._hydrate_events_with_token(self._write_token, run_id, events)
            stored_proj = load_projection_set(self._storage, run_id)
            if stored_proj is not None and stored_proj.at_seq == events[-1].seq:
                projections = stored_proj
            else:
                projections = fold_events(run_id, events)
            self._state._set_projections_with_token(self._write_token, projections)
        self._hydrated_runs.add(run_id)

    def _lookup_prior_outcome(self, envelope: Envelope) -> CommandReply | None:
        prior = self._outcomes_by_command_id.get((envelope.run_id, envelope.command_id))
        if prior is None and envelope.idempotency_key is not None:
            prior = self._outcomes_by_idem_key.get((envelope.run_id, envelope.idempotency_key))
        if prior is not None:
            return prior
        if self._storage is None:
            return None
        record = self._storage.load_command_outcome(
            envelope.run_id,
            command_id=envelope.command_id,
            idempotency_key=envelope.idempotency_key,
        )
        if record is None:
            return None
        matched_events: tuple[Event, ...] = ()
        if record.event_ids:
            id_set = set(record.event_ids)
            all_events = self._event_log.events(envelope.run_id)
            matched_events = tuple(ev for ev in all_events if ev.event_id in id_set)
        reply = record.to_reply(events=matched_events, replayed=False)
        self._cache_outcome(envelope, reply)
        return reply

    def _now_iso(self) -> str:
        ts = self._clock.now().astimezone(UTC).replace(microsecond=0).isoformat()
        return ts.replace("+00:00", "Z")

    def _cache_outcome(self, envelope: Envelope, reply: CommandReply) -> None:
        self._outcomes_by_command_id[(envelope.run_id, envelope.command_id)] = reply
        if envelope.idempotency_key is not None:
            self._outcomes_by_idem_key[(envelope.run_id, envelope.idempotency_key)] = reply

    def _commit_unit(
        self,
        envelope: Envelope,
        *,
        emitted: tuple[EmittedEvent, ...],
        status: CommandStatus,
        default_phase_id: PhaseId | None,
        pending_effect_specs: tuple[PendingEffectSpec, ...] = (),
        reason: str | None = None,
        error_code: str | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> tuple[CommandReply, tuple[PendingEffect, ...]]:
        """Atomically stage, persist, and publish one command's events, projections, and effects."""
        timestamp = self._now_iso()
        base_seq = self._event_log.last_seq(envelope.run_id)
        candidate_events: list[Event] = []
        candidate_projections = self._state.projections(envelope.run_id)

        next_seq = base_seq
        for item in emitted:
            next_seq += 1
            ev = Event(
                event_id=EventId(f"ev_{envelope.run_id}_{next_seq:06d}"),
                run_id=envelope.run_id,
                seq=next_seq,
                type=item.event_type,
                schema_version=item.schema_version,
                timestamp=timestamp,
                actor=envelope.actor,
                payload=copy.deepcopy(dict(item.payload)),
                phase_id=item.phase_id if item.phase_id is not None else default_phase_id,
                cause=envelope.cause,
            )
            candidate_events.append(ev)
            candidate_projections = apply_event_to_projections(candidate_projections, ev)

        committed_events = tuple(candidate_events)
        commit_seq = committed_events[-1].seq if committed_events else base_seq

        pending_effects = tuple(
            PendingEffect(
                effect_id=(
                    spec.effect_id
                    if spec.effect_id is not None
                    else f"eff_{envelope.run_id}_{envelope.command_id}_{idx}"
                ),
                run_id=envelope.run_id,
                at_seq=commit_seq,
                kind=spec.kind,
                target_id=spec.target_id,
                payload=dict(spec.payload),
                supports_dedup=spec.supports_dedup,
                status=PendingEffectStatus.PENDING,
                attempts=0,
                revision=spec.revision,
            )
            for idx, spec in enumerate(pending_effect_specs)
        )

        reply = CommandReply(
            command_id=envelope.command_id,
            envelope_id=envelope.envelope_id,
            run_id=envelope.run_id,
            status=status,
            event_ids=tuple(ev.event_id for ev in committed_events),
            events=committed_events,
            reason=reason,
            error_code=error_code,
            result=dict(result) if result is not None else {},
        )

        # 1. Durable atomic commit FIRST (skip for pure read-only queries with zero writes).
        if self._storage is not None and (committed_events or pending_effects):
            outcome_record = CommandOutcomeRecord.from_reply(
                reply,
                idempotency_key=envelope.idempotency_key,
            )
            batch = CommitBatch(
                run_id=envelope.run_id,
                expected_last_seq=base_seq,
                events=committed_events,
                projections=(candidate_projections.as_projection_map() if committed_events else {}),
                pending_effects=pending_effects,
                command_outcome=outcome_record,
            )
            self._storage.commit(batch)

        # 2. Publish into bus-owned in-memory log & projections ONLY after durable commit succeeds.
        if committed_events:
            self._event_log._hydrate_events_with_token(
                self._write_token,
                envelope.run_id,
                committed_events,
            )
            self._state._set_projections_with_token(self._write_token, candidate_projections)

        self._cache_outcome(envelope, reply)

        # 3. Enqueue effects while holding commit_lock so queue order matches commit seq order.
        if pending_effects:
            queue = self._get_dispatch_queue(envelope.run_id)
            with self._locks_guard:
                queue.extend(pending_effects)

        return reply, pending_effects

    def _drain_pending_effects(self, run_id: RunId) -> None:
        """Execute queued post-commit effects outside commit_lock in strict commit-seq order."""
        if self._effect_dispatcher is None:
            return
        dispatch_lock = self._get_dispatch_lock(run_id)
        queue = self._get_dispatch_queue(run_id)
        with dispatch_lock:
            while True:
                with self._locks_guard:
                    if not queue:
                        return
                    effect = queue.popleft()

                dispatched_effect = effect
                if self._storage is not None:
                    dispatched_effect = self._storage.update_pending_effect(
                        effect.run_id,
                        effect.effect_id,
                        status=PendingEffectStatus.DISPATCHING,
                        attempts=effect.attempts + 1,
                    )

                self._effect_dispatcher.dispatch(dispatched_effect)

                if self._storage is not None:
                    self._storage.update_pending_effect(
                        effect.run_id,
                        effect.effect_id,
                        status=PendingEffectStatus.COMPLETED,
                        attempts=dispatched_effect.attempts,
                    )

    def dispatch(self, raw: Envelope | Mapping[str, Any]) -> CommandReply:
        """Execute the full command-bus pipeline for one primitive envelope."""
        # 1. Parse + validate against registry (raises typed errors on malformed/unknown input).
        envelope, spec = parse_and_validate_envelope(raw, self._registry)

        with self._get_commit_lock(envelope.run_id):
            reply, needs_post_commit_drain = self._dispatch_locked(envelope, spec)
        if reply.replayed:
            return reply

        # 6. Dispatch external effects strictly AFTER commit succeeds and commit_lock is released.
        if needs_post_commit_drain:
            self._drain_pending_effects(envelope.run_id)

        # 7. Notify post-commit event subscribers strictly AFTER commit & effect dispatch.
        self._notify_subscribers(reply.events)

        # 8. A granted approval runs the approved command now (M8-T5, ADR 0016). A crash between
        #    the grant and this step leaves it in `approved_approvals`; recovery re-runs it.
        if (
            envelope.primitive in _APPROVAL_GRANTING_PRIMITIVES
            and reply.status is CommandStatus.ACCEPTED
        ):
            self.execute_approved(
                envelope.run_id,
                str(envelope.params["command_id"]),
                cause=reply.event_ids[0] if reply.event_ids else None,
            )

        return reply

    def _dispatch_locked(
        self, envelope: Envelope, spec: PrimitiveSpec
    ) -> tuple[CommandReply, bool]:
        """Steps 2-5 under the run's commit lock; returns (reply, needs_post_commit_drain)."""
        self._hydrate_run_locked(envelope.run_id)

        # 2. Idempotent replay check (command_id or run-scoped idempotency_key).
        prior = self._lookup_prior_outcome(envelope)
        if prior is not None:
            return prior.as_replayed(), False

        current_phase_id = self._state.current_phase_id(envelope.run_id)

        # 3. Conditional apply (expected_revision check).
        try:
            validate_expected_revision(envelope, self._state.revisions(envelope.run_id))
        except StaleRevisionError as exc:
            reply, _ = self._commit_unit(
                envelope,
                emitted=(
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
                status=CommandStatus.REJECTED,
                default_phase_id=current_phase_id,
                reason=str(exc),
                error_code="stale_revision",
            )
            return reply, False

        # 4. Authority guard (actor rights, approval mode, locks, budget, internal principals).
        state_view = self._state.authority_view(envelope.run_id)
        decision = self._guard.authorize(envelope, spec, state_view, budget_hook=self._budget_hook)

        if decision.is_denied:
            reply, _ = self._commit_unit(
                envelope,
                emitted=(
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
                status=CommandStatus.REJECTED,
                default_phase_id=current_phase_id,
                reason=decision.reason,
                error_code=decision.code,
            )
            return reply, False

        if decision.is_pending:
            reply, _ = self._commit_unit(
                envelope,
                emitted=(
                    EmittedEvent(
                        event_type="primitive.pending_approval",
                        payload={
                            "command_id": str(envelope.command_id),
                            "envelope_id": str(envelope.envelope_id),
                            "primitive": envelope.primitive,
                            "params": dict(envelope.params),
                            "mode": envelope.mode.value,
                            "reason": decision.reason,
                            "code": decision.code,
                        },
                    ),
                ),
                status=CommandStatus.PENDING_APPROVAL,
                default_phase_id=current_phase_id,
                reason=decision.reason,
                error_code=decision.code,
            )
            return reply, False

        # 4b. Hard pause gate: while a run is paused, swarm agents cannot mutate state or act.
        if (
            envelope.actor.kind is ActorKind.SWARM_AGENT
            and not spec.read_only
            and self._state.projections(envelope.run_id).run_state.status == "paused"
        ):
            reason = (
                f"Run '{envelope.run_id}' is paused; swarm agent actions ('{envelope.primitive}') "
                "are suspended until the run is resumed"
            )
            reply, _ = self._commit_unit(
                envelope,
                emitted=(
                    EmittedEvent(
                        event_type="primitive.rejected",
                        payload={
                            "command_id": str(envelope.command_id),
                            "envelope_id": str(envelope.envelope_id),
                            "primitive": envelope.primitive,
                            "reason": reason,
                            "error_code": "run_paused",
                        },
                    ),
                ),
                status=CommandStatus.REJECTED,
                default_phase_id=current_phase_id,
                reason=reason,
                error_code="run_paused",
            )
            return reply, False

        # 5. Resolve the typed handler and commit its events and effects.
        reply, pending_effects = self._apply_locked(envelope, spec, current_phase_id)
        return reply, bool(pending_effects)

    def _apply_locked(
        self,
        envelope: Envelope,
        spec: PrimitiveSpec,
        current_phase_id: PhaseId | None,
        *,
        trailing: Callable[[CommandStatus], tuple[EmittedEvent, ...]] | None = None,
    ) -> tuple[CommandReply, tuple[PendingEffect, ...]]:
        """Run the typed handler and commit; never silently accept unimplemented mutations."""
        handler = self._handlers.get(envelope.primitive)
        if handler is None:
            if spec.read_only:
                handler = _default_read_only_query_handler
            else:
                reason = (
                    f"No typed handler registered for state-changing primitive "
                    f"'{envelope.primitive}'"
                )
                return self._commit_unit(
                    envelope,
                    emitted=(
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
                        *(trailing(CommandStatus.REJECTED) if trailing is not None else ()),
                    ),
                    status=CommandStatus.REJECTED,
                    default_phase_id=current_phase_id,
                    reason=reason,
                    error_code="handler_not_implemented",
                )

        ctx = CommandContext(
            envelope=envelope,
            spec=spec,
            state_snapshot=self._state.snapshot(envelope.run_id),
            revisions=self._state.revisions(envelope.run_id),
            current_phase_id=current_phase_id,
            projections=self._state.projections(envelope.run_id),
        )
        output = handler(ctx)
        return self._commit_unit(
            envelope,
            emitted=(
                *output.events,
                *(trailing(output.status) if trailing is not None else ()),
            ),
            status=output.status,
            default_phase_id=current_phase_id,
            pending_effect_specs=output.pending_effects,
            reason=output.reason,
            error_code=output.error_code,
            result=output.result,
        )

    def execute_approved(
        self,
        run_id: RunId,
        command_id: str,
        *,
        cause: EventId | None = None,
    ) -> CommandReply | None:
        """Execute a granted command as its original actor (M8-T5, ADR 0016).

        The approval satisfies the approval-mode step only: rights, operator delegation, locks
        set since the proposal, and the budget are re-checked. The outcome is committed together
        with `approval.executed`, which removes the entry from `approved_approvals`, so running
        this twice (e.g. on crash recovery) executes the command at most once. Returns `None`
        when nothing is waiting for `command_id`.
        """
        commit_lock = self._get_commit_lock(run_id)
        with commit_lock:
            self._hydrate_run_locked(run_id)
            record = self._state.projections(run_id).run_state.approved_approvals.get(command_id)
            if record is None:
                return None
            actor_raw = record.get("actor") or {"kind": ActorKind.USER.value, "id": "unknown"}
            raw_mode = record.get("mode")
            exec_env_id, exec_cmd_id = approved_command_ids(str(record["envelope_id"]), command_id)
            envelope = Envelope(
                envelope_id=exec_env_id,
                command_id=exec_cmd_id,
                run_id=run_id,
                actor=Actor.from_dict(actor_raw),
                mode=PrimitiveMode(str(raw_mode)) if raw_mode else PrimitiveMode.PROPOSAL,
                primitive=str(record["primitive"]),
                params=dict(record.get("params", {})),
                cause=cause,
                justification=f"approved pending command {command_id}",
            )
            spec = self._registry.require(envelope.primitive)
            current_phase_id = self._state.current_phase_id(run_id)

            def _executed(status: CommandStatus) -> tuple[EmittedEvent, ...]:
                return (
                    EmittedEvent(
                        event_type="approval.executed",
                        payload={
                            "command_id": command_id,
                            "executed_command_id": str(envelope.command_id),
                            "primitive": envelope.primitive,
                            "status": status.value,
                            "auto": bool(record.get("auto", False)),
                        },
                    ),
                )

            decision = self._guard.authorize(
                envelope,
                spec,
                self._state.authority_view(run_id),
                budget_hook=self._budget_hook,
                approved=True,
            )
            if not decision.is_allowed:
                reply, pending_effects = self._commit_unit(
                    envelope,
                    emitted=(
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
                        *_executed(CommandStatus.REJECTED),
                    ),
                    status=CommandStatus.REJECTED,
                    default_phase_id=current_phase_id,
                    reason=decision.reason,
                    error_code=decision.code,
                )
            else:
                reply, pending_effects = self._apply_locked(
                    envelope, spec, current_phase_id, trailing=_executed
                )

        if pending_effects:
            self._drain_pending_effects(run_id)
        self._notify_subscribers(reply.events)
        return reply


_APPROVAL_GRANTING_PRIMITIVES: frozenset[str] = frozenset({"approval.grant", "approval.expire"})


__all__ = [
    "ALLOWED_PLUGIN_EMIT_EVENTS",
    "CommandBus",
    "CommandContext",
    "CommandHandler",
    "EmittedEvent",
    "EventSubscriber",
    "HandlerOutput",
    "PendingEffectSpec",
    "SystemClock",
]
