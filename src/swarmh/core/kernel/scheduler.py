"""Event-driven kernel scheduler: outer loop dispatch, timers/ticks, phase transitions (M5-T2)."""

from __future__ import annotations

import heapq
import threading
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PhaseId,
    PrimitiveMode,
    RunId,
)
from swarmh.core.kernel.bus import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
)
from swarmh.core.kernel.ids import internal_command_ids

SchedulerListener = Callable[[Event], None]


class ManualClock:
    """Deterministic controllable Clock for tests and replay (zero wall-clock sleeps)."""

    def __init__(
        self,
        *,
        start_time: datetime | None = None,
        start_monotonic: float = 0.0,
    ) -> None:
        self._now = (
            start_time.astimezone(UTC)
            if start_time is not None
            else datetime(2026, 12, 7, 6, 0, 0, tzinfo=UTC)
        )
        self._monotonic = float(start_monotonic)

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> float:
        """Advance both wall time and monotonic time deterministically by `seconds`."""
        if seconds < 0:
            msg = f"Cannot advance clock backwards by {seconds} seconds"
            raise ValueError(msg)
        self._monotonic += float(seconds)
        self._now = self._now + timedelta(seconds=float(seconds))
        return self._monotonic

    def set(self, *, now: datetime, monotonic: float) -> None:
        self._now = now.astimezone(UTC)
        self._monotonic = float(monotonic)


@dataclass(frozen=True, slots=True)
class ScheduledTimer:
    """Read-only snapshot of a timer registered with KernelScheduler."""

    timer_id: str
    run_id: RunId
    kind: str
    fire_at_monotonic: float
    interval_seconds: float | None = None
    target_id: str | None = None
    active: bool = True
    fired_count: int = 0


@dataclass(slots=True)
class _TimerEntry:
    timer_id: str
    run_id: RunId
    kind: str
    fire_at_monotonic: float
    interval_seconds: float | None
    target_id: str | None
    active: bool = True
    fired_count: int = 0

    def snapshot(self) -> ScheduledTimer:
        return ScheduledTimer(
            timer_id=self.timer_id,
            run_id=self.run_id,
            kind=self.kind,
            fire_at_monotonic=self.fire_at_monotonic,
            interval_seconds=self.interval_seconds,
            target_id=self.target_id,
            active=self.active,
            fired_count=self.fired_count,
        )


@dataclass(slots=True)
class _Subscription:
    sub_id: int
    listener: SchedulerListener
    event_types: frozenset[str] | None
    run_id: RunId | None


