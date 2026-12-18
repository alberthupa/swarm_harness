"""Unit tests for pure run-health aggregation, staleness markers, and metric deltas."""

from __future__ import annotations

import pytest

from swarmh.verifier import (
    CandidateObservation,
    CanonicalReport,
    Finding,
    summarize_run_progress,
)

pytestmark = pytest.mark.unit


def _make_report(
    *,
    verdict: str,
    score_bps: int,
    passed: int,
    total: int,
    metrics: dict[str, float] | None = None,
    findings: tuple[Finding, ...] = (),
) -> CanonicalReport:
    return CanonicalReport(
        schema_version=1,
        verification_key="k" * 64,
        scope="artifact",
        spec_id="sub",
        spec_version=1,
        spec_digest="s" * 64,
        input_digest="i" * 64,
        verdict=verdict,  # type: ignore[arg-type]
        score_bps=score_bps,
        required_passed=passed,
        required_total=total,
        findings=findings,
        metrics=metrics or {},
    )


def test_progress_no_cross_candidate_cherry_picking_and_staleness() -> None:
    # A passes check 1 only, B passes check 2 only -> 0 passing candidates!
    rep_a = _make_report(
        verdict="fail",
        score_bps=5000,
        passed=1,
        total=2,
        findings=(
            Finding(check_id="c1", kind="file.exists", status="pass", code="ok", message="ok"),
            Finding(
                check_id="c2", kind="json.has_key", status="fail", code="missing", message="no"
            ),
        ),
    )
    rep_b = _make_report(
        verdict="fail",
        score_bps=5000,
        passed=1,
        total=2,
        findings=(
            Finding(check_id="c1", kind="file.exists", status="fail", code="missing", message="no"),
            Finding(check_id="c2", kind="json.has_key", status="pass", code="ok", message="ok"),
        ),
    )
    summary = summarize_run_progress(
        [
            CandidateObservation(subject_id="A", observed_revision=2, report=rep_a),
            CandidateObservation(subject_id="B", observed_revision=2, report=rep_b),
            CandidateObservation(subject_id="C", observed_revision=1, report=None),
        ],
        current_revisions={"A": 2, "B": 3, "C": 1},
    )
    assert summary.status == "partial"
    assert summary.passing_candidates == 0
    assert summary.failing_candidates == 2
    assert summary.unchecked_candidates == 1
    by_id = {c.subject_id: c for c in summary.candidates}
    assert by_id["A"].freshness == "current"
    assert by_id["B"].freshness == "superseded_by_r3"
    assert by_id["C"].freshness == "unchecked"


def test_progress_empty_run_reports_waiting() -> None:
    summary = summarize_run_progress([])
    assert summary.status == "waiting"
    assert summary.total_candidates == 0
    assert summary.best_candidate_id is None


def test_progress_tracks_primary_metric_leaderboard_and_scoped_deltas() -> None:
    prev = [
        CandidateObservation(
            subject_id="A",
            observed_revision=1,
            report=_make_report(
                verdict="pass", score_bps=10000, passed=2, total=2, metrics={"rmse": 0.42}
            ),
        ),
    ]
    curr = [
        CandidateObservation(
            subject_id="A",
            observed_revision=2,
            report=_make_report(
                verdict="pass", score_bps=10000, passed=2, total=2, metrics={"rmse": 0.35}
            ),
        ),
        CandidateObservation(
            subject_id="B",
            observed_revision=1,
            report=_make_report(
                verdict="pass", score_bps=10000, passed=2, total=2, metrics={"rmse": 0.31}
            ),
        ),
    ]
    summary = summarize_run_progress(
        curr,
        previous_observations=prev,
        previous_eval_id="cp_r1_0001",
        comparison_scope_matches=True,
        primary_metric_key="rmse",
        primary_metric_direction="minimize",
    )
    assert summary.status == "complete"
    assert summary.best_candidate_id == "B"
    assert summary.best_metric_value == 0.31
    assert summary.compared_to_eval_id == "cp_r1_0001"
    deltas = {d.subject_id: d for d in summary.deltas}
    assert deltas["A"].status == "improved"
    assert deltas["A"].metric_delta == pytest.approx(-0.07)
    assert deltas["B"].status == "new"

    # Mismatched scope suppresses deltas completely.
    no_delta = summarize_run_progress(
        curr,
        previous_observations=prev,
        previous_eval_id="cp_r1_0001",
        comparison_scope_matches=False,
        primary_metric_key="rmse",
        primary_metric_direction="minimize",
    )
    assert no_delta.deltas == ()
    assert no_delta.compared_to_eval_id is None
