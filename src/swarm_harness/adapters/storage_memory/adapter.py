"""In-memory fake StoragePort adapter for fast, deterministic tests (M2-T1)."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from swarm_harness.core.domain import (
    BlobNotFoundError,
    CommandId,
    CommandOutcomeRecord,
    CommitBatch,
    Event,
    PendingEffect,
    PendingEffectStatus,
    RunId,
    SequenceConflictError,
    StorageError,
)


def _validate_blob_key(key: str) -> str:
    cleaned = key.strip()
    if not cleaned or cleaned.startswith("/") or cleaned.startswith("\\") or "\x00" in cleaned:
        msg = f"Invalid blob key: {key!r}"
        raise StorageError(msg)
    parts = cleaned.replace("\\", "/").split("/")
    if any(part in {"", ".", ".."} for part in parts):
        msg = f"Invalid blob key path segment: {key!r}"
        raise StorageError(msg)
    return "/".join(parts)


class InMemoryStorageAdapter:
    """Thread-safe, transactional in-memory fake implementing StoragePort."""

    def __init__(
        self,
        *,
        on_commit_stage: Callable[[str], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._events: dict[RunId, list[Event]] = {}
        self._projections: dict[RunId, dict[str, dict[str, Any]]] = {}
        self._blobs: dict[tuple[RunId, str], bytes] = {}
        self._pending_effects: dict[tuple[RunId, str], PendingEffect] = {}
        self._outcomes_by_cmd: dict[tuple[RunId, CommandId], CommandOutcomeRecord] = {}
        self._outcomes_by_idem: dict[tuple[RunId, str], CommandOutcomeRecord] = {}
        self._on_commit_stage = on_commit_stage

    def _validate_events_for_append(
        self,
        run_id: RunId,
        events: Sequence[Event],
        *,
        expected_last_seq: int | None = None,
    ) -> None:
        existing = self._events.get(run_id, [])
        actual_last_seq = existing[-1].seq if existing else 0
        if expected_last_seq is not None and actual_last_seq != expected_last_seq:
            raise SequenceConflictError(str(run_id), expected_last_seq, actual_last_seq)

        next_seq = actual_last_seq + 1
        seen_event_ids = {ev.event_id for ev in existing}
        for ev in events:
            if ev.run_id != run_id:
                msg = f"Event run_id '{ev.run_id}' does not match target run_id '{run_id}'"
                raise StorageError(msg)
            if ev.seq != next_seq:
                raise SequenceConflictError(str(run_id), next_seq, ev.seq)
            if ev.event_id in seen_event_ids:
                msg = f"Duplicate event_id '{ev.event_id}' for run '{run_id}'"
                raise StorageError(msg)
            seen_event_ids.add(ev.event_id)
            next_seq += 1

    def append_events(self, run_id: RunId, events: Sequence[Event]) -> None:
        if not events:
            return
        with self._lock:
            self._validate_events_for_append(run_id, events)
            bucket = self._events.setdefault(run_id, [])
            for ev in events:
                bucket.append(copy.deepcopy(ev))

    def load_events(
        self,
        run_id: RunId,
        *,
        after_seq: int = 0,
        up_to_seq: int | None = None,
    ) -> tuple[Event, ...]:
        if after_seq < 0:
            msg = f"after_seq must be >= 0, got {after_seq}"
            raise ValueError(msg)
        if up_to_seq is not None and up_to_seq < 0:
            msg = f"up_to_seq must be >= 0, got {up_to_seq}"
            raise ValueError(msg)
        with self._lock:
            events = self._events.get(run_id, [])
            result: list[Event] = []
            for ev in events:
                if ev.seq <= after_seq:
                    continue
                if up_to_seq is not None and ev.seq > up_to_seq:
                    break
                result.append(copy.deepcopy(ev))
            return tuple(result)

    def last_seq(self, run_id: RunId) -> int:
        with self._lock:
            events = self._events.get(run_id)
            return events[-1].seq if events else 0

    def list_runs(self) -> tuple[RunId, ...]:
        with self._lock:
            all_ids: set[RunId] = set(self._events.keys()) | set(self._projections.keys())
            all_ids.update(rid for rid, _ in self._pending_effects)
            all_ids.update(rid for rid, _ in self._outcomes_by_cmd)
            return tuple(sorted(all_ids, key=str))

    def save_projection(self, run_id: RunId, name: str, data: Mapping[str, Any]) -> None:
        if not name.strip():
            msg = "Projection name must be non-empty"
            raise StorageError(msg)
        with self._lock:
            run_proj = self._projections.setdefault(run_id, {})
            run_proj[name] = copy.deepcopy(dict(data))

    def load_projection(self, run_id: RunId, name: str) -> Mapping[str, Any] | None:
        with self._lock:
            data = self._projections.get(run_id, {}).get(name)
            return copy.deepcopy(data) if data is not None else None

    def delete_projections(self, run_id: RunId) -> None:
        with self._lock:
            self._projections.pop(run_id, None)

    def save_blob(self, run_id: RunId, key: str, content: bytes) -> str:
        normalized = _validate_blob_key(key)
        with self._lock:
            self._blobs[(run_id, normalized)] = bytes(content)
            return f"mem://{run_id}/artifacts/{normalized}"

    def load_blob(self, run_id: RunId, key: str) -> bytes:
        normalized = _validate_blob_key(key)
        with self._lock:
            data = self._blobs.get((run_id, normalized))
            if data is None:
                raise BlobNotFoundError(str(run_id), normalized)
            return bytes(data)

    def commit(self, batch: CommitBatch) -> None:
        """Atomically commit events + projections + pending effects + command outcome."""
        with self._lock:
            # 1. Validate everything up front before staging or mutating.
            self._validate_events_for_append(
                batch.run_id,
                batch.events,
                expected_last_seq=batch.expected_last_seq,
            )

            seen_effect_ids: set[str] = set()
            for eff in batch.pending_effects:
                if eff.run_id != batch.run_id:
                    msg = (
                        f"PendingEffect '{eff.effect_id}' run_id '{eff.run_id}' does not match "
                        f"batch run_id '{batch.run_id}'"
                    )
                    raise StorageError(msg)
                if eff.effect_id in seen_effect_ids or (batch.run_id, eff.effect_id) in (
                    self._pending_effects
                ):
                    msg = f"Duplicate pending effect_id '{eff.effect_id}' for run '{batch.run_id}'"
                    raise StorageError(msg)
                seen_effect_ids.add(eff.effect_id)

            for name in batch.projections:
                if not name.strip():
                    msg = "Projection name in CommitBatch must be non-empty"
                    raise StorageError(msg)

            if batch.command_outcome is not None:
                if batch.command_outcome.run_id != batch.run_id:
                    msg = (
                        f"CommandOutcomeRecord run_id '{batch.command_outcome.run_id}' does not "
                        f"match batch run_id '{batch.run_id}'"
                    )
                    raise StorageError(msg)
                cmd_key = (batch.run_id, batch.command_outcome.command_id)
                if cmd_key in self._outcomes_by_cmd:
                    msg = (
                        f"Duplicate command_id '{batch.command_outcome.command_id}' "
                        f"for run '{batch.run_id}'"
                    )
                    raise StorageError(msg)
                if batch.command_outcome.idempotency_key is not None:
                    idem_key = (batch.run_id, batch.command_outcome.idempotency_key)
                    if idem_key in self._outcomes_by_idem:
                        msg = (
                            f"Duplicate idempotency_key '{batch.command_outcome.idempotency_key}' "
                            f"for run '{batch.run_id}'"
                        )
                        raise StorageError(msg)

            # 2. Stage copies so any mid-commit exception leaves stored state untouched.
            staged_events = [Event.from_dict(ev.to_dict()) for ev in batch.events]
            staged_projections = {
                name: copy.deepcopy(dict(data)) for name, data in batch.projections.items()
            }
            staged_effects = [
                PendingEffect.from_dict(eff.to_dict()) for eff in batch.pending_effects
            ]
            staged_outcome = (
                CommandOutcomeRecord.from_dict(batch.command_outcome.to_dict())
                if batch.command_outcome is not None
                else None
            )

            if self._on_commit_stage is not None:
                self._on_commit_stage("after_events")
                self._on_commit_stage("after_projections")
                self._on_commit_stage("before_commit")

            # 3. Publish staged writes atomically under lock.
            if staged_events:
                self._events.setdefault(batch.run_id, []).extend(staged_events)
            if staged_projections:
                self._projections.setdefault(batch.run_id, {}).update(staged_projections)
            for eff in staged_effects:
                self._pending_effects[(batch.run_id, eff.effect_id)] = eff
            if staged_outcome is not None:
                self._outcomes_by_cmd[(batch.run_id, staged_outcome.command_id)] = staged_outcome
                if staged_outcome.idempotency_key is not None:
                    self._outcomes_by_idem[(batch.run_id, staged_outcome.idempotency_key)] = (
                        staged_outcome
                    )

    def load_pending_effects(
        self,
        run_id: RunId | None = None,
        *,
        statuses: Sequence[PendingEffectStatus] | None = None,
    ) -> tuple[PendingEffect, ...]:
        allowed = set(statuses) if statuses is not None else None
        with self._lock:
            matched: list[PendingEffect] = []
            for (eff_run_id, _), eff in self._pending_effects.items():
                if run_id is not None and eff_run_id != run_id:
                    continue
                if allowed is not None and eff.status not in allowed:
                    continue
                matched.append(PendingEffect.from_dict(eff.to_dict()))
            matched.sort(key=lambda item: (str(item.run_id), item.at_seq, item.effect_id))
            return tuple(matched)

    def update_pending_effect(
        self,
        run_id: RunId,
        effect_id: str,
        *,
        status: PendingEffectStatus,
        attempts: int | None = None,
        last_error: str | None = None,
    ) -> PendingEffect:
        with self._lock:
            key = (run_id, effect_id)
            current = self._pending_effects.get(key)
            if current is None:
                msg = f"PendingEffect '{effect_id}' not found for run '{run_id}'"
                raise StorageError(msg)
            updated = PendingEffect(
                effect_id=current.effect_id,
                run_id=current.run_id,
                at_seq=current.at_seq,
                kind=current.kind,
                target_id=current.target_id,
                payload=dict(current.payload),
                supports_dedup=current.supports_dedup,
                status=status,
                attempts=attempts if attempts is not None else current.attempts,
                last_error=last_error if last_error is not None else current.last_error,
                revision=current.revision,
            )
            self._pending_effects[key] = updated
            return PendingEffect.from_dict(updated.to_dict())

    def load_command_outcome(
        self,
        run_id: RunId,
        *,
        command_id: CommandId | None = None,
        idempotency_key: str | None = None,
    ) -> CommandOutcomeRecord | None:
        with self._lock:
            found: CommandOutcomeRecord | None = None
            if command_id is not None:
                found = self._outcomes_by_cmd.get((run_id, command_id))
            if found is None and idempotency_key is not None:
                found = self._outcomes_by_idem.get((run_id, idempotency_key))
            return CommandOutcomeRecord.from_dict(found.to_dict()) if found is not None else None


__all__ = ["InMemoryStorageAdapter"]
