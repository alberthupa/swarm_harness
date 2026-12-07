"""Pure domain contracts for decision protocols and truth invariants (M5-T4, arch §9, §11.2)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

TRUTH_BASED_DECISION_PROTOCOLS: frozenset[str] = frozenset({"truth_wins", "satisficing"})


def _freeze_mapping(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


@dataclass(frozen=True, slots=True)
class DecisionResult:
    """Structured outcome returned by a DecisionPlugin via `Done(DecisionResult)` (arch §9)."""

    protocol: str
    accepted: bool
    selected_candidate_id: str | None = None
    preserved_candidate_ids: tuple[str, ...] = ()
    rationale: str = ""
    verified_by_eval_id: str | None = None
    requires_independent_eval: bool = False
    scores: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "preserved_candidate_ids",
            tuple(str(c) for c in self.preserved_candidate_ids),
        )
        if not isinstance(self.scores, MappingProxyType):
            object.__setattr__(
                self,
                "scores",
                MappingProxyType({str(k): float(v) for k, v in sorted(self.scores.items())}),
            )
        object.__setattr__(self, "metadata", _freeze_mapping(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "accepted": self.accepted,
            "selected_candidate_id": self.selected_candidate_id,
            "preserved_candidate_ids": list(self.preserved_candidate_ids),
            "rationale": self.rationale,
            "verified_by_eval_id": self.verified_by_eval_id,
            "requires_independent_eval": self.requires_independent_eval,
            "scores": dict(self.scores),
            "metadata": copy.deepcopy(dict(self.metadata)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionResult:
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
            requires_independent_eval=bool(data.get("requires_independent_eval", False)),
            scores={str(k): float(v) for k, v in dict(data.get("scores", {})).items()},
            metadata=dict(data.get("metadata", {})),
        )


def find_verified_independent_evaluation(
    candidate_id: str,
    *,
    candidate_author_id: str,
    candidate_revision: int,
    evaluation_results: Mapping[str, Mapping[str, Any]],
    required_criteria_revision: int | None = None,
) -> tuple[str, float] | None:
    """Locate the latest independent artifact evaluation satisfying constraints for a candidate.

    Enforces arch_summary.md §9 & §12.1-12.2:
    1. Evaluation category must be `artifact` or `both`.
    2. `evaluator_id` must be present and distinct from `candidate_author_id` (producer!=evaluator).
    3. Evaluation must not be marked stale/inapplicable, and if `candidate_revisions` is recorded,
       the evaluated revision must match `candidate_revision`.
    4. If `required_criteria_revision` is given and the evaluation recorded a `criteria_revision`,
       they must match.
    5. `artifact.constraints_satisfied[candidate_id]` must be strictly `True`.

    Returns `(eval_id, composite_score)` for the highest-seq qualifying evaluation, or `None`.
    """
    best: tuple[int, str, float] | None = None

    for eval_id, record in evaluation_results.items():
        category = str(record.get("category", ""))
        if category not in {"artifact", "both"}:
            continue
        if bool(record.get("stale", False)):
            continue

        evaluator_id = record.get("evaluator_id")
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            continue
        if evaluator_id == candidate_author_id:
            continue

        if (
            required_criteria_revision is not None
            and record.get("criteria_revision") is not None
            and int(record["criteria_revision"]) != required_criteria_revision
        ):
            continue

        cand_revs = record.get("candidate_revisions")
        if (
            isinstance(cand_revs, Mapping)
            and candidate_id in cand_revs
            and int(cand_revs[candidate_id]) != candidate_revision
        ):
            continue

        artifact = record.get("artifact")
        if not isinstance(artifact, Mapping):
            continue
        constraints = artifact.get("constraints_satisfied")
        if not isinstance(constraints, Mapping):
            continue
        if constraints.get(candidate_id) is not True:
            continue

        scores = artifact.get("scores")
        composite = 0.0
        if isinstance(scores, Mapping):
            cand_scores = scores.get(candidate_id)
            if isinstance(cand_scores, Mapping):
                raw_score = cand_scores.get("composite", 0.0)
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                    composite = float(raw_score)
            elif isinstance(cand_scores, (int, float)) and not isinstance(cand_scores, bool):
                composite = float(cand_scores)

        at_seq = int(record.get("at_seq", 0))
        if best is None or (at_seq, eval_id) > (best[0], best[1]):
            best = (at_seq, str(eval_id), composite)

    if best is None:
        return None
    return best[1], best[2]


__all__ = [
    "TRUTH_BASED_DECISION_PROTOCOLS",
    "DecisionResult",
    "find_verified_independent_evaluation",
]
