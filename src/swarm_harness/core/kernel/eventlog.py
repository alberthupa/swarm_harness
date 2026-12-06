"""Append-only, per-run, bus-guarded in-memory event log (M1-T5, arch §3.2, §13.1)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from swarm_harness.core.domain.actor import Actor
from swarm_harness.core.domain.errors import BusOnlyMutationError
from swarm_harness.core.domain.event_schemas import EVENT_SCHEMA_VERSION
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import EventId, PhaseId, RunId


class _BusWriteToken:
    """Opaque capability token minted exclusively by CommandBus to enforce single write path."""

    __slots__ = ()


class InMemoryEventLog:
    """Append-only per-run event log whose write path is gated on the owning CommandBus token."""

    def __init__(self, *, owner_token: object) -> None:
        if not isinstance(owner_token, _BusWriteToken):
            msg = "InMemoryEventLog must be constructed with a CommandBus write token"
            raise BusOnlyMutationError(msg)
        self._owner_token: _BusWriteToken = owner_token
        self._by_run: dict[RunId, list[Event]] = {}
        self._by_id: dict[tuple[RunId, EventId], Event] = {}

    def _require_token(self, token: object) -> None:
        if token is not self._owner_token:
            msg = "Direct event-log mutation outside CommandBus is forbidden"
            raise BusOnlyMutationError(msg)

    def _append_with_token(
        self,
        token: object,
        *,
        run_id: RunId,
        event_type: str,
        actor: Actor,
        payload: Mapping[str, Any],
        timestamp: str,
        phase_id: PhaseId | None = None,
        cause: EventId | None = None,
        schema_version: int = EVENT_SCHEMA_VERSION,
    ) -> Event:
        """Append a versioned event with provenance; only callable with the bus write token."""
        self._require_token(token)
        if not str(run_id).strip():
            msg = "Event run_id must be non-empty"
            raise ValueError(msg)
        if not event_type.strip():
            msg = "Event type must be non-empty"
            raise ValueError(msg)
        if schema_version < 1:
            msg = f"Event schema_version must be >= 1, got {schema_version}"
            raise ValueError(msg)

        run_events = self._by_run.setdefault(run_id, [])
        seq = len(run_events) + 1
        event_id = EventId(f"ev_{run_id}_{seq:06d}")
        event = Event(
            event_id=event_id,
            run_id=run_id,
            seq=seq,
            type=event_type,
            schema_version=schema_version,
            timestamp=timestamp,
            actor=actor,
            payload=copy.deepcopy(dict(payload)),
            phase_id=phase_id,
            cause=cause,
        )
        run_events.append(event)
        self._by_id[(run_id, event_id)] = event
        return copy.deepcopy(event)

    def _hydrate_events_with_token(
        self,
        token: object,
        run_id: RunId,
        events: Sequence[Event],
    ) -> None:
        """Load pre-committed events from durable storage into the in-memory mirror."""
        self._require_token(token)
        run_events = self._by_run.setdefault(run_id, [])
        existing_seq = len(run_events)
        for ev in events:
            if ev.run_id != run_id:
                msg = f"Event run_id '{ev.run_id}' does not match hydration run_id '{run_id}'"
                raise ValueError(msg)
            if ev.seq <= existing_seq:
                continue
            if ev.seq != len(run_events) + 1:
                msg = (
                    f"Non-contiguous event seq during hydration for '{run_id}': "
                    f"expected {len(run_events) + 1}, got {ev.seq}"
                )
                raise ValueError(msg)
            copied = copy.deepcopy(ev)
            run_events.append(copied)
            self._by_id[(run_id, copied.event_id)] = copied

    def events(self, run_id: RunId, *, after_seq: int = 0) -> tuple[Event, ...]:
        """Return ordered immutable copies of events for run_id strictly after after_seq."""
        run_events = self._by_run.get(run_id, [])
        return tuple(copy.deepcopy(ev) for ev in run_events if ev.seq > after_seq)

    def last_seq(self, run_id: RunId) -> int:
        return len(self._by_run.get(run_id, ()))

    def get_event(self, run_id: RunId, event_id: EventId) -> Event | None:
        found = self._by_id.get((run_id, event_id))
        return copy.deepcopy(found) if found is not None else None

    def run_ids(self) -> tuple[RunId, ...]:
        return tuple(self._by_run.keys())

    def count(self, run_id: RunId) -> int:
        return len(self._by_run.get(run_id, ()))


__all__ = ["InMemoryEventLog"]
