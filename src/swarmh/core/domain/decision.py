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


def _matches_producer(evaluator_id: str, producer_id: str | None) -> bool:
    if not producer_id:
        return False
    norm = producer_id.strip()
    if not norm:
        return False
    return evaluator_id == norm or evaluator_id == f"agent:{norm}"


def _has_protected_violations(record: Mapping[str, Any], candidate_id: str) -> bool:
    for container in (record, record.get("artifact")):
        if not isinstance(container, Mapping):
            continue
        ppv = container.get("protected_path_violations")
        if isinstance(ppv, Mapping):
            cand_v = ppv.get(candidate_id)
            if isinstance(cand_v, (list, tuple)) and len(cand_v) > 0:
                return True
    return False


def _extract_composite(record: Mapping[str, Any], candidate_id: str) -> float:
    artifact = record.get("artifact")
    if not isinstance(artifact, Mapping):
        return 0.0
    scores = artifact.get("scores")
    if not isinstance(scores, Mapping):
        return 0.0
    cand_scores = scores.get(candidate_id)
    if isinstance(cand_scores, Mapping):
        raw_score = cand_scores.get("composite", 0.0)
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
            return float(raw_score)
    elif isinstance(cand_scores, (int, float)) and not isinstance(cand_scores, bool):
        return float(cand_scores)
    return 0.0


