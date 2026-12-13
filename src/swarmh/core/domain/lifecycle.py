"""Pure domain models for the run lifecycle state machine and control records (M5-T1, M5-T6)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.errors import InvalidRunTransitionError


def _freeze_mapping(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


class RunLifecycleState(StrEnum):
    """Run lifecycle states from arch_summary.md §7."""

    UNINITIALIZED = "uninitialized"
    DRAFT = "draft"
    INTAKE = "intake"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    EVALUATING = "evaluating"
    DECIDING = "deciding"
    PAUSED = "paused"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    TERMINATED = "terminated"


ACTIVE_RUN_STATES: frozenset[RunLifecycleState] = frozenset(
    {
        RunLifecycleState.DRAFT,
        RunLifecycleState.INTAKE,
        RunLifecycleState.AWAITING_APPROVAL,
        RunLifecycleState.RUNNING,
        RunLifecycleState.EVALUATING,
        RunLifecycleState.DECIDING,
        RunLifecycleState.PAUSED,
    }
)

TERMINAL_RUN_STATES: frozenset[RunLifecycleState] = frozenset(
    {
        RunLifecycleState.COMPLETED,
        RunLifecycleState.TERMINATED,
    }
)

ALLOWED_RUN_TRANSITIONS: Mapping[RunLifecycleState, frozenset[RunLifecycleState]] = (
    MappingProxyType(
        {
            RunLifecycleState.UNINITIALIZED: frozenset({RunLifecycleState.DRAFT}),
            RunLifecycleState.DRAFT: frozenset(
                {
                    RunLifecycleState.INTAKE,
                    RunLifecycleState.AWAITING_APPROVAL,
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.INTAKE: frozenset(
                {
                    RunLifecycleState.AWAITING_APPROVAL,
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.PAUSED,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.AWAITING_APPROVAL: frozenset(
                {
                    RunLifecycleState.INTAKE,
                    RunLifecycleState.AWAITING_APPROVAL,
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.PAUSED,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.RUNNING: frozenset(
                {
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.EVALUATING,
                    RunLifecycleState.DECIDING,
                    RunLifecycleState.PAUSED,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.EVALUATING: frozenset(
                {
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.DECIDING,
                    RunLifecycleState.PAUSED,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.DECIDING: frozenset(
                {
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.EVALUATING,
                    RunLifecycleState.PAUSED,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.PAUSED: frozenset(
                {
                    RunLifecycleState.INTAKE,
                    RunLifecycleState.AWAITING_APPROVAL,
                    RunLifecycleState.RUNNING,
                    RunLifecycleState.FINALIZING,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.FINALIZING: frozenset(
                {
                    RunLifecycleState.COMPLETED,
                    RunLifecycleState.TERMINATED,
                }
            ),
            RunLifecycleState.COMPLETED: frozenset({RunLifecycleState.TERMINATED}),
            RunLifecycleState.TERMINATED: frozenset(),
        }
    )
)


def parse_run_state(raw: str) -> RunLifecycleState:
    """Parse a persisted run status string into a typed RunLifecycleState."""
    if raw == "created":
        return RunLifecycleState.DRAFT
    return RunLifecycleState(raw)


def can_run_transition(
    current: RunLifecycleState,
    target: RunLifecycleState,
) -> bool:
    """Return True iff `current -> target` is a valid run lifecycle transition."""
    return target in ALLOWED_RUN_TRANSITIONS[current]


def validate_run_transition(
    run_id: str,
    current: RunLifecycleState,
    target: RunLifecycleState,
) -> None:
    """Raise InvalidRunTransitionError if `current -> target` violates the run state machine."""
    if not can_run_transition(current, target):
        raise InvalidRunTransitionError(run_id, current.value, target.value)


@dataclass(frozen=True, slots=True)
class IntakeConfig:
    """Bounded intake configuration spawned after `run.create(aim)` (arch_summary.md §7.1)."""

    topology: str = "star"
    hub_id: str = "user"
    intake_agents: tuple[Mapping[str, Any], ...] = (
        MappingProxyType(
            {
                "agent_id": "intake-1",
                "harness": "fake",
                "model": "fake-intake-1",
                "role": "intake",
            }
        ),
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "intake_agents",
            tuple(_freeze_mapping(agent) for agent in self.intake_agents),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "topology": self.topology,
            "hub_id": self.hub_id,
            "intake_agents": [copy.deepcopy(dict(a)) for a in self.intake_agents],
        }


@dataclass(frozen=True, slots=True)
class ObjectiveRevision:
    """Versioned objective record with full provenance and approval state (arch §7.1, §11.1)."""

    revision: int
    statement: str
    constraints: tuple[str, ...] = ()
    success_criteria: tuple[str, ...] = ()
    termination_conditions: tuple[str, ...] = ()
    author_id: str = ""
    author_kind: str = ""
    at_seq: int = 0
    approved: bool = False
    approved_by: str | None = None
    approved_at_seq: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "constraints", tuple(str(c) for c in self.constraints))
        object.__setattr__(self, "success_criteria", tuple(str(s) for s in self.success_criteria))
        object.__setattr__(
            self,
            "termination_conditions",
            tuple(str(t) for t in self.termination_conditions),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "statement": self.statement,
            "constraints": list(self.constraints),
            "success_criteria": list(self.success_criteria),
            "termination_conditions": list(self.termination_conditions),
            "author_id": self.author_id,
            "author_kind": self.author_kind,
            "at_seq": self.at_seq,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at_seq": self.approved_at_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ObjectiveRevision:
        return cls(
            revision=int(data["revision"]),
            statement=str(data["statement"]),
            constraints=tuple(str(c) for c in data.get("constraints", ())),
            success_criteria=tuple(str(s) for s in data.get("success_criteria", ())),
            termination_conditions=tuple(str(t) for t in data.get("termination_conditions", ())),
            author_id=str(data.get("author_id", "")),
            author_kind=str(data.get("author_kind", "")),
            at_seq=int(data.get("at_seq", 0)),
            approved=bool(data.get("approved", False)),
            approved_by=str(data["approved_by"]) if data.get("approved_by") is not None else None,
            approved_at_seq=(
                int(data["approved_at_seq"]) if data.get("approved_at_seq") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ConfigRevision:
    """Versioned swarm configuration record (arch §7.1, §11.1)."""

    revision: int
    topology: str
    interaction: str
    decision: str
    agents: tuple[Mapping[str, Any], ...] = ()
    control_policy: str | None = None
    evaluators: tuple[Mapping[str, Any], ...] = ()
    topology_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    interaction_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    decision_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    control_policy_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    author_id: str = ""
    author_kind: str = ""
    at_seq: int = 0
    approved: bool = False
    approved_by: str | None = None
    approved_at_seq: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", tuple(_freeze_mapping(a) for a in self.agents))
        object.__setattr__(self, "evaluators", tuple(_freeze_mapping(e) for e in self.evaluators))
        object.__setattr__(self, "topology_config", _freeze_mapping(self.topology_config))
        object.__setattr__(self, "interaction_config", _freeze_mapping(self.interaction_config))
        object.__setattr__(self, "decision_config", _freeze_mapping(self.decision_config))
        object.__setattr__(
            self, "control_policy_config", _freeze_mapping(self.control_policy_config)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "topology": self.topology,
            "interaction": self.interaction,
            "decision": self.decision,
            "agents": [copy.deepcopy(dict(a)) for a in self.agents],
            "control_policy": self.control_policy,
            "evaluators": [copy.deepcopy(dict(e)) for e in self.evaluators],
            "topology_config": copy.deepcopy(dict(self.topology_config)),
            "interaction_config": copy.deepcopy(dict(self.interaction_config)),
            "decision_config": copy.deepcopy(dict(self.decision_config)),
            "control_policy_config": copy.deepcopy(dict(self.control_policy_config)),
            "author_id": self.author_id,
            "author_kind": self.author_kind,
            "at_seq": self.at_seq,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "approved_at_seq": self.approved_at_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConfigRevision:
        return cls(
            revision=int(data["revision"]),
            topology=str(data["topology"]),
            interaction=str(data["interaction"]),
            decision=str(data["decision"]),
            agents=tuple(dict(a) for a in data.get("agents", ())),
            control_policy=(
                str(data["control_policy"]) if data.get("control_policy") is not None else None
            ),
            evaluators=tuple(dict(e) for e in data.get("evaluators", ())),
            topology_config=dict(data.get("topology_config", {})),
            interaction_config=dict(data.get("interaction_config", {})),
            decision_config=dict(data.get("decision_config", {})),
            control_policy_config=dict(data.get("control_policy_config", {})),
            author_id=str(data.get("author_id", "")),
            author_kind=str(data.get("author_kind", "")),
            at_seq=int(data.get("at_seq", 0)),
            approved=bool(data.get("approved", False)),
            approved_by=str(data["approved_by"]) if data.get("approved_by") is not None else None,
            approved_at_seq=(
                int(data["approved_at_seq"]) if data.get("approved_at_seq") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class PhaseRecord:
    """Recorded execution phase tuple `(topology, interaction, decision)` (arch §7.2)."""

    phase_id: str
    index: int
    topology: str | None = None
    interaction: str | None = None
    decision: str | None = None
    started_at_seq: int = 0
    ended_at_seq: int | None = None
    trigger: str | None = None
    exit_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "index": self.index,
            "topology": self.topology,
            "interaction": self.interaction,
            "decision": self.decision,
            "started_at_seq": self.started_at_seq,
            "ended_at_seq": self.ended_at_seq,
            "trigger": self.trigger,
            "exit_reason": self.exit_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PhaseRecord:
        return cls(
            phase_id=str(data["phase_id"]),
            index=int(data["index"]),
            topology=str(data["topology"]) if data.get("topology") is not None else None,
            interaction=(str(data["interaction"]) if data.get("interaction") is not None else None),
            decision=str(data["decision"]) if data.get("decision") is not None else None,
            started_at_seq=int(data.get("started_at_seq", 0)),
            ended_at_seq=(
                int(data["ended_at_seq"]) if data.get("ended_at_seq") is not None else None
            ),
            trigger=str(data["trigger"]) if data.get("trigger") is not None else None,
            exit_reason=(str(data["exit_reason"]) if data.get("exit_reason") is not None else None),
        )


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """Recorded decision outcome folded into ControlProjection (arch §11.2)."""

    protocol: str
    accepted: bool
    selected_candidate_id: str | None = None
    preserved_candidate_ids: tuple[str, ...] = ()
    rationale: str = ""
    verified_by_eval_id: str | None = None
    at_seq: int = 0
    phase_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "preserved_candidate_ids",
            tuple(str(c) for c in self.preserved_candidate_ids),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "accepted": self.accepted,
            "selected_candidate_id": self.selected_candidate_id,
            "preserved_candidate_ids": list(self.preserved_candidate_ids),
            "rationale": self.rationale,
            "verified_by_eval_id": self.verified_by_eval_id,
            "at_seq": self.at_seq,
            "phase_id": self.phase_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionRecord:
        return cls(
            protocol=str(data["protocol"]),
            accepted=bool(data["accepted"]),
            selected_candidate_id=(
                str(data["selected_candidate_id"])
                if data.get("selected_candidate_id") is not None
                else None
            ),
            preserved_candidate_ids=tuple(str(c) for c in data.get("preserved_candidate_ids", ())),
            rationale=str(data.get("rationale", "")),
            verified_by_eval_id=(
                str(data["verified_by_eval_id"])
                if data.get("verified_by_eval_id") is not None
                else None
            ),
            at_seq=int(data.get("at_seq", 0)),
            phase_id=str(data["phase_id"]) if data.get("phase_id") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class FinalRunReport:
    """Final run record produced upon termination (M5-T6, arch §7, §11.1)."""

    run_id: str
    outcome: str
    reason: str | None = None
    selected_candidate_id: str | None = None
    aim: str | None = None
    objective_revision: int | None = None
    config_revision: int | None = None
    phases: tuple[Mapping[str, Any], ...] = ()
    decisions: tuple[Mapping[str, Any], ...] = ()
    evaluation_ids: tuple[str, ...] = ()
    budget_summary: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    roster_summary: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    unresolved_teardown: tuple[str, ...] = ()
    terminated_at: str = ""
    at_seq: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "phases", tuple(_freeze_mapping(p) for p in self.phases))
        object.__setattr__(self, "decisions", tuple(_freeze_mapping(d) for d in self.decisions))
        object.__setattr__(self, "evaluation_ids", tuple(str(e) for e in self.evaluation_ids))
        object.__setattr__(self, "budget_summary", _freeze_mapping(self.budget_summary))
        object.__setattr__(self, "roster_summary", _freeze_mapping(self.roster_summary))
        object.__setattr__(
            self,
            "unresolved_teardown",
            tuple(str(u) for u in self.unresolved_teardown),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "selected_candidate_id": self.selected_candidate_id,
            "aim": self.aim,
            "objective_revision": self.objective_revision,
            "config_revision": self.config_revision,
            "phases": [copy.deepcopy(dict(p)) for p in self.phases],
            "decisions": [copy.deepcopy(dict(d)) for d in self.decisions],
            "evaluation_ids": list(self.evaluation_ids),
            "budget_summary": copy.deepcopy(dict(self.budget_summary)),
            "roster_summary": copy.deepcopy(dict(self.roster_summary)),
            "unresolved_teardown": list(self.unresolved_teardown),
            "terminated_at": self.terminated_at,
            "at_seq": self.at_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FinalRunReport:
        return cls(
            run_id=str(data["run_id"]),
            outcome=str(data["outcome"]),
            reason=str(data["reason"]) if data.get("reason") is not None else None,
            selected_candidate_id=(
                str(data["selected_candidate_id"])
                if data.get("selected_candidate_id") is not None
                else None
            ),
            aim=str(data["aim"]) if data.get("aim") is not None else None,
            objective_revision=(
                int(data["objective_revision"])
                if data.get("objective_revision") is not None
                else None
            ),
            config_revision=(
                int(data["config_revision"]) if data.get("config_revision") is not None else None
            ),
            phases=tuple(dict(p) for p in data.get("phases", ())),
            decisions=tuple(dict(d) for d in data.get("decisions", ())),
            evaluation_ids=tuple(str(e) for e in data.get("evaluation_ids", ())),
            budget_summary=dict(data.get("budget_summary", {})),
            roster_summary=dict(data.get("roster_summary", {})),
            unresolved_teardown=tuple(str(u) for u in data.get("unresolved_teardown", ())),
            terminated_at=str(data.get("terminated_at", "")),
            at_seq=int(data.get("at_seq", 0)),
        )


__all__ = [
    "ACTIVE_RUN_STATES",
    "ALLOWED_RUN_TRANSITIONS",
    "TERMINAL_RUN_STATES",
    "ConfigRevision",
    "DecisionRecord",
    "FinalRunReport",
    "IntakeConfig",
    "ObjectiveRevision",
    "PhaseRecord",
    "RunLifecycleState",
    "can_run_transition",
    "parse_run_state",
    "validate_run_transition",
]
