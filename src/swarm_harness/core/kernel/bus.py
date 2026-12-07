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

from swarm_harness.core.domain.actor import Actor, ActorKind
from swarm_harness.core.domain.authority import ApprovalMode, BudgetHook
from swarm_harness.core.domain.bus import CommandReply, CommandStatus
from swarm_harness.core.domain.errors import AuthorizationError, StaleRevisionError
from swarm_harness.core.domain.event_schemas import EVENT_SCHEMA_VERSION
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CommandId, EventId, PhaseId, RunId
from swarm_harness.core.domain.persistence import (
    CommandOutcomeRecord,
    CommitBatch,
    EffectDispatcher,
    PendingEffect,
    PendingEffectStatus,
)
from swarm_harness.core.domain.ports import Clock, StoragePort
from swarm_harness.core.domain.primitives import Envelope
from swarm_harness.core.domain.projections import RunProjectionSet
from swarm_harness.core.domain.registry import PrimitiveSpec
from swarm_harness.core.kernel.authority import AuthorityGuard
from swarm_harness.core.kernel.eventlog import InMemoryEventLog, _BusWriteToken
from swarm_harness.core.kernel.projections import (
    apply_event_to_projections,
    fold_events,
    load_projection_set,
)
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

    def register_handler(self, primitive_name: str, handler: CommandHandler) -> None:
        """Register or replace a typed command handler for a registered primitive."""
        self._registry.require(primitive_name)
        self._handlers[primitive_name] = handler

    def has_handler(self, primitive_name: str) -> bool:
        """Whether a typed handler is registered for `primitive_name` (architecture guards)."""
        return primitive_name in self._handlers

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

        commit_lock = self._get_commit_lock(envelope.run_id)
        needs_post_commit_drain = False

        with commit_lock:
            self._hydrate_run_locked(envelope.run_id)

            # 2. Idempotent replay check (command_id or run-scoped idempotency_key).
            prior = self._lookup_prior_outcome(envelope)
            if prior is not None:
                return prior.as_replayed()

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
                return reply

            # 4. Authority guard (actor rights, approval mode, locks, budget, internal principals).
            state_view = self._state.authority_view(envelope.run_id)
            decision = self._guard.authorize(
                envelope, spec, state_view, budget_hook=self._budget_hook
            )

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
                return reply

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
                return reply

            # 5. Resolve typed handler; never silently accept unimplemented state-changing ops.
            handler = self._handlers.get(envelope.primitive)
            if handler is None:
                if spec.read_only:
                    handler = _default_read_only_query_handler
                else:
                    reason = (
                        f"No typed handler registered for state-changing primitive "
                        f"'{envelope.primitive}'"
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
                                    "error_code": "handler_not_implemented",
                                },
                            ),
                        ),
                        status=CommandStatus.REJECTED,
                        default_phase_id=current_phase_id,
                        reason=reason,
                        error_code="handler_not_implemented",
                    )
                    return reply

            ctx = CommandContext(
                envelope=envelope,
                spec=spec,
                state_snapshot=self._state.snapshot(envelope.run_id),
                revisions=self._state.revisions(envelope.run_id),
                current_phase_id=current_phase_id,
                projections=self._state.projections(envelope.run_id),
            )
            output = handler(ctx)
            reply, pending_effects = self._commit_unit(
                envelope,
                emitted=output.events,
                status=output.status,
                default_phase_id=current_phase_id,
                pending_effect_specs=output.pending_effects,
                reason=output.reason,
                error_code=output.error_code,
                result=output.result,
            )
            needs_post_commit_drain = bool(pending_effects)

        # 6. Dispatch external effects strictly AFTER commit succeeds and commit_lock is released.
        if needs_post_commit_drain:
            self._drain_pending_effects(envelope.run_id)

        # 7. Notify post-commit event subscribers strictly AFTER commit & effect dispatch.
        self._notify_subscribers(reply.events)

        return reply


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
