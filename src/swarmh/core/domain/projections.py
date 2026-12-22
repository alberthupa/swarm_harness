"""Pure domain models for the five rebuildable run projections (M2-T3, arch §13.1)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.authority import ApprovalMode
from swarmh.core.domain.ids import PhaseId, RunId
from swarmh.core.domain.lifecycle import (
    ConfigRevision,
    DecisionRecord,
    ObjectiveRevision,
    PhaseRecord,
)
from swarmh.core.domain.session import (
    HarnessCapabilityDescriptor,
    ResolvedLaunchSettings,
)

PROJECTION_RUN_STATE = "run_state"
PROJECTION_ROSTER = "roster"
PROJECTION_TOPOLOGY = "topology"
PROJECTION_BUDGET = "budget"
PROJECTION_CANDIDATES = "candidates"
PROJECTION_SHARED_STATE = "shared_state"
PROJECTION_CONTROL = "control"
PROJECTION_EVALUATION = "evaluation"
PROJECTION_HEALTH = "health"
PROJECTION_WORKSPACE = "workspace"

ALL_PROJECTION_NAMES: tuple[str, ...] = (
    PROJECTION_RUN_STATE,
    PROJECTION_ROSTER,
    PROJECTION_TOPOLOGY,
    PROJECTION_BUDGET,
    PROJECTION_CANDIDATES,
    PROJECTION_SHARED_STATE,
    PROJECTION_CONTROL,
    PROJECTION_EVALUATION,
    PROJECTION_HEALTH,
    PROJECTION_WORKSPACE,
)

DEFAULT_REVISIONS: Mapping[str, int] = MappingProxyType(
    {
        "run": 0,
        "phase": 0,
        "config": 0,
        "topology": 0,
        "interaction": 0,
        "decision": 0,
        "objective": 0,
        "budget": 0,
    }
)


def _freeze_mapping(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


@dataclass(frozen=True, slots=True)
class RunStateProjection:
    """Authoritative run-level state read model folded from events."""

    run_id: RunId
    at_seq: int = 0
    status: str = "uninitialized"
    aim: str | None = None
    working_dir: str | None = None
    approval_mode: ApprovalMode = ApprovalMode.SUPERVISED
    current_phase_id: PhaseId | None = None
    interaction_protocol: str | None = None
    decision_protocol: str | None = None
    locks: tuple[str, ...] = ()
    revisions: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType(dict(DEFAULT_REVISIONS))
    )
    pending_approvals: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Granted (by user/operator or supervised timeout) but not yet executed (M8-T5, ADR 0016).
    approved_approvals: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Per-run approval gates set by `approval.configure` (M8-T5, ADR 0016).
    auto_approve_after_seconds: float | None = None
    permission_overrides: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    operator_denied_primitives: tuple[str, ...] = ()
    outcome: str | None = None
    termination_reason: str | None = None
    selected_candidate_id: str | None = None
    applied_count: int = 0
    rejected_count: int = 0
    recoveries: int = 0
    # Fork lineage (M9-T5, arch §13.4): on a child `parent_run_id` / `forked_at_seq` / `purpose`
    # (+ `fork_event_id`); on a parent the `children` it forked, newest last.
    lineage: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "lineage", _freeze_mapping(self.lineage))
        if not isinstance(self.revisions, MappingProxyType):
            merged = dict(DEFAULT_REVISIONS)
            merged.update({str(k): int(v) for k, v in self.revisions.items()})
            object.__setattr__(self, "revisions", MappingProxyType(merged))
        if not isinstance(self.pending_approvals, MappingProxyType):
            frozen_pending = {
                str(k): MappingProxyType(copy.deepcopy(dict(v)))
                for k, v in sorted(self.pending_approvals.items())
            }
            object.__setattr__(self, "pending_approvals", MappingProxyType(frozen_pending))
        if not isinstance(self.approved_approvals, MappingProxyType):
            frozen_approved = {
                str(k): MappingProxyType(copy.deepcopy(dict(v)))
                for k, v in sorted(self.approved_approvals.items())
            }
            object.__setattr__(self, "approved_approvals", MappingProxyType(frozen_approved))
        if not isinstance(self.permission_overrides, MappingProxyType):
            object.__setattr__(
                self,
                "permission_overrides",
                MappingProxyType(
                    {str(k): str(v) for k, v in sorted(self.permission_overrides.items())}
                ),
            )
        object.__setattr__(
            self, "operator_denied_primitives", tuple(sorted(set(self.operator_denied_primitives)))
        )
        object.__setattr__(self, "locks", tuple(sorted(set(self.locks))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "status": self.status,
            "aim": self.aim,
            "working_dir": self.working_dir,
            "approval_mode": self.approval_mode.value,
            "current_phase_id": str(self.current_phase_id) if self.current_phase_id else None,
            "interaction_protocol": self.interaction_protocol,
            "decision_protocol": self.decision_protocol,
            "locks": list(self.locks),
            "revisions": dict(self.revisions),
            "pending_approvals": {
                k: copy.deepcopy(dict(v)) for k, v in sorted(self.pending_approvals.items())
            },
            "approved_approvals": {
                k: copy.deepcopy(dict(v)) for k, v in sorted(self.approved_approvals.items())
            },
            "auto_approve_after_seconds": self.auto_approve_after_seconds,
            "permission_overrides": dict(self.permission_overrides),
            "operator_denied_primitives": list(self.operator_denied_primitives),
            "outcome": self.outcome,
            "termination_reason": self.termination_reason,
            "selected_candidate_id": self.selected_candidate_id,
            "applied_count": self.applied_count,
            "rejected_count": self.rejected_count,
            "recoveries": self.recoveries,
            "lineage": copy.deepcopy(dict(self.lineage)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunStateProjection:
        raw_phase = data.get("current_phase_id")
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            status=str(data.get("status", "uninitialized")),
            aim=str(data["aim"]) if data.get("aim") is not None else None,
            working_dir=str(data["working_dir"]) if data.get("working_dir") is not None else None,
            approval_mode=ApprovalMode(
                str(data.get("approval_mode", ApprovalMode.SUPERVISED.value))
            ),
            current_phase_id=PhaseId(str(raw_phase)) if raw_phase is not None else None,
            interaction_protocol=(
                str(data["interaction_protocol"])
                if data.get("interaction_protocol") is not None
                else None
            ),
            decision_protocol=(
                str(data["decision_protocol"])
                if data.get("decision_protocol") is not None
                else None
            ),
            locks=tuple(str(x) for x in data.get("locks", ())),
            revisions={str(k): int(v) for k, v in dict(data.get("revisions", {})).items()},
            pending_approvals={
                str(k): dict(v) for k, v in dict(data.get("pending_approvals", {})).items()
            },
            approved_approvals={
                str(k): dict(v) for k, v in dict(data.get("approved_approvals", {})).items()
            },
            auto_approve_after_seconds=(
                float(data["auto_approve_after_seconds"])
                if data.get("auto_approve_after_seconds") is not None
                else None
            ),
            permission_overrides={
                str(k): str(v) for k, v in dict(data.get("permission_overrides", {})).items()
            },
            operator_denied_primitives=tuple(
                str(x) for x in data.get("operator_denied_primitives", ())
            ),
            outcome=str(data["outcome"]) if data.get("outcome") is not None else None,
            termination_reason=(
                str(data["termination_reason"])
                if data.get("termination_reason") is not None
                else None
            ),
            selected_candidate_id=(
                str(data["selected_candidate_id"])
                if data.get("selected_candidate_id") is not None
                else None
            ),
            applied_count=int(data.get("applied_count", 0)),
            rejected_count=int(data.get("rejected_count", 0)),
            recoveries=int(data.get("recoveries", 0)),
            lineage=dict(data.get("lineage", {})),
        )


@dataclass(frozen=True, slots=True)
class AgentRecord:
    """Projected record for one agent in a run's roster."""

    agent_id: str
    harness: str
    model: str
    role: str | None = None
    effort: str | None = None
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    status: str = "created"
    health: str = "unknown"
    session_id: str | None = None
    spawned_at_seq: int = 0
    updated_at_seq: int = 0
    restarts: int = 0
    pairing_history: tuple[Mapping[str, Any], ...] = ()
    resolved_settings: ResolvedLaunchSettings | None = None
    capability_descriptor: HarnessCapabilityDescriptor | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", _freeze_mapping(self.options))
        object.__setattr__(
            self,
            "pairing_history",
            tuple(_freeze_mapping(item) for item in self.pairing_history),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "harness": self.harness,
            "model": self.model,
            "role": self.role,
            "effort": self.effort,
            "options": copy.deepcopy(dict(self.options)),
            "status": self.status,
            "health": self.health,
            "session_id": self.session_id,
            "spawned_at_seq": self.spawned_at_seq,
            "updated_at_seq": self.updated_at_seq,
            "restarts": self.restarts,
            "pairing_history": [copy.deepcopy(dict(p)) for p in self.pairing_history],
            "resolved_settings": (
                self.resolved_settings.to_dict() if self.resolved_settings is not None else None
            ),
            "capability_descriptor": (
                self.capability_descriptor.to_dict()
                if self.capability_descriptor is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentRecord:
        raw_resolved = data.get("resolved_settings")
        raw_desc = data.get("capability_descriptor")
        return cls(
            agent_id=str(data["agent_id"]),
            harness=str(data["harness"]),
            model=str(data["model"]),
            role=str(data["role"]) if data.get("role") is not None else None,
            effort=str(data["effort"]) if data.get("effort") is not None else None,
            options=dict(data.get("options", {})),
            status=str(data.get("status", "created")),
            health=str(data.get("health", "unknown")),
            session_id=str(data["session_id"]) if data.get("session_id") is not None else None,
            spawned_at_seq=int(data.get("spawned_at_seq", 0)),
            updated_at_seq=int(data.get("updated_at_seq", 0)),
            restarts=int(data.get("restarts", 0)),
            pairing_history=tuple(dict(p) for p in data.get("pairing_history", ())),
            resolved_settings=(
                ResolvedLaunchSettings.from_dict(raw_resolved)
                if isinstance(raw_resolved, Mapping)
                else None
            ),
            capability_descriptor=(
                HarnessCapabilityDescriptor.from_dict(raw_desc)
                if isinstance(raw_desc, Mapping)
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class AgentSettingsComparison:
    """Structured comparison between two agents' persisted resolved launch settings (M3-T4)."""

    left_agent_id: str
    right_agent_id: str
    equivalent: bool
    left_fingerprint: str
    right_fingerprint: str
    differences: Mapping[str, tuple[Any, Any]] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.differences, MappingProxyType):
            object.__setattr__(
                self,
                "differences",
                MappingProxyType(copy.deepcopy(dict(self.differences))),
            )


def compare_agent_settings(left: AgentRecord, right: AgentRecord) -> AgentSettingsComparison:
    """Compare the recorded resolved launch settings of two persisted AgentRecords."""
    if left.resolved_settings is None or right.resolved_settings is None:
        msg = (
            "Both agents must have recorded resolved_settings to compare "
            f"({left.agent_id}={left.resolved_settings is not None}, "
            f"{right.agent_id}={right.resolved_settings is not None})"
        )
        raise ValueError(msg)
    left_fp = left.resolved_settings.pairing_fingerprint()
    right_fp = right.resolved_settings.pairing_fingerprint()
    diffs = left.resolved_settings.diff(right.resolved_settings)
    return AgentSettingsComparison(
        left_agent_id=left.agent_id,
        right_agent_id=right.agent_id,
        equivalent=(left_fp == right_fp and not diffs),
        left_fingerprint=left_fp,
        right_fingerprint=right_fp,
        differences=diffs,
    )


@dataclass(frozen=True, slots=True)
class RosterProjection:
    """Projected agent roster and lifecycle/health status."""

    run_id: RunId
    at_seq: int = 0
    agents: Mapping[str, AgentRecord] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.agents, MappingProxyType):
            object.__setattr__(
                self,
                "agents",
                MappingProxyType(dict(sorted(self.agents.items()))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "agents": {aid: rec.to_dict() for aid, rec in sorted(self.agents.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RosterProjection:
        raw_agents = dict(data.get("agents", {}))
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            agents={aid: AgentRecord.from_dict(rec) for aid, rec in raw_agents.items()},
        )


@dataclass(frozen=True, slots=True)
class TopologyProjection:
    """Projected communication topology graph, edges, roles, and transition history."""

    run_id: RunId
    at_seq: int = 0
    revision: int = 0
    graph: str | None = None
    edges: tuple[tuple[str, str], ...] = ()
    roles: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    history: tuple[Mapping[str, Any], ...] = ()
    # Declarative topology inputs (hub, parents, stages, subgraphs, slices, input edges) recorded
    # by `topology.reconfigured` so hierarchy/linear/sparse/hybrid graphs rebuild exactly (M9-T1).
    spec: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "spec", _freeze_mapping(self.spec))
        normalized_edges = tuple(sorted((str(a), str(b)) for a, b in self.edges))
        object.__setattr__(self, "edges", normalized_edges)
        if not isinstance(self.roles, MappingProxyType):
            object.__setattr__(
                self,
                "roles",
                MappingProxyType({str(k): str(v) for k, v in sorted(self.roles.items())}),
            )
        object.__setattr__(
            self,
            "history",
            tuple(_freeze_mapping(item) for item in self.history),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "revision": self.revision,
            "graph": self.graph,
            "edges": [[a, b] for a, b in self.edges],
            "roles": dict(self.roles),
            "history": [copy.deepcopy(dict(h)) for h in self.history],
            "spec": copy.deepcopy(dict(self.spec)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TopologyProjection:
        raw_edges = data.get("edges", ())
        edges = tuple((str(pair[0]), str(pair[1])) for pair in raw_edges)
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            revision=int(data.get("revision", 0)),
            graph=str(data["graph"]) if data.get("graph") is not None else None,
            edges=edges,
            roles={str(k): str(v) for k, v in dict(data.get("roles", {})).items()},
            history=tuple(dict(h) for h in data.get("history", ())),
            spec=dict(data.get("spec", {})),
        )


@dataclass(frozen=True, slots=True)
class AgentUsageRecord:
    """Per-agent resource usage totals folded from usage events."""

    agent_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    turns: int = 0
    tool_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": round(self.cost_usd, 10),
            "turns": self.turns,
            "tool_calls": self.tool_calls,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentUsageRecord:
        return cls(
            agent_id=str(data["agent_id"]),
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            total_tokens=int(data.get("total_tokens", 0)),
            cost_usd=round(float(data.get("cost_usd", 0.0)), 10),
            turns=int(data.get("turns", 0)),
            tool_calls=int(data.get("tool_calls", 0)),
        )


@dataclass(frozen=True, slots=True)
class BudgetProjection:
    """Projected hard resource budgets and cumulative usage totals."""

    run_id: RunId
    at_seq: int = 0
    revision: int = 0
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    max_wall_seconds: int | None = None
    max_turns: int | None = None
    used_input_tokens: int = 0
    used_output_tokens: int = 0
    used_total_tokens: int = 0
    used_cost_usd: float = 0.0
    used_turns: int = 0
    used_tool_calls: int = 0
    health_probes: int = 0
    by_agent: Mapping[str, AgentUsageRecord] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "used_cost_usd", round(float(self.used_cost_usd), 10))
        if self.max_cost_usd is not None:
            object.__setattr__(self, "max_cost_usd", round(float(self.max_cost_usd), 10))
        if not isinstance(self.by_agent, MappingProxyType):
            object.__setattr__(
                self,
                "by_agent",
                MappingProxyType(dict(sorted(self.by_agent.items()))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "revision": self.revision,
            "max_tokens": self.max_tokens,
            "max_cost_usd": self.max_cost_usd,
            "max_wall_seconds": self.max_wall_seconds,
            "max_turns": self.max_turns,
            "used_input_tokens": self.used_input_tokens,
            "used_output_tokens": self.used_output_tokens,
            "used_total_tokens": self.used_total_tokens,
            "used_cost_usd": round(self.used_cost_usd, 10),
            "used_turns": self.used_turns,
            "used_tool_calls": self.used_tool_calls,
            "health_probes": self.health_probes,
            "by_agent": {aid: rec.to_dict() for aid, rec in sorted(self.by_agent.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BudgetProjection:
        raw_agents = dict(data.get("by_agent", {}))
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            revision=int(data.get("revision", 0)),
            max_tokens=int(data["max_tokens"]) if data.get("max_tokens") is not None else None,
            max_cost_usd=(
                float(data["max_cost_usd"]) if data.get("max_cost_usd") is not None else None
            ),
            max_wall_seconds=(
                int(data["max_wall_seconds"]) if data.get("max_wall_seconds") is not None else None
            ),
            max_turns=int(data["max_turns"]) if data.get("max_turns") is not None else None,
            used_input_tokens=int(data.get("used_input_tokens", 0)),
            used_output_tokens=int(data.get("used_output_tokens", 0)),
            used_total_tokens=int(data.get("used_total_tokens", 0)),
            used_cost_usd=float(data.get("used_cost_usd", 0.0)),
            used_turns=int(data.get("used_turns", 0)),
            used_tool_calls=int(data.get("used_tool_calls", 0)),
            health_probes=int(data.get("health_probes", 0)),
            by_agent={aid: AgentUsageRecord.from_dict(rec) for aid, rec in raw_agents.items()},
        )


@dataclass(frozen=True, slots=True)
class CandidateRecord:
    """Projected record for one candidate solution, its revisions, approvals, and objections."""

    candidate_id: str
    author_id: str
    author_kind: str
    current_revision: int
    summary: str
    artifact_ref: str | None = None
    tree_commit: str | None = None
    revisions: tuple[Mapping[str, Any], ...] = ()
    approvals: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    objections: tuple[Mapping[str, Any], ...] = ()
    status: str = "published"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "revisions",
            tuple(_freeze_mapping(item) for item in self.revisions),
        )
        if not isinstance(self.approvals, MappingProxyType):
            frozen_approvals = {
                str(k): _freeze_mapping(v) for k, v in sorted(self.approvals.items())
            }
            object.__setattr__(self, "approvals", MappingProxyType(frozen_approvals))
        object.__setattr__(
            self,
            "objections",
            tuple(_freeze_mapping(item) for item in self.objections),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "author_id": self.author_id,
            "author_kind": self.author_kind,
            "current_revision": self.current_revision,
            "summary": self.summary,
            "artifact_ref": self.artifact_ref,
            "tree_commit": self.tree_commit,
            "revisions": [copy.deepcopy(dict(r)) for r in self.revisions],
            "approvals": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.approvals.items())},
            "objections": [copy.deepcopy(dict(o)) for o in self.objections],
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CandidateRecord:
        return cls(
            candidate_id=str(data["candidate_id"]),
            author_id=str(data["author_id"]),
            author_kind=str(data["author_kind"]),
            current_revision=int(data["current_revision"]),
            summary=str(data["summary"]),
            artifact_ref=(
                str(data["artifact_ref"]) if data.get("artifact_ref") is not None else None
            ),
            tree_commit=str(data["tree_commit"]) if data.get("tree_commit") is not None else None,
            revisions=tuple(dict(r) for r in data.get("revisions", ())),
            approvals={str(k): dict(v) for k, v in dict(data.get("approvals", {})).items()},
            objections=tuple(dict(o) for o in data.get("objections", ())),
            status=str(data.get("status", "published")),
        )


@dataclass(frozen=True, slots=True)
class CandidatesProjection:
    """Projected catalog of published candidates, peer approvals, and winner selection."""

    run_id: RunId
    at_seq: int = 0
    candidates: Mapping[str, CandidateRecord] = field(default_factory=lambda: MappingProxyType({}))
    selected_candidate_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.candidates, MappingProxyType):
            object.__setattr__(
                self,
                "candidates",
                MappingProxyType(dict(sorted(self.candidates.items()))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "candidates": {cid: rec.to_dict() for cid, rec in sorted(self.candidates.items())},
            "selected_candidate_id": self.selected_candidate_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CandidatesProjection:
        raw_cands = dict(data.get("candidates", {}))
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            candidates={cid: CandidateRecord.from_dict(rec) for cid, rec in raw_cands.items()},
            selected_candidate_id=(
                str(data["selected_candidate_id"])
                if data.get("selected_candidate_id") is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class BlackboardPostRecord:
    """Projected blackboard entry with full provenance (M4-T4, arch §5.1, §13.1)."""

    post_id: str
    topic: str
    body: str
    author_id: str
    author_kind: str
    at_seq: int
    timestamp: str
    tags: tuple[str, ...] = ()
    cause: str | None = None
    phase_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))

    def to_dict(self) -> dict[str, Any]:
        return {
            "post_id": self.post_id,
            "topic": self.topic,
            "body": self.body,
            "tags": list(self.tags),
            "author_id": self.author_id,
            "author_kind": self.author_kind,
            "at_seq": self.at_seq,
            "timestamp": self.timestamp,
            "cause": self.cause,
            "phase_id": self.phase_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BlackboardPostRecord:
        return cls(
            post_id=str(data["post_id"]),
            topic=str(data["topic"]),
            body=str(data["body"]),
            tags=tuple(str(t) for t in data.get("tags", ())),
            author_id=str(data["author_id"]),
            author_kind=str(data["author_kind"]),
            at_seq=int(data["at_seq"]),
            timestamp=str(data["timestamp"]),
            cause=str(data["cause"]) if data.get("cause") is not None else None,
            phase_id=str(data["phase_id"]) if data.get("phase_id") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class BlackboardClaimRecord:
    """Projected work-item claim with provenance (M4-T4)."""

    item_id: str
    claimer_id: str
    claimer_kind: str
    at_seq: int
    timestamp: str
    note: str | None = None
    cause: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "claimer_id": self.claimer_id,
            "claimer_kind": self.claimer_kind,
            "note": self.note,
            "at_seq": self.at_seq,
            "timestamp": self.timestamp,
            "cause": self.cause,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BlackboardClaimRecord:
        return cls(
            item_id=str(data["item_id"]),
            claimer_id=str(data["claimer_id"]),
            claimer_kind=str(data["claimer_kind"]),
            note=str(data["note"]) if data.get("note") is not None else None,
            at_seq=int(data["at_seq"]),
            timestamp=str(data["timestamp"]),
            cause=str(data["cause"]) if data.get("cause") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class HypothesisRecord:
    """Projected tracked hypothesis with open/dismiss/reopen provenance history (M4-T4)."""

    hypothesis_id: str
    statement: str
    status: str
    author_id: str
    author_kind: str
    evidence: tuple[str, ...] = ()
    created_at_seq: int = 0
    updated_at_seq: int = 0
    history: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", tuple(str(e) for e in self.evidence))
        object.__setattr__(
            self,
            "history",
            tuple(_freeze_mapping(item) for item in self.history),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "statement": self.statement,
            "status": self.status,
            "author_id": self.author_id,
            "author_kind": self.author_kind,
            "evidence": list(self.evidence),
            "created_at_seq": self.created_at_seq,
            "updated_at_seq": self.updated_at_seq,
            "history": [copy.deepcopy(dict(h)) for h in self.history],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HypothesisRecord:
        return cls(
            hypothesis_id=str(data["hypothesis_id"]),
            statement=str(data["statement"]),
            status=str(data["status"]),
            author_id=str(data["author_id"]),
            author_kind=str(data["author_kind"]),
            evidence=tuple(str(e) for e in data.get("evidence", ())),
            created_at_seq=int(data.get("created_at_seq", 0)),
            updated_at_seq=int(data.get("updated_at_seq", 0)),
            history=tuple(dict(h) for h in data.get("history", ())),
        )


@dataclass(frozen=True, slots=True)
class SharedStateProjection:
    """Projected blackboard posts, work-item claims, and tracked hypotheses (M4-T4)."""

    run_id: RunId
    at_seq: int = 0
    posts: tuple[BlackboardPostRecord, ...] = ()
    claims: Mapping[str, BlackboardClaimRecord] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hypotheses: Mapping[str, HypothesisRecord] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.claims, MappingProxyType):
            object.__setattr__(
                self,
                "claims",
                MappingProxyType(dict(sorted(self.claims.items()))),
            )
        if not isinstance(self.hypotheses, MappingProxyType):
            object.__setattr__(
                self,
                "hypotheses",
                MappingProxyType(dict(sorted(self.hypotheses.items()))),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "posts": [p.to_dict() for p in self.posts],
            "claims": {cid: rec.to_dict() for cid, rec in sorted(self.claims.items())},
            "hypotheses": {hid: rec.to_dict() for hid, rec in sorted(self.hypotheses.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SharedStateProjection:
        raw_posts = data.get("posts", ())
        raw_claims = dict(data.get("claims", {}))
        raw_hyps = dict(data.get("hypotheses", {}))
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            posts=tuple(BlackboardPostRecord.from_dict(p) for p in raw_posts),
            claims={cid: BlackboardClaimRecord.from_dict(rec) for cid, rec in raw_claims.items()},
            hypotheses={hid: HypothesisRecord.from_dict(rec) for hid, rec in raw_hyps.items()},
        )


@dataclass(frozen=True, slots=True)
class ControlProjection:
    """Projected objectives, configs, phases, decisions, escalations, and final report (M5)."""

    run_id: RunId
    at_seq: int = 0
    objectives: tuple[ObjectiveRevision, ...] = ()
    approved_objective_revision: int | None = None
    configs: tuple[ConfigRevision, ...] = ()
    approved_config_revision: int | None = None
    control_policy: str | None = None
    control_policy_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    phases: tuple[PhaseRecord, ...] = ()
    decisions: tuple[DecisionRecord, ...] = ()
    escalations: tuple[Mapping[str, Any], ...] = ()
    final_report: Mapping[str, Any] | None = None
    # Intake advice retrieved from the run ledger (M10-T3, `rsi.advice.recorded`).
    rsi_advice: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.rsi_advice is not None:
            object.__setattr__(self, "rsi_advice", _freeze_mapping(self.rsi_advice))
        object.__setattr__(
            self,
            "control_policy_config",
            _freeze_mapping(self.control_policy_config),
        )
        object.__setattr__(
            self,
            "escalations",
            tuple(_freeze_mapping(e) for e in self.escalations),
        )
        if self.final_report is not None:
            object.__setattr__(self, "final_report", _freeze_mapping(self.final_report))

    @property
    def latest_objective(self) -> ObjectiveRevision | None:
        return self.objectives[-1] if self.objectives else None

    @property
    def latest_config(self) -> ConfigRevision | None:
        return self.configs[-1] if self.configs else None

    @property
    def latest_decision(self) -> DecisionRecord | None:
        return self.decisions[-1] if self.decisions else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "objectives": [o.to_dict() for o in self.objectives],
            "approved_objective_revision": self.approved_objective_revision,
            "configs": [c.to_dict() for c in self.configs],
            "approved_config_revision": self.approved_config_revision,
            "control_policy": self.control_policy,
            "control_policy_config": copy.deepcopy(dict(self.control_policy_config)),
            "phases": [p.to_dict() for p in self.phases],
            "decisions": [d.to_dict() for d in self.decisions],
            "escalations": [copy.deepcopy(dict(e)) for e in self.escalations],
            "final_report": (
                copy.deepcopy(dict(self.final_report)) if self.final_report is not None else None
            ),
            "rsi_advice": (
                copy.deepcopy(dict(self.rsi_advice)) if self.rsi_advice is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ControlProjection:
        raw_report = data.get("final_report")
        raw_advice = data.get("rsi_advice")
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            objectives=tuple(ObjectiveRevision.from_dict(o) for o in data.get("objectives", ())),
            approved_objective_revision=(
                int(data["approved_objective_revision"])
                if data.get("approved_objective_revision") is not None
                else None
            ),
            configs=tuple(ConfigRevision.from_dict(c) for c in data.get("configs", ())),
            approved_config_revision=(
                int(data["approved_config_revision"])
                if data.get("approved_config_revision") is not None
                else None
            ),
            control_policy=(
                str(data["control_policy"]) if data.get("control_policy") is not None else None
            ),
            control_policy_config=dict(data.get("control_policy_config", {})),
            phases=tuple(PhaseRecord.from_dict(p) for p in data.get("phases", ())),
            decisions=tuple(DecisionRecord.from_dict(d) for d in data.get("decisions", ())),
            escalations=tuple(dict(e) for e in data.get("escalations", ())),
            final_report=dict(raw_report) if isinstance(raw_report, Mapping) else None,
            rsi_advice=dict(raw_advice) if isinstance(raw_advice, Mapping) else None,
        )


@dataclass(frozen=True, slots=True)
class EvaluationProjection:
    """Projected evaluator configurations, requests, verified results, and checkpoints."""

    run_id: RunId
    at_seq: int = 0
    evaluators: tuple[Mapping[str, Any], ...] = ()
    requests: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    results: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    latest_eval_id: str | None = None
    # Process diagnostics raised out-of-band on the trace (M9-T4, arch §12.3), oldest first.
    diagnostics: tuple[Mapping[str, Any], ...] = ()
    # Mid-run deterministic checkpoints isolated from decision evidence & latest_eval_id.
    checkpoints: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    pending_checkpoints: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    latest_checkpoint_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "evaluators", tuple(_freeze_mapping(e) for e in self.evaluators))
        object.__setattr__(self, "diagnostics", tuple(_freeze_mapping(d) for d in self.diagnostics))
        if not isinstance(self.requests, MappingProxyType):
            object.__setattr__(
                self,
                "requests",
                MappingProxyType(
                    {str(k): _freeze_mapping(v) for k, v in sorted(self.requests.items())}
                ),
            )
        if not isinstance(self.results, MappingProxyType):
            object.__setattr__(
                self,
                "results",
                MappingProxyType(
                    {str(k): _freeze_mapping(v) for k, v in sorted(self.results.items())}
                ),
            )
        if not isinstance(self.checkpoints, MappingProxyType):
            object.__setattr__(
                self,
                "checkpoints",
                MappingProxyType(
                    {str(k): _freeze_mapping(v) for k, v in sorted(self.checkpoints.items())}
                ),
            )
        if not isinstance(self.pending_checkpoints, MappingProxyType):
            object.__setattr__(
                self,
                "pending_checkpoints",
                MappingProxyType(
                    {
                        str(k): _freeze_mapping(v)
                        for k, v in sorted(self.pending_checkpoints.items())
                    }
                ),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "evaluators": [copy.deepcopy(dict(e)) for e in self.evaluators],
            "requests": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.requests.items())},
            "results": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.results.items())},
            "latest_eval_id": self.latest_eval_id,
            "diagnostics": [copy.deepcopy(dict(d)) for d in self.diagnostics],
            "checkpoints": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.checkpoints.items())},
            "pending_checkpoints": {
                k: copy.deepcopy(dict(v)) for k, v in sorted(self.pending_checkpoints.items())
            },
            "latest_checkpoint_id": self.latest_checkpoint_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvaluationProjection:
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            evaluators=tuple(dict(e) for e in data.get("evaluators", ())),
            requests={str(k): dict(v) for k, v in dict(data.get("requests", {})).items()},
            results={str(k): dict(v) for k, v in dict(data.get("results", {})).items()},
            latest_eval_id=(
                str(data["latest_eval_id"]) if data.get("latest_eval_id") is not None else None
            ),
            diagnostics=tuple(dict(d) for d in data.get("diagnostics", ())),
            checkpoints={str(k): dict(v) for k, v in dict(data.get("checkpoints", {})).items()},
            pending_checkpoints={
                str(k): dict(v) for k, v in dict(data.get("pending_checkpoints", {})).items()
            },
            latest_checkpoint_id=(
                str(data["latest_checkpoint_id"])
                if data.get("latest_checkpoint_id") is not None
                else None
            ),
        )


def _freeze_keyed(data: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Mapping[str, Any]]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType({str(k): _freeze_mapping(v) for k, v in sorted(data.items())})


@dataclass(frozen=True, slots=True)
class HealthProjection:
    """Preflight checks/verdicts per pairing and runtime agent health (M6-T2/T3, ADR 0010)."""

    run_id: RunId
    at_seq: int = 0
    requests: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    results: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    latest_by_pairing: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    agents: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    limits: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "limits", _freeze_keyed(self.limits))
        object.__setattr__(self, "requests", _freeze_keyed(self.requests))
        object.__setattr__(self, "results", _freeze_keyed(self.results))
        object.__setattr__(self, "agents", _freeze_keyed(self.agents))
        if not isinstance(self.latest_by_pairing, MappingProxyType):
            object.__setattr__(
                self,
                "latest_by_pairing",
                MappingProxyType(
                    {str(k): str(v) for k, v in sorted(self.latest_by_pairing.items())}
                ),
            )

    def latest_for_pairing(self, key: str) -> Mapping[str, Any] | None:
        check_id = self.latest_by_pairing.get(key)
        return self.results.get(check_id) if check_id is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "requests": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.requests.items())},
            "results": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.results.items())},
            "latest_by_pairing": dict(sorted(self.latest_by_pairing.items())),
            "agents": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.agents.items())},
            "limits": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.limits.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HealthProjection:
        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            requests={str(k): dict(v) for k, v in dict(data.get("requests", {})).items()},
            results={str(k): dict(v) for k, v in dict(data.get("results", {})).items()},
            latest_by_pairing={
                str(k): str(v) for k, v in dict(data.get("latest_by_pairing", {})).items()
            },
            agents={str(k): dict(v) for k, v in dict(data.get("agents", {})).items()},
            limits={str(k): dict(v) for k, v in dict(data.get("limits", {})).items()},
        )


