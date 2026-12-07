"""Deterministic scriptable FakeEvaluatorAdapter implementing EvaluatorPort (M5-T5)."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from swarm_harness.core.domain import (
    DEFAULT_PROTECTED_PATHS,
    EvaluationRequest,
    EvaluationResult,
    assert_independent_evaluator,
    is_protected_path,
)

FakeEvaluatorHandler = Callable[[EvaluationRequest], EvaluationResult]


class FakeEvaluatorAdapter:
    """In-memory deterministic EvaluatorPort for unit, module, and integration tests.

    Enforces the producer-evaluator firewall (`evaluator_id != author_id`) and tracks
    protected-path violations so fakes obey the exact same contract as ShellEvaluatorAdapter.
    """

    def __init__(
        self,
        *,
        evaluator_id: str = "eval:fake",
        version: str = "1.0.0",
        candidate_outcomes: Mapping[str, Mapping[str, Any]] | None = None,
        default_score: float = 0.0,
        default_satisfied: bool = False,
        recommended_action: str | None = None,
        handler: FakeEvaluatorHandler | None = None,
    ) -> None:
        self._evaluator_id = evaluator_id
        self._version = version
        self._candidate_outcomes: dict[str, dict[str, Any]] = (
            {str(k): copy.deepcopy(dict(v)) for k, v in candidate_outcomes.items()}
            if candidate_outcomes is not None
            else {}
        )
        self._default_score = float(default_score)
        self._default_satisfied = bool(default_satisfied)
        self._recommended_action = recommended_action
        self._handler = handler
        self._requests: list[EvaluationRequest] = []

    @property
    def evaluator_id(self) -> str:
        return self._evaluator_id

    @property
    def version(self) -> str:
        return self._version

    @property
    def requests(self) -> tuple[EvaluationRequest, ...]:
        return tuple(self._requests)

    def set_candidate_outcome(
        self,
        candidate_id: str,
        *,
        constraints_satisfied: bool,
        composite: float,
        extra_scores: Mapping[str, float] | None = None,
        unresolved_issues: tuple[str, ...] = (),
    ) -> None:
        scores: dict[str, float] = {"composite": float(composite)}
        if extra_scores is not None:
            for key, val in extra_scores.items():
                scores[str(key)] = float(val)
        self._candidate_outcomes[candidate_id] = {
            "constraints_satisfied": bool(constraints_satisfied),
            "scores": scores,
            "unresolved_issues": list(unresolved_issues),
        }

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        effective_eval_id = request.evaluator_id or self._evaluator_id
        assert_independent_evaluator(effective_eval_id, request.candidate_authors)
        assert_independent_evaluator(self._evaluator_id, request.candidate_authors)
        self._requests.append(request)

        if self._handler is not None:
            return self._handler(request)

        protected = request.protected_paths or DEFAULT_PROTECTED_PATHS
        raw_mod_paths = request.metadata.get("candidate_modified_paths", {})
        violations: dict[str, list[str]] = {}
        if isinstance(raw_mod_paths, Mapping):
            for cid_item in request.candidate_ids:
                cid_str = str(cid_item)
                paths = raw_mod_paths.get(cid_str, ())
                if isinstance(paths, (list, tuple)):
                    bad = sorted(str(p) for p in paths if is_protected_path(str(p), protected))
                    if bad:
                        violations[cid_str] = bad

        scores: dict[str, dict[str, Any]] = {}
        constraints: dict[str, bool] = {}
        unresolved: list[str] = []

        for cid_typed in request.candidate_ids:
            cid = str(cid_typed)
            outcome = self._candidate_outcomes.get(cid)
            if outcome is not None:
                cand_scores = outcome.get("scores", {"composite": self._default_score})
                scores[cid] = (
                    copy.deepcopy(dict(cand_scores))
                    if isinstance(cand_scores, Mapping)
                    else {"composite": float(cand_scores)}
                )
                constraints[cid] = bool(outcome.get("constraints_satisfied", False))
                raw_issues = outcome.get("unresolved_issues", ())
                if isinstance(raw_issues, (list, tuple)):
                    unresolved.extend(str(i) for i in raw_issues)
            else:
                scores[cid] = {"composite": self._default_score}
                constraints[cid] = self._default_satisfied

        artifact: dict[str, Any] = {
            "scores": scores,
            "confidence": 1.0,
            "constraints_satisfied": constraints,
            "unresolved_issues": unresolved,
            "protected_path_violations": copy.deepcopy(violations),
        }
        return EvaluationResult(
            eval_id=request.eval_id,
            run_id=request.run_id,
            at_seq=request.at_seq,
            category=request.category,
            artifact=artifact,
            process={},
            recommended_action=self._recommended_action,
            evaluator_id=effective_eval_id,
            evaluator_version=self._version,
            criteria_revision=request.criteria_revision,
            candidate_revisions=dict(request.candidate_revisions),
            protected_path_violations=violations,
        )


__all__ = ["FakeEvaluatorAdapter", "FakeEvaluatorHandler"]
