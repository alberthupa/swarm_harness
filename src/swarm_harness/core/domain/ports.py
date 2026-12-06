"""Driven port interfaces for hexagonal decoupling (arch_summary.md §5, §10, §12, §13)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CandidateId, CommandId, EvalId, RunId
from swarm_harness.core.domain.persistence import (
    CommandOutcomeRecord,
    CommitBatch,
    PendingEffect,
    PendingEffectStatus,
)


@runtime_checkable
class Clock(Protocol):
    """Time source port enabling deterministic tests via a fake clock."""

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


@runtime_checkable
class SessionPort(Protocol):
    """Port for launching, steering, inspecting, and stopping individual agent sessions."""

    def spawn(self, spec: Mapping[str, Any]) -> str: ...

    def send(self, session_id: str, message: str) -> None: ...

    def interrupt(self, session_id: str) -> None: ...

    def stop(self, session_id: str) -> None: ...

    def read(self, session_id: str, *, tail_lines: int | None = None) -> str: ...

    def status(self, session_id: str) -> Mapping[str, Any]: ...

    def subscribe(self, run_id: RunId) -> Iterator[Mapping[str, Any]]: ...


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    """Minimal request contract sent to an independent evaluator (arch_summary.md §12.2)."""

    eval_id: EvalId
    run_id: RunId
    category: str
    candidate_ids: tuple[CandidateId, ...] = ()
    criteria_revision: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Minimal structured result returned by an independent evaluator (arch_summary.md §12.2)."""

    eval_id: EvalId
    run_id: RunId
    at_seq: int
    category: str
    artifact: dict[str, Any] = field(default_factory=dict)
    process: dict[str, Any] = field(default_factory=dict)
    recommended_action: str | None = None


@runtime_checkable
class EvaluatorPort(Protocol):
    """Port for independent artifact or process evaluators."""

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult: ...


@runtime_checkable
class StoragePort(Protocol):
    """Port for append-only event storage, rebuildable projections, pending effects, and blobs."""

    def append_events(self, run_id: RunId, events: Sequence[Event]) -> None: ...

    def load_events(
        self,
        run_id: RunId,
        *,
        after_seq: int = 0,
        up_to_seq: int | None = None,
    ) -> Sequence[Event]: ...

    def last_seq(self, run_id: RunId) -> int: ...

    def list_runs(self) -> Sequence[RunId]: ...

    def save_projection(self, run_id: RunId, name: str, data: Mapping[str, Any]) -> None: ...

    def load_projection(self, run_id: RunId, name: str) -> Mapping[str, Any] | None: ...

    def delete_projections(self, run_id: RunId) -> None: ...

    def save_blob(self, run_id: RunId, key: str, content: bytes) -> str: ...

    def load_blob(self, run_id: RunId, key: str) -> bytes: ...

    def commit(self, batch: CommitBatch) -> None: ...

    def load_pending_effects(
        self,
        run_id: RunId | None = None,
        *,
        statuses: Sequence[PendingEffectStatus] | None = None,
    ) -> Sequence[PendingEffect]: ...

    def update_pending_effect(
        self,
        run_id: RunId,
        effect_id: str,
        *,
        status: PendingEffectStatus,
        attempts: int | None = None,
        last_error: str | None = None,
    ) -> PendingEffect: ...

    def load_command_outcome(
        self,
        run_id: RunId,
        *,
        command_id: CommandId | None = None,
        idempotency_key: str | None = None,
    ) -> CommandOutcomeRecord | None: ...


@runtime_checkable
class WorkspacePort(Protocol):
    """Port for multi-tree git/directory workspace management (arch_summary.md §10.5.1)."""

    def create(self, run_id: RunId, name: str, *, base_ref: str) -> str: ...

    def checkout(self, run_id: RunId, tree_id: str, ref: str) -> str: ...

    def branch(self, run_id: RunId, source_tree: str, new_name: str) -> str: ...

    def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> Mapping[str, Any]: ...

    def diff(self, run_id: RunId, base_ref: str, head_ref: str) -> str: ...

    def promote(self, run_id: RunId, tree_id: str, target_ref: str) -> str: ...

    def list_trees(self, run_id: RunId) -> Sequence[Mapping[str, Any]]: ...


__all__ = [
    "Clock",
    "EvaluationRequest",
    "EvaluationResult",
    "EvaluatorPort",
    "SessionPort",
    "StoragePort",
    "WorkspacePort",
]
