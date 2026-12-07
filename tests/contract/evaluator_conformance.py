"""Reusable EvaluatorPort conformance kit shared across fake and shell adapters (M5-T5)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from swarm_harness.core.domain import (
    CandidateId,
    EvalId,
    EvaluationRequest,
    EvaluatorIdentityError,
    EvaluatorPort,
    RunId,
)


@dataclass(frozen=True, slots=True)
class EvaluatorFixtureBundle:
    """Prepared EvaluatorPort plus passing, failing, and protected-path-violating requests."""

    adapter: EvaluatorPort
    passing_request: EvaluationRequest
    failing_request: EvaluationRequest
    self_verify_request: EvaluationRequest
    protected_violation_request: EvaluationRequest


def run_evaluator_conformance_suite(
    factory: Callable[[], EvaluatorFixtureBundle],
) -> None:
    """Assert universal EvaluatorPort + producer!=evaluator firewall conformance."""
    bundle = factory()
    adapter = bundle.adapter

    # 1. Implements EvaluatorPort protocol.
    assert isinstance(adapter, EvaluatorPort)

    # 2. Passing candidate returns structured EvaluationResult with constraints_satisfied == True.
    res_pass = adapter.evaluate(bundle.passing_request)
    assert res_pass.eval_id == bundle.passing_request.eval_id
    assert res_pass.run_id == bundle.passing_request.run_id
    assert res_pass.category == bundle.passing_request.category
    assert res_pass.evaluator_id is not None and res_pass.evaluator_id.strip() != ""
    cid_pass = str(bundle.passing_request.candidate_ids[0])
    assert res_pass.artifact["constraints_satisfied"][cid_pass] is True
    assert cid_pass in res_pass.artifact["scores"]

    # 3. Failing candidate returns constraints_satisfied == False.
    res_fail = adapter.evaluate(bundle.failing_request)
    cid_fail = str(bundle.failing_request.candidate_ids[0])
    assert res_fail.artifact["constraints_satisfied"][cid_fail] is False

    # 4. Producer != Evaluator: author attempting to self-verify MUST raise EvaluatorIdentityError.
    with pytest.raises(EvaluatorIdentityError):
        adapter.evaluate(bundle.self_verify_request)

    # 5. Candidate modifying protected evaluation paths is flagged and cannot cheat.
    res_viol = adapter.evaluate(bundle.protected_violation_request)
    cid_viol = str(bundle.protected_violation_request.candidate_ids[0])
    assert cid_viol in res_viol.protected_path_violations
    assert len(res_viol.protected_path_violations[cid_viol]) >= 1


def make_eval_request(
    *,
    eval_id: str,
    run_id: str,
    candidate_id: str,
    author_id: str,
    evaluator_id: str | None = None,
    base_dir: str | None = None,
    candidate_dir: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> EvaluationRequest:
    return EvaluationRequest(
        eval_id=EvalId(eval_id),
        run_id=RunId(run_id),
        category="artifact",
        candidate_ids=(CandidateId(candidate_id),),
        criteria_revision=1,
        evaluator_id=evaluator_id,
        candidate_revisions={candidate_id: 1},
        candidate_authors={candidate_id: author_id},
        base_dir=base_dir,
        candidate_dirs={candidate_id: candidate_dir} if candidate_dir is not None else {},
        metadata=metadata or {},
        at_seq=10,
    )


__all__ = [
    "EvaluatorFixtureBundle",
    "make_eval_request",
    "run_evaluator_conformance_suite",
]