# Tree-op statuses recorded in WorkspaceProjection.ops (M7-T3, ADR 0015).
TREE_OP_REQUESTED = "requested"
TREE_OP_DONE = "done"
TREE_OP_CONFLICT = "conflict"
TREE_OP_FAILED = "failed"


@dataclass(frozen=True, slots=True)
class WorkspaceProjection:
    """The run's git forest as folded from `workspace.*` / `tree.*` events (M7-T3, §10.5.1).

    `trees[id]["history"]` lists every commit the tree's head took, with the op and seq that
    moved it, so the forest can be reconstructed at any sequence number from the log alone.
    """

    run_id: RunId
    at_seq: int = 0
    base_sha: str | None = None
    backend: str | None = None
    source: str | None = None
    run_dir: str | None = None
    trees: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    views: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    ops: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    merges: tuple[Mapping[str, Any], ...] = ()
    promotions: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    bundles: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "trees", _freeze_keyed(self.trees))
        object.__setattr__(self, "views", _freeze_keyed(self.views))
        object.__setattr__(self, "ops", _freeze_keyed(self.ops))
        object.__setattr__(self, "promotions", _freeze_keyed(self.promotions))
        object.__setattr__(self, "merges", tuple(_freeze_mapping(m) for m in self.merges))
        object.__setattr__(self, "bundles", tuple(_freeze_mapping(b) for b in self.bundles))

    @property
    def initialized(self) -> bool:
        return self.base_sha is not None

    def heads(self) -> dict[str, str]:
        """Current head commit per tree."""
        return {tid: str(t["head"]) for tid, t in self.trees.items()}

    def pending_ops(self) -> list[str]:
        return sorted(k for k, v in self.ops.items() if v.get("status") == TREE_OP_REQUESTED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "base_sha": self.base_sha,
            "backend": self.backend,
            "source": self.source,
            "run_dir": self.run_dir,
            "trees": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.trees.items())},
            "views": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.views.items())},
            "ops": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.ops.items())},
            "merges": [copy.deepcopy(dict(m)) for m in self.merges],
            "promotions": {k: copy.deepcopy(dict(v)) for k, v in sorted(self.promotions.items())},
            "bundles": [copy.deepcopy(dict(b)) for b in self.bundles],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkspaceProjection:
        def _opt(key: str) -> str | None:
            value = data.get(key)
            return str(value) if value is not None else None

        return cls(
            run_id=RunId(str(data["run_id"])),
            at_seq=int(data.get("at_seq", 0)),
            base_sha=_opt("base_sha"),
            backend=_opt("backend"),
            source=_opt("source"),
            run_dir=_opt("run_dir"),
            trees={str(k): dict(v) for k, v in dict(data.get("trees", {})).items()},
            views={str(k): dict(v) for k, v in dict(data.get("views", {})).items()},
            ops={str(k): dict(v) for k, v in dict(data.get("ops", {})).items()},
            merges=tuple(dict(m) for m in data.get("merges", ())),
            promotions={str(k): dict(v) for k, v in dict(data.get("promotions", {})).items()},
            bundles=tuple(dict(b) for b in data.get("bundles", ())),
        )


