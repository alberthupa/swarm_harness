"""Driven port interfaces for hexagonal decoupling (arch_summary.md §5, §10, §12, §13)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from swarmh.core.domain.events import Event
from swarmh.core.domain.health import PreflightReport, PreflightRequest
from swarmh.core.domain.ids import CandidateId, CommandId, EvalId, RunId
from swarmh.core.domain.persistence import (
    CommandOutcomeRecord,
    CommitBatch,
    PendingEffect,
    PendingEffectStatus,
)
from swarmh.core.domain.session import (
    HarnessCapabilityDescriptor,
    HarnessLaunchRequest,
    InterruptResult,
    ResolvedLaunchPlan,
    SendReceipt,
    SessionSpawnSpec,
    SessionStatus,
    SessionSubscription,
    TrustLease,
    TrustReconciliationReport,
)
from swarmh.core.domain.workspace import (
    BundleOutcome,
    CommitOutcome,
    MergeOutcome,
    PromoteOutcome,
    RunRootInfo,
    TreeInfo,
    TreeKind,
)


@runtime_checkable
class Clock(Protocol):
    """Time source port enabling deterministic tests via a fake clock."""

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


@runtime_checkable
class SessionPort(Protocol):
    """Port for launching, steering, inspecting, and stopping individual agent sessions."""

    def spawn(self, spec: SessionSpawnSpec) -> str: ...

    def send(
        self,
        session_id: str,
        message: str,
        *,
        wait_until_idle: bool = True,
        force: bool = False,
        timeout_s: float | None = None,
    ) -> SendReceipt: ...

    def interrupt(
        self,
        session_id: str,
        *,
        timeout_s: float | None = None,
    ) -> InterruptResult: ...

    def send_keys(
        self,
        session_id: str,
        keys: Sequence[str],
    ) -> Mapping[str, Any]: ...

    def stop(self, session_id: str, *, remove: bool = True) -> SessionStatus: ...

    def read(self, session_id: str, *, tail_lines: int | None = None) -> str: ...

    def status(self, session_id: str) -> SessionStatus: ...

    def list_sessions(
        self,
        *,
        run_id: RunId | None = None,
        labels: Mapping[str, str] | None = None,
        include_finished: bool = False,
    ) -> Sequence[SessionStatus]: ...

    def subscribe(self, run_id: RunId) -> SessionSubscription: ...

    def capability_descriptor(self, harness: str) -> HarnessCapabilityDescriptor | None: ...


@runtime_checkable
class HarnessDriverPort(Protocol):
    """Port implemented by each individual harness driver (codex, claude, agy, opencode, pi)."""

    @property
    def harness_id(self) -> str: ...

    def capability_descriptor(self) -> HarnessCapabilityDescriptor: ...

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan: ...

    def setup_trust(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
    ) -> TrustLease: ...

    def teardown_trust(self, lease: TrustLease) -> None: ...

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport: ...


@runtime_checkable
class HealthCheckerPort(Protocol):
    """Per-harness preflight checker: static checks + bounded probe (arch §10.2.1, ADR 0010)."""

    @property
    def harness_id(self) -> str: ...

    def cache_identity(self, request: PreflightRequest) -> str:
        """Cheap identity (harness version + directory fingerprint) for the verdict cache."""
        ...

    def preflight(self, request: PreflightRequest) -> PreflightReport: ...


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    """Request contract sent to an independent evaluator (arch_summary.md §12.1-12.2)."""

    eval_id: EvalId
    run_id: RunId
    category: str
    candidate_ids: tuple[CandidateId, ...] = ()
    criteria_revision: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)
    evaluator_id: str | None = None
    evaluator_version: str = "1.0.0"
    candidate_revisions: dict[str, int] = field(default_factory=dict)
    candidate_authors: dict[str, str] = field(default_factory=dict)
    base_dir: str | None = None
    candidate_dirs: dict[str, str] = field(default_factory=dict)
    allowed_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    timeout_seconds: float = 30.0
    at_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": str(self.eval_id),
            "run_id": str(self.run_id),
            "category": self.category,
            "candidate_ids": [str(c) for c in self.candidate_ids],
            "criteria_revision": self.criteria_revision,
            "metadata": dict(self.metadata),
            "evaluator_id": self.evaluator_id,
            "evaluator_version": self.evaluator_version,
            "candidate_revisions": dict(self.candidate_revisions),
            "candidate_authors": dict(self.candidate_authors),
            "base_dir": self.base_dir,
            "candidate_dirs": dict(self.candidate_dirs),
            "allowed_paths": list(self.allowed_paths),
            "protected_paths": list(self.protected_paths),
            "timeout_seconds": self.timeout_seconds,
            "at_seq": self.at_seq,
        }


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Structured result returned by an independent evaluator (arch_summary.md §12.2)."""

    eval_id: EvalId
    run_id: RunId
    at_seq: int
    category: str
    artifact: dict[str, Any] = field(default_factory=dict)
    process: dict[str, Any] = field(default_factory=dict)
    recommended_action: str | None = None
    evaluator_id: str | None = None
    evaluator_version: str | None = None
    criteria_revision: int = 1
    candidate_revisions: dict[str, int] = field(default_factory=dict)
    protected_path_violations: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": str(self.eval_id),
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "category": self.category,
            "artifact": dict(self.artifact),
            "process": dict(self.process),
            "recommended_action": self.recommended_action,
            "evaluator_id": self.evaluator_id,
            "evaluator_version": self.evaluator_version,
            "criteria_revision": self.criteria_revision,
            "candidate_revisions": dict(self.candidate_revisions),
            "protected_path_violations": {
                k: list(v) for k, v in self.protected_path_violations.items()
            },
        }


