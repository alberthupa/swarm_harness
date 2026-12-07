"""Pure review-stance resolution over candidate records (M6-T1, arch §10.4, §17.3).

Each reviewer holds exactly one stance on a candidate revision: their **latest** approval or
objection on that revision wins. An objection retracts the same reviewer's earlier approval of
that revision, and a later approval resolves that reviewer's earlier objection. This mirrors the
prototype blackboard (`swarm-debate.sh` `bb objection` removes the reviewer's sign-off, `bb
signoff` restores it) and gives "unresolved objection" a precise, replayable meaning.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class RevisionStances:
    """Resolved reviewer stances on one candidate revision."""

    revision: int
    approvers: frozenset[str]
    objectors: frozenset[str]

    @property
    def has_unresolved_objections(self) -> bool:
        return bool(self.objectors)


def _seq(info: Mapping[str, Any]) -> int:
    raw = info.get("at_seq", 0)
    return int(raw) if raw is not None else 0


def resolve_revision_stances(
    candidate: Mapping[str, Any],
    *,
    revision: int | None = None,
) -> RevisionStances:
    """Resolve latest-stance-wins approvers/objectors for `revision` (default: current)."""
    rev = int(revision) if revision is not None else int(candidate.get("current_revision", 1))

    approval_seq: dict[str, int] = {}
    raw_approvals = candidate.get("approvals")
    if isinstance(raw_approvals, Mapping):
        for actor_id, info in raw_approvals.items():
            if isinstance(info, Mapping) and int(info.get("revision", -1)) == rev:
                approval_seq[str(actor_id)] = _seq(info)

    objection_seq: dict[str, int] = {}
    raw_objections = candidate.get("objections")
    if isinstance(raw_objections, (list, tuple)):
        for obj in raw_objections:
            if not isinstance(obj, Mapping) or int(obj.get("revision", -1)) != rev:
                continue
            actor_id = str(obj.get("actor_id", ""))
            objection_seq[actor_id] = max(objection_seq.get(actor_id, -1), _seq(obj))

    approvers = frozenset(
        aid for aid, seq in approval_seq.items() if seq > objection_seq.get(aid, -1)
    )
    objectors = frozenset(
        aid for aid, seq in objection_seq.items() if seq >= approval_seq.get(aid, -1)
    )
    return RevisionStances(revision=rev, approvers=approvers, objectors=objectors)


__all__ = ["RevisionStances", "resolve_revision_stances"]
