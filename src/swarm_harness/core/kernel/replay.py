"""Deterministic event-log replay and client reconnect engine (M2-T4, arch §8.5, §13.4)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from swarm_harness.core.domain import Event, RunId, RunProjectionSet, StoragePort
from swarm_harness.core.kernel.projections import (
    fold_events,
    initial_projections,
    load_projection_set,
    save_projection_set,
)


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """Result of replaying a run from `from_seq` through `at_seq`."""

    run_id: RunId
    from_seq: int
    at_seq: int
    events: tuple[Event, ...]
    projections: RunProjectionSet
    used_snapshot: bool


@dataclass(frozen=True, slots=True)
class ReconnectPayload:
    """Reconnect response (`snapshot + after_seq` delta events) for stateless clients."""

    run_id: RunId
    snapshot: RunProjectionSet
    delta_events: tuple[Event, ...]
    current: RunProjectionSet


class ReplayEngine:
    """Reconstructs deterministic run projections at any sequence number from StoragePort."""

    def __init__(self, storage: StoragePort) -> None:
        self._storage = storage

    def replay(
        self,
        run_id: RunId,
        after_seq: int = 0,
        *,
        up_to_seq: int | None = None,
        base_snapshot: RunProjectionSet | None = None,
    ) -> ReplayResult:
        """Reconstruct run projections by replaying events strictly after `after_seq`.

        - `after_seq=0`: folds from empty initial state through `up_to_seq` (or latest).
        - `after_seq=N` with `base_snapshot` (where `base_snapshot.at_seq == N`): folds only
          delta events `(N..up_to_seq]` directly onto `base_snapshot`.
        - `after_seq=N` without `base_snapshot`: uses the stored projection snapshot if it sits
          exactly at `N`, otherwise folds `[1..N]` first and then folds `(N..up_to_seq]`.
        """
        if after_seq < 0:
            msg = f"after_seq must be >= 0, got {after_seq}"
            raise ValueError(msg)
        if up_to_seq is not None and up_to_seq < after_seq:
            msg = f"up_to_seq ({up_to_seq}) must be >= after_seq ({after_seq})"
            raise ValueError(msg)

        used_snapshot = False
        if base_snapshot is not None:
            if base_snapshot.run_id != run_id:
                msg = (
                    f"base_snapshot run_id '{base_snapshot.run_id}' does not match "
                    f"requested run_id '{run_id}'"
                )
                raise ValueError(msg)
            if base_snapshot.at_seq != after_seq:
                msg = (
                    f"base_snapshot at_seq ({base_snapshot.at_seq}) must equal "
                    f"after_seq ({after_seq})"
                )
                raise ValueError(msg)
            start_state = base_snapshot
            used_snapshot = True
        elif after_seq == 0:
            start_state = initial_projections(run_id)
        else:
            stored = load_projection_set(self._storage, run_id)
            if stored is not None and stored.at_seq == after_seq:
                start_state = stored
                used_snapshot = True
            else:
                prefix_events = self._storage.load_events(
                    run_id,
                    after_seq=0,
                    up_to_seq=after_seq,
                )
                start_state = fold_events(run_id, prefix_events)
                if start_state.at_seq != after_seq:
                    msg = (
                        f"Cannot replay run '{run_id}' from after_seq={after_seq}: "
                        f"log only reaches seq={start_state.at_seq}"
                    )
                    raise ValueError(msg)

        delta_events = tuple(
            self._storage.load_events(run_id, after_seq=after_seq, up_to_seq=up_to_seq)
        )
        final_state = fold_events(run_id, delta_events, initial=start_state)
        return ReplayResult(
            run_id=run_id,
            from_seq=after_seq,
            at_seq=final_state.at_seq,
            events=delta_events,
            projections=final_state,
            used_snapshot=used_snapshot,
        )

    def reconnect(
        self,
        run_id: RunId,
        *,
        after_seq: int | None = None,
        client_snapshot: RunProjectionSet | None = None,
    ) -> ReconnectPayload:
        """Serve `snapshot + after_seq` reconnect semantics for a stateless client."""
        if client_snapshot is not None:
            if client_snapshot.run_id != run_id:
                msg = (
                    f"client_snapshot run_id '{client_snapshot.run_id}' does not match "
                    f"run_id '{run_id}'"
                )
                raise ValueError(msg)
            target_seq = client_snapshot.at_seq if after_seq is None else after_seq
            if target_seq != client_snapshot.at_seq:
                msg = (
                    f"after_seq ({target_seq}) must match client_snapshot.at_seq "
                    f"({client_snapshot.at_seq})"
                )
                raise ValueError(msg)
            res = self.replay(run_id, after_seq=target_seq, base_snapshot=client_snapshot)
            return ReconnectPayload(
                run_id=run_id,
                snapshot=client_snapshot,
                delta_events=res.events,
                current=res.projections,
            )

        if after_seq is not None:
            base = self.replay(run_id, after_seq=0, up_to_seq=after_seq).projections
            if base.at_seq != after_seq:
                msg = (
                    f"Cannot reconnect run '{run_id}' at after_seq={after_seq}: "
                    f"log only reaches seq={base.at_seq}"
                )
                raise ValueError(msg)
            tail = self.replay(run_id, after_seq=after_seq, base_snapshot=base)
            return ReconnectPayload(
                run_id=run_id,
                snapshot=base,
                delta_events=tail.events,
                current=tail.projections,
            )

        # Fresh client connect: use stored projection snapshot if available and valid, then tail.
        stored = load_projection_set(self._storage, run_id)
        last_seq = self._storage.last_seq(run_id)
        if stored is not None and stored.at_seq <= last_seq:
            tail = self.replay(run_id, after_seq=stored.at_seq, base_snapshot=stored)
            return ReconnectPayload(
                run_id=run_id,
                snapshot=stored,
                delta_events=tail.events,
                current=tail.projections,
            )

        full = self.replay(run_id, after_seq=0)
        return ReconnectPayload(
            run_id=run_id,
            snapshot=full.projections,
            delta_events=(),
            current=full.projections,
        )

    def rebuild_projections(self, run_id: RunId) -> RunProjectionSet:
        """Rebuild all five projections from offset 0 and persist them to storage."""
        res = self.replay(run_id, after_seq=0)
        save_projection_set(self._storage, res.projections)
        return res.projections


def replay(
    storage: StoragePort,
    run_id: RunId,
    after_seq: int = 0,
    *,
    up_to_seq: int | None = None,
    base_snapshot: RunProjectionSet | None = None,
) -> ReplayResult:
    """Convenience functional entry point for `ReplayEngine(storage).replay(...)`."""
    return ReplayEngine(storage).replay(
        run_id,
        after_seq=after_seq,
        up_to_seq=up_to_seq,
        base_snapshot=base_snapshot,
    )


# -- replay scrubber (M9-T5, arch §13.4 (1)) ------------------------------------------------------

# Event types a scrubber timeline marks as landmarks (structure, verification, decisions, forks).
TIMELINE_LANDMARKS = frozenset(
    {
        "run.created",
        "run.terminated",
        "run.forked",
        "run.fork.seeded",
        "phase.started",
        "topology.reconfigured",
        "interaction.switched",
        "decision.switched",
        "candidate.published",
        "evaluation.completed",
        "decision.completed",
        "subrun.reported",
        "diagnostic.raised",
        "tree.committed",
        "tree.merged",
        "tree.promoted",
        "primitive.pending_approval",
        "escalation.raised",
    }
)
_CHECKPOINT_EVERY = 64


@dataclass(frozen=True, slots=True)
class ScrubFrame:
    """The run as it stood right after event `at_seq`: the event and every projection."""

    run_id: RunId
    at_seq: int
    last_seq: int
    event: Event | None
    projections: RunProjectionSet
    changed: tuple[str, ...]


class ReplayScrubber:
    """Random access to any sequence point of a run's log, with no LLM calls (arch §13.4).

    Folds `events` from offset 0, keeping a checkpoint every 64 events so stepping back and
    forth across a long run refolds at most one window. The log is the only input: the frame at
    `N` is identical to what the live projections were at `N`.
    """

    def __init__(self, run_id: RunId, events: Sequence[Event]) -> None:
        self._run_id = run_id
        self._events = tuple(events)
        self._checkpoints: dict[int, RunProjectionSet] = {0: initial_projections(run_id)}

    @property
    def last_seq(self) -> int:
        return self._events[-1].seq if self._events else 0

    def _state_at(self, at_seq: int) -> RunProjectionSet:
        base = max(s for s in self._checkpoints if s <= at_seq)
        state = self._checkpoints[base]
        for ev in self._events[base:at_seq]:
            state = fold_events(self._run_id, (ev,), initial=state)
            if ev.seq % _CHECKPOINT_EVERY == 0:
                self._checkpoints.setdefault(ev.seq, state)
        return state

    def frame(self, at_seq: int | None = None) -> ScrubFrame:
        """The frame at `at_seq` (default: the latest); out-of-range seqs raise ValueError."""
        seq = self.last_seq if at_seq is None else at_seq
        if not 0 <= seq <= self.last_seq:
            msg = f"at_seq must be in 0..{self.last_seq}, got {seq}"
            raise ValueError(msg)
        state = self._state_at(seq)
        changed: tuple[str, ...] = ()
        if seq > 0:
            before = self._state_at(seq - 1).as_projection_map()
            after = state.as_projection_map()
            changed = tuple(
                name
                for name in sorted(after)
                if _without_seq(after[name]) != _without_seq(before.get(name))
            )
        return ScrubFrame(
            run_id=self._run_id,
            at_seq=seq,
            last_seq=self.last_seq,
            event=self._events[seq - 1] if seq > 0 else None,
            projections=state,
            changed=changed,
        )

    def timeline(self, *, landmarks_only: bool = True) -> tuple[dict[str, Any], ...]:
        """One marker per (landmark) event: seq, type, actor, phase."""
        return tuple(
            {
                "seq": ev.seq,
                "type": ev.type,
                "actor": f"{ev.actor.kind.value}:{ev.actor.id}",
                "phase_id": str(ev.phase_id) if ev.phase_id is not None else None,
            }
            for ev in self._events
            if not landmarks_only or ev.type in TIMELINE_LANDMARKS
        )


def _without_seq(projection: Any) -> Any:
    data = projection.to_dict() if hasattr(projection, "to_dict") else projection
    if isinstance(data, Mapping):
        return {k: v for k, v in data.items() if k != "at_seq"}
    return data


__all__ = [
    "TIMELINE_LANDMARKS",
    "ReconnectPayload",
    "ReplayEngine",
    "ReplayResult",
    "ReplayScrubber",
    "ScrubFrame",
    "replay",
]