@runtime_checkable
class EvaluatorPort(Protocol):
    """Port for independent artifact or process evaluators."""

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult: ...


@runtime_checkable
class EvaluatorConfigValidator(Protocol):
    """Pure validator hook supplied by an evaluator adapter to validate & pin run config."""

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]: ...


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    """One file entry in an immutable workspace snapshot manifest."""

    path: str  # normalized relative POSIX path
    mode: str  # git/POSIX file mode string, e.g. "100644", "100755", "120000"
    size: int
    sha256: str  # lowercase hex SHA-256 content digest


@runtime_checkable
class SnapshotReader(Protocol):
    """Narrow read-only port exposing binary manifests & bounded byte reads at a pinned ref."""

    def manifest(self, run_id: RunId, ref: str) -> tuple[SnapshotEntry, ...]: ...

    def read_bytes(self, run_id: RunId, ref: str, path: str, *, max_bytes: int) -> bytes | None: ...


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
    """Port for the run's git forest (arch_summary.md §10.5, §10.5.1, §13.2; M7, ADR 0015).

    Refs accepted wherever a `ref` is taken: `"base"` (the run's pinned `base_sha`), a tree id
    (that tree's current head), or a backend ref/commit id. Every mutating call returns the
    resulting commit id so callers can record it in the event log.
    """

    def init_run(self, run_id: RunId, *, source: str, base_ref: str = "HEAD") -> RunRootInfo:
        """Materialize the run root pinned at `base_ref` of `source` (shadow repo if not git)."""
        ...

    def create(
        self,
        run_id: RunId,
        tree_id: str,
        *,
        base_ref: str,
        kind: TreeKind = TreeKind.CANDIDATE,
        owner_agent_id: str | None = None,
    ) -> TreeInfo: ...

    def checkout(self, run_id: RunId, tree_id: str, ref: str) -> TreeInfo: ...

    def branch(
        self,
        run_id: RunId,
        source_tree: str,
        new_tree_id: str,
        *,
        kind: TreeKind = TreeKind.CANDIDATE,
        owner_agent_id: str | None = None,
    ) -> TreeInfo: ...

    def snapshot(self, run_id: RunId, tree_id: str, message: str) -> CommitOutcome: ...

    def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> MergeOutcome:
        """Merge `source_ref` into `target_tree`; a conflict leaves the tree head unchanged."""
        ...

    def diff(self, run_id: RunId, base_ref: str, head_ref: str) -> str: ...

    def promote(self, run_id: RunId, tree_id: str, target_ref: str) -> PromoteOutcome: ...

    def list_trees(self, run_id: RunId) -> Sequence[TreeInfo]: ...

    def resolve(self, run_id: RunId, ref: str) -> str: ...

    def read_file(self, run_id: RunId, ref: str, path: str) -> str | None:
        """Content of `path` at commit `ref` (None when absent) — read-only peer inspection."""
        ...

    def bind_view(self, run_id: RunId, agent_id: str, tree_id: str) -> str:
        """Point the agent's stable view path (`trees/view/<agent>`) at a tree; return it."""
        ...

    def bundle(self, run_id: RunId) -> BundleOutcome:
        """Capture every tree and commit of the forest into the run's `repo.bundle`."""
        ...

    def restore(
        self,
        run_id: RunId,
        bundle_path: str,
        trees: Sequence[TreeInfo],
        *,
        base_sha: str,
    ) -> Sequence[TreeInfo]:
        """Rebuild the forest from `repo.bundle` with each tree at its recorded head."""
        ...


@runtime_checkable
class ControlConnection(Protocol):
    """One client connection of the control API (arch §14): feed it decoded messages."""

    def handle(self, message: Mapping[str, Any]) -> None:
        """Handle one decoded JSON-RPC message; replies and pushes go out via `send`."""
        ...

    def close(self) -> None: ...


@runtime_checkable
class ControlEndpoint(Protocol):
    """What a control-socket transport adapter serves (the API gateway, M8-T1)."""

    def connect(self, send: Callable[[dict[str, Any]], None]) -> ControlConnection:
        """Open a connection whose outbound messages are passed to `send`."""
        ...


__all__ = [
    "Clock",
    "ControlConnection",
    "ControlEndpoint",
    "EvaluationRequest",
    "EvaluationResult",
    "EvaluatorConfigValidator",
    "EvaluatorPort",
    "HarnessDriverPort",
    "HealthCheckerPort",
    "SessionPort",
    "SnapshotEntry",
    "SnapshotReader",
    "StoragePort",
    "WorkspacePort",
]
