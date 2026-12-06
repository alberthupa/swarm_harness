"""Bus-guarded in-memory kernel state projection updated exclusively from events (M1-T4)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain.actor import ActorKind
from swarm_harness.core.domain.authority import ApprovalMode
from swarm_harness.core.domain.errors import BusOnlyMutationError
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import CommandId, PhaseId, RunId
from swarm_harness.core.domain.registry import PermissionRule
from swarm_harness.core.kernel.authority import InMemoryAuthorityStateView
from swarm_harness.core.kernel.eventlog import _BusWriteToken


@dataclass(slots=True)
class _RunProjection:
    run_id: RunId
    approval_mode: ApprovalMode = ApprovalMode.SUPERVISED
    locks: set[str] = field(default_factory=set)
    revisions: dict[str, int] = field(
        default_factory=lambda: {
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
    current_phase_id: PhaseId | None = None
    topology_graph: str | None = None
    interaction_protocol: str | None = None
    aim: str | None = None
    pending_approvals: dict[CommandId, dict[str, Any]] = field(default_factory=dict)
    actor_permission_overrides: dict[tuple[ActorKind, str], PermissionRule] = field(
        default_factory=dict
    )
    operator_denied_primitives: set[str] = field(default_factory=set)
    last_seq: int = 0
    applied_count: int = 0
    rejected_count: int = 0


class KernelStateStore:
    """In-memory run projection store; all mutations require the owning CommandBus write token."""

    def __init__(self, *, owner_token: object) -> None:
        if not isinstance(owner_token, _BusWriteToken):
            msg = "KernelStateStore must be constructed with a CommandBus write token"
            raise BusOnlyMutationError(msg)
        self._owner_token: _BusWriteToken = owner_token
        self._runs: dict[RunId, _RunProjection] = {}

    def _require_token(self, token: object) -> None:
        if token is not self._owner_token:
            msg = "Direct state mutation outside CommandBus is forbidden"
            raise BusOnlyMutationError(msg)

    def _get_or_init(self, run_id: RunId) -> _RunProjection:
        proj = self._runs.get(run_id)
        if proj is None:
            proj = _RunProjection(run_id=run_id)
            self._runs[run_id] = proj
        return proj

    def _apply_event_with_token(self, token: object, event: Event) -> None:
        """Fold one committed event into the in-memory run projection."""
        self._require_token(token)
        proj = self._get_or_init(event.run_id)
        proj.last_seq = event.seq
        if event.phase_id is not None:
            proj.current_phase_id = event.phase_id

        etype = event.type
        payload = event.payload

        if etype == "run.created":
            proj.aim = str(payload["aim"])
            proj.approval_mode = ApprovalMode(
                str(payload.get("approval_mode", ApprovalMode.SUPERVISED.value))
            )
            proj.revisions["run"] = proj.revisions.get("run", 0) + 1
            proj.applied_count += 1
        elif etype == "topology.reconfigured":
            proj.topology_graph = str(payload["graph"])
            proj.revisions["topology"] = proj.revisions.get("topology", 0) + 1
            proj.revisions["config"] = proj.revisions.get("config", 0) + 1
            proj.applied_count += 1
        elif etype == "interaction.switched":
            proj.interaction_protocol = str(payload["protocol"])
            proj.revisions["interaction"] = proj.revisions.get("interaction", 0) + 1
            proj.revisions["phase"] = proj.revisions.get("phase", 0) + 1
            proj.applied_count += 1
        elif etype == "lock.updated":
            dim = str(payload["dimension"])
            if bool(payload["locked"]):
                proj.locks.add(dim)
            else:
                proj.locks.discard(dim)
            proj.revisions["config"] = proj.revisions.get("config", 0) + 1
            proj.applied_count += 1
        elif etype == "primitive.pending_approval":
            cmd_id = CommandId(str(payload["command_id"]))
            proj.pending_approvals[cmd_id] = copy.deepcopy(dict(payload))
        elif etype == "primitive.rejected":
            proj.rejected_count += 1
        elif etype in {"approval.granted", "approval.denied"}:
            cmd_id = CommandId(str(payload["command_id"]))
            proj.pending_approvals.pop(cmd_id, None)
            proj.applied_count += 1
        else:
            proj.applied_count += 1

    def authority_view(self, run_id: RunId) -> InMemoryAuthorityStateView:
        """Return an immutable AuthorityStateView for the given run."""
        proj = self._runs.get(run_id)
        if proj is None:
            return InMemoryAuthorityStateView()
        return InMemoryAuthorityStateView(
            approval_mode=proj.approval_mode,
            locks=frozenset(proj.locks),
            revisions=dict(proj.revisions),
            actor_permission_overrides=dict(proj.actor_permission_overrides),
            operator_denied_primitives=frozenset(proj.operator_denied_primitives),
        )

    def revisions(self, run_id: RunId) -> Mapping[str, int]:
        proj = self._runs.get(run_id)
        if proj is None:
            return MappingProxyType({})
        return MappingProxyType(dict(proj.revisions))

    def current_phase_id(self, run_id: RunId) -> PhaseId | None:
        proj = self._runs.get(run_id)
        return proj.current_phase_id if proj is not None else None

    def snapshot(self, run_id: RunId) -> Mapping[str, Any]:
        """Return a deep-copied read-only snapshot of run state."""
        proj = self._runs.get(run_id)
        if proj is None:
            return MappingProxyType(
                {
                    "run_id": str(run_id),
                    "approval_mode": ApprovalMode.SUPERVISED.value,
                    "locks": (),
                    "revisions": {},
                    "current_phase_id": None,
                    "topology_graph": None,
                    "interaction_protocol": None,
                    "aim": None,
                    "pending_approvals": {},
                    "last_seq": 0,
                    "applied_count": 0,
                    "rejected_count": 0,
                }
            )
        return MappingProxyType(
            {
                "run_id": str(proj.run_id),
                "approval_mode": proj.approval_mode.value,
                "locks": tuple(sorted(proj.locks)),
                "revisions": dict(proj.revisions),
                "current_phase_id": str(proj.current_phase_id) if proj.current_phase_id else None,
                "topology_graph": proj.topology_graph,
                "interaction_protocol": proj.interaction_protocol,
                "aim": proj.aim,
                "pending_approvals": copy.deepcopy(
                    {str(k): v for k, v in proj.pending_approvals.items()}
                ),
                "last_seq": proj.last_seq,
                "applied_count": proj.applied_count,
                "rejected_count": proj.rejected_count,
            }
        )


__all__ = ["KernelStateStore"]