def find_verified_independent_evaluation(
    candidate_id: str,
    *,
    candidate_author_id: str,
    candidate_revision: int,
    evaluation_results: Mapping[str, Mapping[str, Any]],
    required_criteria_revision: int | None = None,
    evaluation_requests: Mapping[str, Mapping[str, Any]] | None = None,
    candidate_publisher_id: str | None = None,
    required_spec_digest: str | None = None,
    required_evaluator_id: str | None = None,
) -> tuple[str, float] | None:
    """Locate the newest applicable independent artifact evaluation and verify it passed.

    Enforces arch_summary.md §9 & §12.1-12.2 (newest-first eligibility):
    1. Checkpoints (`purpose == "checkpoint"` or `cp_*`) are never eligible decision evidence.
    2. Category must be `artifact` or `both`.
    3. `evaluator_id` must be independent of both `candidate_author_id` and
       `candidate_publisher_id` (including `agent:<id>` aliases).
    4. Select the **newest** applicable decision record (across `evaluation_requests` and
       `evaluation_results`) for `(candidate_id, candidate_revision, criteria_revision,
       spec_digest)` BEFORE testing pass status — so a newer failure or pending/failed/superseded
       retry can never silently expose an older pass for the same revision.
    5. Accept ONLY if that newest record completed cleanly (`status == "completed"`, not `stale`),
       recorded `artifact.constraints_satisfied[candidate_id] is True`, has zero
       `protected_path_violations`, and (in strict deterministic mode) used a pinned snapshot.
    """
    strict_mode = required_spec_digest is not None or required_evaluator_id is not None

    # Build unified view of decision records keyed by eval_id (combining requests & results).
    combined: dict[str, tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]] = {}
    if evaluation_requests is not None:
        for eid, req_item in evaluation_requests.items():
            combined[str(eid)] = (req_item, evaluation_results.get(eid))
    for eid, res_item in evaluation_results.items():
        if str(eid) not in combined:
            combined[str(eid)] = (None, res_item)

    newest_key: tuple[int, str] | None = None
    newest_pair: tuple[str, Mapping[str, Any] | None, Mapping[str, Any] | None] | None = None

    for eval_id, (req_opt, res_opt) in combined.items():
        # Checkpoints can never qualify as decision evidence.
        if eval_id.startswith("cp_"):
            continue
        primary = res_opt if res_opt is not None else req_opt
        if primary is None:
            continue
        if str(primary.get("purpose", "")) == "checkpoint" or (
            req_opt is not None and str(req_opt.get("purpose", "")) == "checkpoint"
        ):
            continue

        category = str(primary.get("category") or (req_opt.get("category", "") if req_opt else ""))
        if category not in {"artifact", "both"}:
            continue

        evaluator_id = primary.get("evaluator_id") or (
            req_opt.get("evaluator_id") if req_opt else None
        )
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            continue
        norm_eval = evaluator_id.strip()
        if _matches_producer(norm_eval, candidate_author_id) or _matches_producer(
            norm_eval, candidate_publisher_id
        ):
            continue
        if required_evaluator_id is not None and norm_eval != required_evaluator_id:
            continue

        # Criteria revision matching (strict mode requires presence; legacy tolerates omission).
        rec_criteria = primary.get("criteria_revision")
        if rec_criteria is None and req_opt is not None:
            rec_criteria = req_opt.get("criteria_revision")
        if required_criteria_revision is not None:
            if rec_criteria is None:
                if strict_mode:
                    continue
            elif int(rec_criteria) != required_criteria_revision:
                continue

        # Profile spec_digest matching in strict deterministic mode.
        if required_spec_digest is not None:
            rec_spec = primary.get("spec_digest")
            if rec_spec is None and req_opt is not None:
                rec_spec = req_opt.get("spec_digest")
            if rec_spec is None and isinstance(primary.get("artifact"), Mapping):
                rec_spec = primary["artifact"].get("spec_digest")
            if str(rec_spec or "") != required_spec_digest:
                continue

        # Candidate target & revision matching.
        cand_revs = primary.get("candidate_revisions")
        if not isinstance(cand_revs, Mapping) and req_opt is not None:
            cand_revs = req_opt.get("candidate_revisions")
        if isinstance(cand_revs, Mapping) and cand_revs:
            if candidate_id not in cand_revs:
                continue
            if int(cand_revs[candidate_id]) != candidate_revision:
                continue
        elif strict_mode:
            continue
        else:
            # Legacy record without candidate_revisions: must mention candidate in artifact.
            art_legacy = res_opt.get("artifact") if res_opt is not None else None
            if not isinstance(art_legacy, Mapping):
                continue
            cons_legacy = art_legacy.get("constraints_satisfied")
            if not isinstance(cons_legacy, Mapping) or candidate_id not in cons_legacy:
                continue

        # Order by request sequence first so retries always supersede earlier evaluations.
        order_seq = int(
            (req_opt.get("requested_at_seq") if req_opt is not None else None)
            or primary.get("requested_at_seq")
            or primary.get("at_seq", 0)
        )
        key = (order_seq, eval_id)
        if newest_key is None or key > newest_key:
            newest_key = key
            newest_pair = (eval_id, req_opt, res_opt)

    if newest_pair is None:
        return None

    best_eval_id, best_req, best_res = newest_pair
    # A pending, failed, superseded, or cancelled newest request blocks any older pass!
    if best_req is not None and str(best_req.get("status", "completed")) != "completed":
        return None
    if best_res is None:
        return None
    if bool(best_res.get("stale", False)):
        return None
    if str(best_res.get("status", "completed")) != "completed":
        return None
    if (strict_mode or best_res.get("spec_digest") is not None) and _has_protected_violations(
        best_res, candidate_id
    ):
        return None

    artifact = best_res.get("artifact")
    if not isinstance(artifact, Mapping):
        return None
    if strict_mode:
        prov_map = artifact.get("provenance")
        if isinstance(prov_map, Mapping):
            prov = str(prov_map.get(candidate_id, ""))
            if prov in {"unpinned_workdir", "unbound", "security_rejected"}:
                return None

    constraints = artifact.get("constraints_satisfied")
    if not isinstance(constraints, Mapping) or constraints.get(candidate_id) is not True:
        return None

    return best_eval_id, _extract_composite(best_res, candidate_id)


__all__ = [
    "TRUTH_BASED_DECISION_PROTOCOLS",
    "DecisionResult",
    "find_verified_independent_evaluation",
]
