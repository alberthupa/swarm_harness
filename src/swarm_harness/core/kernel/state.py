"""Bus-guarded in-memory kernel state projection updated exclusively from events (M1-T4, M2-T3)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain.actor import ActorKind
from swarm_harness.core.domain.authority import ApprovalMode
from swarm_harness.core.domain.errors import BusOnlyMutationError
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import PhaseId, RunId
from swarm_harness.core.domain.projections import RunProjectionSet
from swarm_harness.core.domain.registry import PermissionRule
from swarm_harness.core.kernel.authority import InMemoryAuthorityStateView
from swarm_harness.core.kernel.eventlog import _BusWriteToken
from swarm_harness.core.kernel.projections import (
    apply_event_to_projections,
    initial_projections,
)


@dataclass(slots=True)
class _RunEntry:
    projections: RunProjectionSet


def _decode_permission_overrides(
    raw: Mapping[str, str],
) -> dict[tuple[ActorKind, str], PermissionRule]:
    """Decode projection overrides keyed `actor_kind:primitive` (set by `approval.configure`)."""
    decoded: dict[tuple[ActorKind, str], PermissionRule] = {}
    for key, rule in raw.items():
        kind, _, primitive = key.partition(":")
        decoded[(ActorKind(kind), primitive)] = PermissionRule(rule)
    return decoded


class KernelStateStore:
    """In-memory run projection store; all mutations require the owning CommandBus write token."""

    def __init__(self, *, owner_token: object) -> None:
        if not isinstance(owner_token, _BusWriteToken):
            msg = "KernelStateStore must be constructed with a CommandBus write token"
            raise BusOnlyMutationError(msg)
        self._owner_token: _BusWriteToken = owner_token
        self._runs: dict[RunId, _RunEntry] = {}

    def _require_token(self, token: object) -> None:
        if token is not self._owner_token:
            msg = "Direct state mutation outside CommandBus is forbidden"
            raise BusOnlyMutationError(msg)

    def _get_or_init(self, run_id: RunId) -> _RunEntry:
        entry = self._runs.get(run_id)
        if entry is None:
            entry = _RunEntry(projections=initial_projections(run_id))
            self._runs[run_id] = entry
        return entry

    def _apply_event_with_token(self, token: object, event: Event) -> None:
        """Fold one committed event into the in-memory run projections."""
        self._require_token(token)
        entry = self._get_or_init(event.run_id)
        entry.projections = apply_event_to_projections(entry.projections, event)

    def _set_projections_with_token(self, token: object, projections: RunProjectionSet) -> None:
        """Replace cached projections for a run during atomic commit or startup hydration."""
        self._require_token(token)
        entry = self._get_or_init(projections.run_id)
        entry.projections = projections

    def projections(self, run_id: RunId) -> RunProjectionSet:
        """Return the immutable RunProjectionSet (all 5 rebuildable projections) for `run_id`."""
        entry = self._runs.get(run_id)
        if entry is None:
            return initial_projections(run_id)
        return entry.projections

    def authority_view(self, run_id: RunId) -> InMemoryAuthorityStateView:
        """Return an immutable AuthorityStateView for the given run."""
        entry = self._runs.get(run_id)
        if entry is None:
            return InMemoryAuthorityStateView()
        rs = entry.projections.run_state
        return InMemoryAuthorityStateView(
            approval_mode=rs.approval_mode,
            locks=frozenset(rs.locks),
            revisions=dict(rs.revisions),
            actor_permission_overrides=_decode_permission_overrides(rs.permission_overrides),
            operator_denied_primitives=frozenset(rs.operator_denied_primitives),
        )

    def revisions(self, run_id: RunId) -> Mapping[str, int]:
        entry = self._runs.get(run_id)
        if entry is None:
            return MappingProxyType({})
        return MappingProxyType(dict(entry.projections.run_state.revisions))

    def current_phase_id(self, run_id: RunId) -> PhaseId | None:
        entry = self._runs.get(run_id)
        return entry.projections.run_state.current_phase_id if entry is not None else None

    def snapshot(self, run_id: RunId) -> Mapping[str, Any]:
        """Return a deep-copied read-only snapshot of run state (backwards-compatible with M1)."""
        entry = self._runs.get(run_id)
        if entry is None:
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
        rs = entry.projections.run_state
        topo = entry.projections.topology
        return MappingProxyType(
            {
                "run_id": str(rs.run_id),
                "approval_mode": rs.approval_mode.value,
                "locks": rs.locks,
                "revisions": dict(rs.revisions),
                "current_phase_id": str(rs.current_phase_id) if rs.current_phase_id else None,
                "topology_graph": topo.graph,
                "interaction_protocol": rs.interaction_protocol,
                "aim": rs.aim,
                "pending_approvals": copy.deepcopy(
                    {k: dict(v) for k, v in rs.pending_approvals.items()}
                ),
                "last_seq": rs.at_seq,
                "applied_count": rs.applied_count,
                "rejected_count": rs.rejected_count,
            }
        )


__all__ = ["KernelStateStore"]