class KernelScheduler:
    """Event-driven outer-loop dispatcher, priority-heap timer engine, and phase tracker.

    Invariants (arch_summary.md §5.1, §6, §7.2):
    - No busy-waiting: callers either wait on `wait_and_tick` (backed by a condition/event with
      exact `seconds_until_next_timer()` timeout) or drive ticks deterministically via `tick()`.
    - Non-reentrant FIFO event queue: commands dispatched by subscribers commit to `CommandBus`
      and enqueue their events for iterative breadth-first delivery in exact commit order.
    - All timer firings and phase transitions enter the log strictly through `CommandBus`
      (`deadline.reached` primitive and `phase.ended`/`phase.started` service events).
    """

    def __init__(
        self,
        bus: CommandBus,
        *,
        auto_phase_transitions: bool = True,
    ) -> None:
        self._bus = bus
        self._auto_phase_transitions = auto_phase_transitions
        self._service_actor = Actor(kind=ActorKind.SERVICE, id="scheduler")

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._sub_seq = 0
        self._subscriptions: list[_Subscription] = []

        self._event_queue: deque[Event] = deque()
        self._draining = False

        self._timer_order = 0
        self._timers: dict[tuple[RunId, str], _TimerEntry] = {}
        self._heap: list[tuple[float, int, RunId, str]] = []
        self._cmd_seq_by_run: dict[RunId, int] = {}

        self._bus.register_handler("deadline.reached", self._handle_deadline_reached)
        self._unsubscribe_bus = self._bus.subscribe(self._on_bus_event)

    def close(self) -> None:
        """Detach from CommandBus and wake any waiting thread."""
        self._unsubscribe_bus()
        self._wakeup.set()

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _handle_deadline_reached(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        payload: dict[str, Any] = {
            "timer_id": str(params["timer_id"]),
            "kind": str(params["kind"]),
        }
        if params.get("target_id") is not None:
            payload["target_id"] = str(params["target_id"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="deadline.reached", payload=payload),),
            result=dict(payload),
        )

    def subscribe(
        self,
        listener: SchedulerListener,
        *,
        event_types: Iterable[str] | None = None,
        run_id: RunId | None = None,
    ) -> Callable[[], None]:
        """Subscribe a listener to committed events with optional type and run filters."""
        types_set: frozenset[str] | None = None
        if event_types is not None:
            raw = frozenset(str(t) for t in event_types)
            types_set = None if "*" in raw else raw

        with self._lock:
            self._sub_seq += 1
            sub = _Subscription(
                sub_id=self._sub_seq,
                listener=listener,
                event_types=types_set,
                run_id=run_id,
            )
            self._subscriptions.append(sub)

        def _unsubscribe() -> None:
            with self._lock:
                self._subscriptions = [s for s in self._subscriptions if s.sub_id != sub.sub_id]

        return _unsubscribe

    def _on_bus_event(self, event: Event) -> None:
        self._event_queue.append(event)
        self._wakeup.set()
        if self._draining:
            return
        self._draining = True
        try:
            while self._event_queue:
                current = self._event_queue.popleft()
                self._handle_internal_event(current)
                self._dispatch_to_subscribers(current)
        finally:
            self._draining = False

    def _handle_internal_event(self, event: Event) -> None:
        if event.type == "run.terminated":
            self.cancel_run_timers(event.run_id)
            return

        if not self._auto_phase_transitions:
            return

        if event.type == "interaction.switched":
            self._maybe_transition_phase_on_interaction_switch(event)

    def _maybe_transition_phase_on_interaction_switch(self, event: Event) -> None:
        proj = self._bus.state_store.projections(event.run_id)
        if proj.run_state.status not in {"running", "evaluating", "deciding"}:
            return
        phases = proj.control.phases
        if not phases:
            return
        current = phases[-1]
        if current.ended_at_seq is not None:
            return

        new_protocol = str(event.payload["protocol"])
        # Do not create a spurious phase 2 during initial phase 1 bootstrap when the
        # protocol matches phase 1 and no exit condition has fired yet.
        if current.interaction == new_protocol and current.exit_reason is None:
            return

        self.transition_phase(
            event.run_id,
            trigger="interaction.switched",
            reason=current.exit_reason or f"switched_to:{new_protocol}",
            cause=event.event_id,
            interaction_override=new_protocol,
        )

    def transition_phase(
        self,
        run_id: RunId,
        *,
        trigger: str,
        reason: str | None = None,
        cause: EventId | None = None,
        interaction_override: str | None = None,
    ) -> tuple[Event | None, Event]:
        """Record an explicit event-driven phase transition (`phase.ended` + `phase.started`)."""
        proj = self._bus.state_store.projections(run_id)
        phases = proj.control.phases
        ended_event: Event | None = None

        if phases and phases[-1].ended_at_seq is None:
            prev = phases[-1]
            ended_payload: dict[str, Any] = {
                "phase_id": prev.phase_id,
                "trigger": trigger,
            }
            if reason is not None:
                ended_payload["reason"] = reason
            ended_event = self._bus.record_plugin_event(
                run_id,
                event_type="phase.ended",
                payload=ended_payload,
                actor=self._service_actor,
                cause=cause,
                phase_id=PhaseId(prev.phase_id),
            )

        next_index = len(phases) + 1
        next_phase_id = PhaseId(f"phase_{next_index}")
        proj_after = self._bus.state_store.projections(run_id)
        started_payload: dict[str, Any] = {
            "phase_id": str(next_phase_id),
            "index": next_index,
            "trigger": trigger,
        }
        if proj_after.topology.graph is not None:
            started_payload["topology"] = proj_after.topology.graph
        interaction = (
            interaction_override
            if interaction_override is not None
            else proj_after.run_state.interaction_protocol
        )
        if interaction is not None:
            started_payload["interaction"] = interaction
        if proj_after.run_state.decision_protocol is not None:
            started_payload["decision"] = proj_after.run_state.decision_protocol

        started_event = self._bus.record_plugin_event(
            run_id,
            event_type="phase.started",
            payload=started_payload,
            actor=self._service_actor,
            cause=ended_event.event_id if ended_event is not None else cause,
            phase_id=next_phase_id,
        )
        return ended_event, started_event

    def _dispatch_to_subscribers(self, event: Event) -> None:
        with self._lock:
            subs = tuple(self._subscriptions)
        for sub in subs:
            if sub.run_id is not None and sub.run_id != event.run_id:
                continue
            if sub.event_types is not None and event.type not in sub.event_types:
                continue
            sub.listener(event)

    def schedule_timer(
        self,
        run_id: RunId,
        *,
        timer_id: str,
        kind: str,
        delay_seconds: float,
        interval_seconds: float | None = None,
        target_id: str | None = None,
    ) -> ScheduledTimer:
        """Schedule a one-shot or periodic timer driven by the bus clock (no busy-wait)."""
        if delay_seconds < 0:
            msg = f"delay_seconds must be >= 0, got {delay_seconds}"
            raise ValueError(msg)
        if interval_seconds is not None and interval_seconds <= 0:
            msg = f"interval_seconds must be > 0, got {interval_seconds}"
            raise ValueError(msg)

        fire_at = self._bus.clock.monotonic() + float(delay_seconds)
        with self._lock:
            entry = _TimerEntry(
                timer_id=timer_id,
                run_id=run_id,
                kind=kind,
                fire_at_monotonic=fire_at,
                interval_seconds=float(interval_seconds) if interval_seconds is not None else None,
                target_id=target_id,
            )
            self._timers[(run_id, timer_id)] = entry
            self._timer_order += 1
            heapq.heappush(self._heap, (fire_at, self._timer_order, run_id, timer_id))
            snap = entry.snapshot()
        self._wakeup.set()
        return snap

    def cancel_timer(self, timer_id: str, *, run_id: RunId | None = None) -> bool:
        """Cancel a scheduled timer by id (optionally scoped to `run_id`)."""
        with self._lock:
            if run_id is not None:
                entry = self._timers.get((run_id, timer_id))
                if entry is None or not entry.active:
                    return False
                entry.active = False
                return True
            cancelled = False
            for (entry_run_id, entry_tid), entry in self._timers.items():
                if entry_tid == timer_id and entry.active:
                    self._timers[(entry_run_id, entry_tid)].active = False
                    cancelled = True
            return cancelled

    def cancel_run_timers(self, run_id: RunId) -> int:
        """Cancel all active timers associated with `run_id`."""
        cancelled = 0
        with self._lock:
            for entry in self._timers.values():
                if entry.run_id == run_id and entry.active:
                    entry.active = False
                    cancelled += 1
        return cancelled

    def active_timers(self, run_id: RunId | None = None) -> tuple[ScheduledTimer, ...]:
        """Return snapshots of all currently active timers (optionally filtered by run_id)."""
        with self._lock:
            entries = [
                e.snapshot()
                for e in self._timers.values()
                if e.active and (run_id is None or e.run_id == run_id)
            ]
        entries.sort(key=lambda t: (t.fire_at_monotonic, str(t.run_id), t.timer_id))
        return tuple(entries)

    def _prune_inactive_heap_top_locked(self) -> None:
        while self._heap:
            fire_at, _, run_id, timer_id = self._heap[0]
            entry = self._timers.get((run_id, timer_id))
            if entry is None or not entry.active or entry.fire_at_monotonic != fire_at:
                heapq.heappop(self._heap)
            else:
                break

    def next_deadline(self) -> float | None:
        """Return monotonic timestamp of the earliest active timer, or None if idle."""
        with self._lock:
            self._prune_inactive_heap_top_locked()
            if not self._heap:
                return None
            return self._heap[0][0]

    def seconds_until_next_timer(self) -> float | None:
        """Return seconds until next due timer (0.0 if due now, None if no active timers)."""
        deadline = self.next_deadline()
        if deadline is None:
            return None
        return max(0.0, deadline - self._bus.clock.monotonic())

    def tick(self) -> tuple[CommandReply, ...]:
        """Fire every timer whose deadline <= clock.monotonic() via `deadline.reached` on bus."""
        now_mono = self._bus.clock.monotonic()
        due: list[tuple[RunId, str, str, str | None]] = []

        with self._lock:
            while True:
                self._prune_inactive_heap_top_locked()
                if not self._heap:
                    break
                fire_at, _, run_id, timer_id = self._heap[0]
                if fire_at > now_mono:
                    break
                heapq.heappop(self._heap)
                entry = self._timers.get((run_id, timer_id))
                if entry is None or not entry.active or entry.fire_at_monotonic != fire_at:
                    continue
                entry.fired_count += 1
                due.append((entry.run_id, entry.timer_id, entry.kind, entry.target_id))
                if entry.interval_seconds is not None:
                    entry.fire_at_monotonic = fire_at + entry.interval_seconds
                    self._timer_order += 1
                    heapq.heappush(
                        self._heap,
                        (entry.fire_at_monotonic, self._timer_order, entry.run_id, entry.timer_id),
                    )
                else:
                    entry.active = False

        replies: list[CommandReply] = []
        for run_id, timer_id, kind, target_id in due:
            env_id, cmd_id = self._next_cmd_ids(run_id, "tick")
            params: dict[str, Any] = {"timer_id": timer_id, "kind": kind}
            if target_id is not None:
                params["target_id"] = target_id
            replies.append(
                self._bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=run_id,
                        actor=self._service_actor,
                        mode=PrimitiveMode.COMMAND,
                        primitive="deadline.reached",
                        params=params,
                    )
                )
            )
        return tuple(replies)

    def advance_to_next_timer(self, clock: ManualClock) -> tuple[CommandReply, ...]:
        """Advance a ManualClock directly to the next timer deadline and fire due timers."""
        deadline = self.next_deadline()
        if deadline is None:
            return ()
        delta = deadline - clock.monotonic()
        if delta > 0:
            clock.advance(delta)
        return self.tick()

    def wake(self) -> None:
        """Wake any thread sleeping in `wait_until_due_or_wakeup` / `wait_and_tick`."""
        self._wakeup.set()

    def wait_until_due_or_wakeup(self, *, max_wait_seconds: float | None = None) -> None:
        """Sleep with zero polling until next timer, `max_wait_seconds`, or `wake()`."""
        with self._lock:
            self._prune_inactive_heap_top_locked()
            deadline = self._heap[0][0] if self._heap else None
            # Clear while holding _lock so a concurrent schedule_timer()/wake() cannot be missed.
            self._wakeup.clear()
        wait_s = None if deadline is None else max(0.0, deadline - self._bus.clock.monotonic())
        if wait_s is not None and wait_s <= 0:
            return
        if wait_s is None:
            timeout = max_wait_seconds
        elif max_wait_seconds is None:
            timeout = wait_s
        else:
            timeout = min(wait_s, max_wait_seconds)
        if timeout is not None and timeout <= 0:
            return
        self._wakeup.wait(timeout=timeout)

    def wait_and_tick(self, *, max_wait_seconds: float | None = None) -> tuple[CommandReply, ...]:
        """Sleep efficiently until next timer or wakeup event (zero busy-wait), then tick."""
        self._wakeup.clear()
        wait_s = self.seconds_until_next_timer()
        if wait_s is None:
            if max_wait_seconds is not None:
                self._wakeup.wait(timeout=max_wait_seconds)
            return self.tick()
        if wait_s > 0:
            timeout = min(wait_s, max_wait_seconds) if max_wait_seconds is not None else wait_s
            self._wakeup.wait(timeout=timeout)
        return self.tick()


__all__ = [
    "KernelScheduler",
    "ManualClock",
    "ScheduledTimer",
    "SchedulerListener",
]