@dataclass(frozen=True, slots=True)
class RunProjectionSet:
    """Coherent bundle of all rebuildable projections at a single sequence number."""

    run_id: RunId
    at_seq: int
    run_state: RunStateProjection
    roster: RosterProjection
    topology: TopologyProjection
    budget: BudgetProjection
    candidates: CandidatesProjection
    shared_state: SharedStateProjection
    control: ControlProjection = field(init=False)
    evaluation: EvaluationProjection = field(init=False)
    health: HealthProjection = field(init=False)
    workspace: WorkspaceProjection = field(init=False)

    def __init__(
        self,
        run_id: RunId,
        at_seq: int,
        run_state: RunStateProjection,
        roster: RosterProjection,
        topology: TopologyProjection,
        budget: BudgetProjection,
        candidates: CandidatesProjection,
        shared_state: SharedStateProjection,
        control: ControlProjection | None = None,
        evaluation: EvaluationProjection | None = None,
        health: HealthProjection | None = None,
        workspace: WorkspaceProjection | None = None,
    ) -> None:
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "at_seq", at_seq)
        object.__setattr__(self, "run_state", run_state)
        object.__setattr__(self, "roster", roster)
        object.__setattr__(self, "topology", topology)
        object.__setattr__(self, "budget", budget)
        object.__setattr__(self, "candidates", candidates)
        object.__setattr__(self, "shared_state", shared_state)
        object.__setattr__(
            self,
            "control",
            control if control is not None else ControlProjection(run_id=run_id, at_seq=at_seq),
        )
        object.__setattr__(
            self,
            "evaluation",
            evaluation
            if evaluation is not None
            else EvaluationProjection(run_id=run_id, at_seq=at_seq),
        )
        object.__setattr__(
            self,
            "health",
            health if health is not None else HealthProjection(run_id=run_id, at_seq=at_seq),
        )
        object.__setattr__(
            self,
            "workspace",
            workspace
            if workspace is not None
            else WorkspaceProjection(run_id=run_id, at_seq=at_seq),
        )

    def as_projection_map(self) -> dict[str, dict[str, Any]]:
        """Serialize as named projection dicts suitable for StoragePort persistence."""
        return {
            PROJECTION_RUN_STATE: self.run_state.to_dict(),
            PROJECTION_ROSTER: self.roster.to_dict(),
            PROJECTION_TOPOLOGY: self.topology.to_dict(),
            PROJECTION_BUDGET: self.budget.to_dict(),
            PROJECTION_CANDIDATES: self.candidates.to_dict(),
            PROJECTION_SHARED_STATE: self.shared_state.to_dict(),
            PROJECTION_CONTROL: self.control.to_dict(),
            PROJECTION_EVALUATION: self.evaluation.to_dict(),
            PROJECTION_HEALTH: self.health.to_dict(),
            PROJECTION_WORKSPACE: self.workspace.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "at_seq": self.at_seq,
            "projections": self.as_projection_map(),
        }

    @classmethod
    def from_projection_map(
        cls,
        run_id: RunId,
        data: Mapping[str, Mapping[str, Any]],
    ) -> RunProjectionSet:
        run_state = RunStateProjection.from_dict(data[PROJECTION_RUN_STATE])
        roster = RosterProjection.from_dict(data[PROJECTION_ROSTER])
        topology = TopologyProjection.from_dict(data[PROJECTION_TOPOLOGY])
        budget = BudgetProjection.from_dict(data[PROJECTION_BUDGET])
        candidates = CandidatesProjection.from_dict(data[PROJECTION_CANDIDATES])
        raw_shared = data.get(PROJECTION_SHARED_STATE)
        shared_state = (
            SharedStateProjection.from_dict(raw_shared)
            if raw_shared is not None
            else SharedStateProjection(run_id=run_id, at_seq=run_state.at_seq)
        )
        raw_control = data.get(PROJECTION_CONTROL)
        control = (
            ControlProjection.from_dict(raw_control)
            if raw_control is not None
            else ControlProjection(run_id=run_id, at_seq=run_state.at_seq)
        )
        raw_eval = data.get(PROJECTION_EVALUATION)
        evaluation = (
            EvaluationProjection.from_dict(raw_eval)
            if raw_eval is not None
            else EvaluationProjection(run_id=run_id, at_seq=run_state.at_seq)
        )
        raw_health = data.get(PROJECTION_HEALTH)
        health = (
            HealthProjection.from_dict(raw_health)
            if raw_health is not None
            else HealthProjection(run_id=run_id, at_seq=run_state.at_seq)
        )
        raw_workspace = data.get(PROJECTION_WORKSPACE)
        workspace = (
            WorkspaceProjection.from_dict(raw_workspace)
            if raw_workspace is not None
            else WorkspaceProjection(run_id=run_id, at_seq=run_state.at_seq)
        )
        seqs = {
            workspace.at_seq,
            run_state.at_seq,
            roster.at_seq,
            topology.at_seq,
            budget.at_seq,
            candidates.at_seq,
            shared_state.at_seq,
            control.at_seq,
            evaluation.at_seq,
            health.at_seq,
        }
        if len(seqs) != 1:
            msg = f"Inconsistent projection at_seq values for run '{run_id}': {sorted(seqs)}"
            raise ValueError(msg)
        return cls(
            run_id=run_id,
            at_seq=run_state.at_seq,
            run_state=run_state,
            roster=roster,
            topology=topology,
            budget=budget,
            candidates=candidates,
            shared_state=shared_state,
            control=control,
            evaluation=evaluation,
            health=health,
            workspace=workspace,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunProjectionSet:
        run_id = RunId(str(data["run_id"]))
        return cls.from_projection_map(run_id, data["projections"])


__all__ = [
    "ALL_PROJECTION_NAMES",
    "DEFAULT_REVISIONS",
    "PROJECTION_BUDGET",
    "PROJECTION_CANDIDATES",
    "PROJECTION_CONTROL",
    "PROJECTION_EVALUATION",
    "PROJECTION_HEALTH",
    "PROJECTION_ROSTER",
    "PROJECTION_RUN_STATE",
    "PROJECTION_SHARED_STATE",
    "PROJECTION_TOPOLOGY",
    "PROJECTION_WORKSPACE",
    "TREE_OP_CONFLICT",
    "TREE_OP_DONE",
    "TREE_OP_FAILED",
    "TREE_OP_REQUESTED",
    "AgentRecord",
    "AgentSettingsComparison",
    "AgentUsageRecord",
    "BlackboardClaimRecord",
    "BlackboardPostRecord",
    "BudgetProjection",
    "CandidateRecord",
    "CandidatesProjection",
    "ControlProjection",
    "EvaluationProjection",
    "HealthProjection",
    "HypothesisRecord",
    "RosterProjection",
    "RunProjectionSet",
    "RunStateProjection",
    "SharedStateProjection",
    "TopologyProjection",
    "WorkspaceProjection",
    "compare_agent_settings",
]
