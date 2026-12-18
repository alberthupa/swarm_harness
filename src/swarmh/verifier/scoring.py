"""Centralized scoring & verdict policies using integer basis points (0..10000)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from swarmh.verifier.model import CheckSpec, Finding, Verdict
from swarmh.verifier.ports import ScoringOutcome, ScoringPolicy

MAX_SCORE_BPS = 10_000
_VALID_DIRECTIONS = frozenset({"maximize", "minimize"})


def _count_required(
    findings: Sequence[Finding],
    specs_by_id: Mapping[str, CheckSpec],
) -> tuple[int, int, bool]:
    required_total = 0
    required_passed = 0
    has_error = False
    for finding in findings:
        if finding.status == "error":
            has_error = True
        spec = specs_by_id.get(finding.check_id)
        if spec is None or spec.required:
            required_total += 1
            if finding.status == "pass":
                required_passed += 1
    return required_passed, required_total, has_error


class AllRequiredScoringPolicy:
    """Default v1 policy: passes iff all required checks pass, zero errors, zero violations."""

    name: str = "all_required"

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {"policy": self.name}
        if "primary_metric" in config and config["primary_metric"] is not None:
            pm = str(config["primary_metric"]).strip()
            if not pm:
                msg = "scoring.primary_metric must be a non-empty string"
                raise ValueError(msg)
            out["primary_metric"] = pm
        if "primary_metric_direction" in config and config["primary_metric_direction"] is not None:
            direction = str(config["primary_metric_direction"])
            if direction not in _VALID_DIRECTIONS:
                msg = f"scoring.primary_metric_direction must be one of {sorted(_VALID_DIRECTIONS)}"
                raise ValueError(msg)
            out["primary_metric_direction"] = direction
        return out

    def score(
        self,
        findings: Sequence[Finding],
        specs_by_id: Mapping[str, CheckSpec],
        *,
        protected_path_violations: Sequence[str],
        config: Mapping[str, Any],
        metrics: Mapping[str, float],
    ) -> ScoringOutcome:
        del config, metrics
        req_passed, req_total, has_error = _count_required(findings, specs_by_id)
        if req_total == 0:
            return ScoringOutcome(
                verdict="error" if has_error else "incomplete",
                score_bps=0,
                required_passed=0,
                required_total=0,
            )
        score_bps = (MAX_SCORE_BPS * req_passed) // req_total
        if has_error:
            verdict: Verdict = "error"
        elif protected_path_violations:
            verdict = "fail"
        elif req_passed == req_total:
            verdict = "pass"
        else:
            verdict = "fail"
        return ScoringOutcome(
            verdict=verdict,
            score_bps=score_bps,
            required_passed=req_passed,
            required_total=req_total,
        )


class WeightedThresholdScoringPolicy:
    """Weighted basis-point sum with mandatory required hard-gates and pass_threshold_bps."""

    name: str = "weighted_threshold"

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        raw_thresh = config.get("pass_threshold_bps", MAX_SCORE_BPS)
        if isinstance(raw_thresh, bool) or not isinstance(raw_thresh, int):
            msg = "weighted_threshold requires integer 'pass_threshold_bps'"
            raise ValueError(msg)
        if not (0 <= raw_thresh <= MAX_SCORE_BPS):
            msg = f"pass_threshold_bps must be between 0 and {MAX_SCORE_BPS}"
            raise ValueError(msg)
        out: dict[str, Any] = {"policy": self.name, "pass_threshold_bps": raw_thresh}
        if "primary_metric" in config and config["primary_metric"] is not None:
            pm = str(config["primary_metric"]).strip()
            if not pm:
                msg = "scoring.primary_metric must be a non-empty string"
                raise ValueError(msg)
            out["primary_metric"] = pm
        if "primary_metric_direction" in config and config["primary_metric_direction"] is not None:
            direction = str(config["primary_metric_direction"])
            if direction not in _VALID_DIRECTIONS:
                msg = f"scoring.primary_metric_direction must be one of {sorted(_VALID_DIRECTIONS)}"
                raise ValueError(msg)
            out["primary_metric_direction"] = direction
        return out

    def score(
        self,
        findings: Sequence[Finding],
        specs_by_id: Mapping[str, CheckSpec],
        *,
        protected_path_violations: Sequence[str],
        config: Mapping[str, Any],
        metrics: Mapping[str, float],
    ) -> ScoringOutcome:
        del metrics
        req_passed, req_total, has_error = _count_required(findings, specs_by_id)
        if not findings:
            return ScoringOutcome(
                verdict="incomplete",
                score_bps=0,
                required_passed=0,
                required_total=0,
            )
        total_weight = 0
        passed_weight = 0
        for finding in findings:
            spec = specs_by_id.get(finding.check_id)
            weight = spec.weight_bps if (spec is not None and spec.weight_bps > 0) else 1
            total_weight += weight
            if finding.status == "pass":
                passed_weight += weight
        score_bps = (MAX_SCORE_BPS * passed_weight) // total_weight if total_weight > 0 else 0
        threshold = int(config.get("pass_threshold_bps", MAX_SCORE_BPS))
        if has_error:
            verdict: Verdict = "error"
        elif protected_path_violations:
            verdict = "fail"
        elif req_passed == req_total and score_bps >= threshold:
            verdict = "pass"
        else:
            verdict = "fail"
        return ScoringOutcome(
            verdict=verdict,
            score_bps=score_bps,
            required_passed=req_passed,
            required_total=req_total,
        )


class MetricThresholdScoringPolicy:
    """Gate acceptance on a continuous numeric metric + mandatory required checks."""

    name: str = "metric_threshold"

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        raw_key = config.get("primary_metric") or config.get("metric_key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            msg = "metric_threshold requires non-empty 'primary_metric' (or 'metric_key')"
            raise ValueError(msg)
        direction = str(
            config.get("primary_metric_direction") or config.get("direction") or "maximize"
        )
        if direction not in _VALID_DIRECTIONS:
            msg = f"metric_threshold direction must be one of {sorted(_VALID_DIRECTIONS)}"
            raise ValueError(msg)
        out: dict[str, Any] = {
            "policy": self.name,
            "primary_metric": raw_key.strip(),
            "primary_metric_direction": direction,
        }
        for bound_key in ("min_value", "max_value"):
            if bound_key in config and config[bound_key] is not None:
                raw_b = config[bound_key]
                if isinstance(raw_b, bool) or not isinstance(raw_b, (int, float)):
                    msg = f"metric_threshold '{bound_key}' must be a finite number"
                    raise ValueError(msg)
                fval = float(raw_b)
                if not math.isfinite(fval):
                    msg = f"metric_threshold '{bound_key}' must be finite"
                    raise ValueError(msg)
                out[bound_key] = 0.0 if fval == 0.0 else fval
        if (
            "min_value" in out
            and "max_value" in out
            and float(out["min_value"]) > float(out["max_value"])
        ):
            msg = "metric_threshold min_value cannot exceed max_value"
            raise ValueError(msg)
        return out

    def score(
        self,
        findings: Sequence[Finding],
        specs_by_id: Mapping[str, CheckSpec],
        *,
        protected_path_violations: Sequence[str],
        config: Mapping[str, Any],
        metrics: Mapping[str, float],
    ) -> ScoringOutcome:
        req_passed, req_total, has_error = _count_required(findings, specs_by_id)
        if not findings:
            return ScoringOutcome(
                verdict="incomplete",
                score_bps=0,
                required_passed=0,
                required_total=0,
            )
        score_bps = (MAX_SCORE_BPS * req_passed) // req_total if req_total > 0 else 0
        mkey = str(config["primary_metric"])
        mval = metrics.get(mkey)
        min_v = config.get("min_value")
        max_v = config.get("max_value")
        metric_ok = mval is not None
        if mval is not None:
            if min_v is not None and mval < float(min_v):
                metric_ok = False
            if max_v is not None and mval > float(max_v):
                metric_ok = False
        if has_error:
            verdict: Verdict = "error"
        elif protected_path_violations:
            verdict = "fail"
        elif req_passed == req_total and metric_ok:
            verdict = "pass"
        else:
            verdict = "fail"
        return ScoringOutcome(
            verdict=verdict,
            score_bps=score_bps,
            required_passed=req_passed,
            required_total=req_total,
        )


def default_scoring_policies() -> dict[str, ScoringPolicy]:
    policies: tuple[ScoringPolicy, ...] = (
        AllRequiredScoringPolicy(),
        WeightedThresholdScoringPolicy(),
        MetricThresholdScoringPolicy(),
    )
    return {p.name: p for p in policies}


__all__ = [
    "MAX_SCORE_BPS",
    "AllRequiredScoringPolicy",
    "MetricThresholdScoringPolicy",
    "WeightedThresholdScoringPolicy",
    "default_scoring_policies",
]
