"""Pure run-health aggregation: scoreboard, staleness labeling, and scoped checkpoint deltas."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from swarmh.verifier.model import (
    CandidateDelta,
    CandidateObservation,
    CandidateProgress,
    CanonicalReport,
    DeltaStatus,
    MetricDirection,
    ProgressStatus,
    ProgressSummary,
)


def _key_finding_summary(report: CanonicalReport) -> str:
    if report.protected_path_violations:
        paths = ", ".join(report.protected_path_violations[:3])
        return f"Protected path violation: {paths}"
    for status in ("error", "fail"):
        for finding in report.findings:
            if finding.status == status:
                return f"[{finding.check_id}] {finding.code}: {finding.message}"
    if report.verdict == "pass":
        return "All required checks passed"
    if report.verdict == "incomplete":
        return "No checks executed"
    return f"Verdict: {report.verdict}"


def _is_better_metric(
    candidate_val: float,
    current_best: float | None,
    direction: MetricDirection,
) -> bool:
    if current_best is None:
        return True
    if direction == "minimize":
        return candidate_val < current_best
    return candidate_val > current_best


def summarize_run_progress(
    observations: Sequence[CandidateObservation],
    *,
    run_report: CanonicalReport | None = None,
    current_revisions: Mapping[str, int] | None = None,
    previous_observations: Sequence[CandidateObservation] | None = None,
    previous_eval_id: str | None = None,
    comparison_scope_matches: bool = True,
    primary_metric_key: str | None = None,
    primary_metric_direction: MetricDirection = "maximize",
) -> ProgressSummary:
    """Compute a deterministic overall run health summary and scoped checkpoint delta.

    Invariants:
    - No cross-candidate cherry-picking: `passing_candidates` counts only candidates whose own
      report has `verdict == "pass"`.
    - Staleness transparency: if `current_revisions[subject_id] > observed_revision`, keep the
      observed findings intact and label `freshness = f"superseded_by_r{current_rev}"`.
    - Scoped deltas: only compute deltas when `comparison_scope_matches` is True and previous
      observations exist.
    """
    curr_revs = current_revisions or {}
    sorted_obs = sorted(observations, key=lambda o: o.subject_id)

    rows: list[CandidateProgress] = []
    checked_count = 0
    passing_count = 0
    failing_count = 0
    unchecked_count = 0
    error_count = 0

    best_candidate_id: str | None = None
    best_score_bps: int | None = None
    best_metric_value: float | None = None

    for obs in sorted_obs:
        cur_rev = curr_revs.get(obs.subject_id, obs.observed_revision)
        if obs.report is None:
            unchecked_count += 1
            rows.append(
                CandidateProgress(
                    subject_id=obs.subject_id,
                    observed_revision=obs.observed_revision,
                    current_revision=cur_rev,
                    freshness="unchecked",
                    verdict="unchecked",
                    score_bps=0,
                    required_passed=0,
                    required_total=0,
                    primary_metric=None,
                    metrics={},
                    key_finding=obs.unavailable_reason or "No immutable artifact on this revision",
                )
            )
            continue

        report = obs.report
        if report.verdict == "incomplete":
            unchecked_count += 1
        else:
            checked_count += 1
            if report.verdict == "pass":
                passing_count += 1
            elif report.verdict == "fail":
                failing_count += 1
            elif report.verdict == "error":
                error_count += 1

        if (
            obs.observed_revision is not None
            and cur_rev is not None
            and cur_rev > obs.observed_revision
        ):
            freshness = f"superseded_by_r{cur_rev}"
        else:
            freshness = "current"

        p_metric = (
            report.metrics.get(primary_metric_key) if primary_metric_key is not None else None
        )

        rows.append(
            CandidateProgress(
                subject_id=obs.subject_id,
                observed_revision=obs.observed_revision,
                current_revision=cur_rev,
                freshness=freshness,
                verdict=report.verdict,
                score_bps=report.score_bps,
                required_passed=report.required_passed,
                required_total=report.required_total,
                primary_metric=p_metric,
                metrics=report.metrics,
                key_finding=_key_finding_summary(report),
                protected_path_violations=report.protected_path_violations,
            )
        )

        # Rank best candidate among validly checked candidates without cherry-picking.
        if report.verdict in {"pass", "fail"}:
            if primary_metric_key is not None and p_metric is not None:
                if _is_better_metric(p_metric, best_metric_value, primary_metric_direction) or (
                    p_metric == best_metric_value
                    and (best_score_bps is None or report.score_bps > best_score_bps)
                ):
                    best_metric_value = p_metric
                    best_score_bps = report.score_bps
                    best_candidate_id = obs.subject_id
            elif best_metric_value is None and (
                best_score_bps is None or report.score_bps > best_score_bps
            ):
                best_score_bps = report.score_bps
                best_candidate_id = obs.subject_id

    # Compute overall checkpoint status.
    status: ProgressStatus
    if not sorted_obs:
        status = "error" if run_report is not None and run_report.verdict == "error" else "waiting"
    elif checked_count == 0 and error_count == 0:
        status = "waiting"
    elif error_count > 0 and checked_count == error_count:
        status = "error"
    elif unchecked_count > 0 or error_count > 0:
        status = "partial"
    else:
        status = "complete"

    # Compute scoped checkpoint-to-checkpoint deltas.
    deltas: list[CandidateDelta] = []
    compared_eval: str | None = None
    if comparison_scope_matches and previous_observations is not None:
        compared_eval = previous_eval_id
        prev_by_id = {o.subject_id: o for o in previous_observations}
        for row in rows:
            prev_obs = prev_by_id.get(row.subject_id)
            if prev_obs is None or prev_obs.report is None:
                summary = (
                    f"{row.subject_id} is new ({row.required_passed}/{row.required_total})"
                    if row.verdict != "unchecked"
                    else f"{row.subject_id} is new (unchecked)"
                )
                deltas.append(
                    CandidateDelta(
                        subject_id=row.subject_id,
                        status="new",
                        prev_passed=None,
                        curr_passed=row.required_passed,
                        required_total=row.required_total,
                        prev_score_bps=None,
                        curr_score_bps=row.score_bps,
                        prev_metric=None,
                        curr_metric=row.primary_metric,
                        metric_delta=None,
                        summary=summary,
                    )
                )
                continue

            prev_rep = prev_obs.report
            prev_metric = (
                prev_rep.metrics.get(primary_metric_key) if primary_metric_key is not None else None
            )
            metric_delta: float | None = None
            if prev_metric is not None and row.primary_metric is not None:
                metric_delta = round(row.primary_metric - prev_metric, 12)

            delta_status: DeltaStatus = "unchanged"
            if row.score_bps > prev_rep.score_bps:
                delta_status = "improved"
            elif row.score_bps < prev_rep.score_bps:
                delta_status = "regressed"
            elif metric_delta is not None and metric_delta != 0.0:
                if primary_metric_direction == "minimize":
                    delta_status = "improved" if metric_delta < 0 else "regressed"
                else:
                    delta_status = "improved" if metric_delta > 0 else "regressed"

            parts: list[str] = []
            if row.required_passed != prev_rep.required_passed:
                parts.append(
                    f"{prev_rep.required_passed}/{prev_rep.required_total} -> "
                    f"{row.required_passed}/{row.required_total}"
                )
            if metric_delta is not None and primary_metric_key is not None:
                sign = "+" if metric_delta > 0 else ""
                parts.append(f"{primary_metric_key} {sign}{metric_delta:g}")
            detail = f" ({', '.join(parts)})" if parts else ""
            deltas.append(
                CandidateDelta(
                    subject_id=row.subject_id,
                    status=delta_status,
                    prev_passed=prev_rep.required_passed,
                    curr_passed=row.required_passed,
                    required_total=row.required_total,
                    prev_score_bps=prev_rep.score_bps,
                    curr_score_bps=row.score_bps,
                    prev_metric=prev_metric,
                    curr_metric=row.primary_metric,
                    metric_delta=metric_delta,
                    summary=f"{row.subject_id} {delta_status}{detail}",
                )
            )

    return ProgressSummary(
        status=status,
        run_verdict=run_report.verdict if run_report is not None else None,
        run_checks_passed=run_report.required_passed if run_report is not None else 0,
        run_checks_total=run_report.required_total if run_report is not None else 0,
        total_candidates=len(rows),
        checked_candidates=checked_count,
        passing_candidates=passing_count,
        failing_candidates=failing_count,
        unchecked_candidates=unchecked_count,
        error_candidates=error_count,
        best_candidate_id=best_candidate_id,
        best_score_bps=best_score_bps,
        primary_metric_key=primary_metric_key,
        primary_metric_direction=primary_metric_direction,
        best_metric_value=best_metric_value,
        candidates=tuple(rows),
        deltas=tuple(deltas),
        compared_to_eval_id=compared_eval,
    )


__all__ = ["summarize_run_progress"]
