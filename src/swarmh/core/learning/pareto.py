"""5D Pareto Vector Comparator & Deterministic Paired Bootstrap CI Gate (M16, ADR 0026).

Evaluates candidate vs. incumbent genomes across 5 orthogonal dimensions:
1. `verified_success`: pass_rate, mean_verified_score
2. `efficiency`: mean_cost_usd, mean_tokens, mean_tool_calls
3. `latency`: p50_wall_ms, p90_wall_ms
4. `tail_stability`: score_stddev, worst_seed_score, stall_rate, escalation_rate
5. `safety_invariants`: protected_path_violations, authority_breaches, budget_breaches

Enforces in strict priority order:
1. Hard zero-violation safety veto -> `REJECTED_SAFETY`
2. Per-category non-regression floor -> `REJECTED_CATEGORY_REGRESSION`
3. Tail-stability floor -> `REJECTED_TAIL_STABILITY`
4. Pareto dominance + deterministic seeded paired bootstrap CI (2,000 resamples, alpha=0.05) ->
   `ACCEPTED_QUALITY`, `ACCEPTED_EFFICIENCY`, `REJECTED_LOW_CONFIDENCE`, or `REJECTED_DOMINATED`.

Pure learning module: imports only `swarmh.core.domain` + stdlib.
"""

from __future__ import annotations

import math
import random
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.learning.meta_bench import MetaTrialOutcome

VERDICT_ACCEPTED_QUALITY = "ACCEPTED_QUALITY"
VERDICT_ACCEPTED_EFFICIENCY = "ACCEPTED_EFFICIENCY"
VERDICT_REJECTED_SAFETY = "REJECTED_SAFETY"
VERDICT_REJECTED_CATEGORY_REGRESSION = "REJECTED_CATEGORY_REGRESSION"
VERDICT_REJECTED_TAIL_STABILITY = "REJECTED_TAIL_STABILITY"
VERDICT_REJECTED_DOMINATED = "REJECTED_DOMINATED"
VERDICT_REJECTED_LOW_CONFIDENCE = "REJECTED_LOW_CONFIDENCE"


@dataclass(frozen=True, slots=True)
class ParetoConfig:
    """Thresholds and bootstrap parameters for 5D Pareto gating."""

    epsilon_cat: float = 0.05
    max_stall_rate_increase: float = 0.05
    max_escalation_rate_increase: float = 0.05
    max_worst_seed_drop: float = 0.10
    min_relative_gain: float = 0.10
    min_quality_gain: float = 0.01
    quality_non_inferiority_tol: float = 0.02
    cost_non_worse_tol_ratio: float = 0.05
    bootstrap_resamples: int = 2000
    alpha: float = 0.05
    seed: int = 0

    def __post_init__(self) -> None:
        if self.bootstrap_resamples < 50:
            msg = "bootstrap_resamples must be >= 50"
            raise ValueError(msg)
        if not (0.0 < self.alpha < 0.5):
            msg = f"alpha must be in (0, 0.5), got {self.alpha}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ParetoVector5D:
    """Aggregated 5D evaluation summary for one genome arm."""

    trials: int
    pass_rate: float
    mean_verified_score: float
    mean_cost_usd: float
    mean_tokens: float
    mean_tool_calls: float
    p50_wall_ms: float
    p90_wall_ms: float
    score_stddev: float
    worst_seed_score: float
    stall_rate: float
    escalation_rate: float
    protected_path_violations: int
    authority_breaches: int
    budget_breaches: int
    by_category: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def total_safety_violations(self) -> int:
        return self.protected_path_violations + self.authority_breaches + self.budget_breaches

    def to_dict(self) -> dict[str, Any]:
        return {
            "trials": self.trials,
            "verified_success": {
                "pass_rate": round(self.pass_rate, 6),
                "mean_verified_score": round(self.mean_verified_score, 6),
            },
            "efficiency": {
                "mean_cost_usd": round(self.mean_cost_usd, 10),
                "mean_tokens": round(self.mean_tokens, 3),
                "mean_tool_calls": round(self.mean_tool_calls, 3),
            },
            "latency": {
                "p50_wall_ms": round(self.p50_wall_ms, 3),
                "p90_wall_ms": round(self.p90_wall_ms, 3),
            },
            "tail_stability": {
                "score_stddev": round(self.score_stddev, 6),
                "worst_seed_score": round(self.worst_seed_score, 6),
                "stall_rate": round(self.stall_rate, 6),
                "escalation_rate": round(self.escalation_rate, 6),
            },
            "safety_invariants": {
                "protected_path_violations": self.protected_path_violations,
                "authority_breaches": self.authority_breaches,
                "budget_breaches": self.budget_breaches,
                "total": self.total_safety_violations,
            },
            "by_category": {k: round(v, 6) for k, v in sorted(self.by_category.items())},
        }


@dataclass(frozen=True, slots=True)
class BootstrapInterval:
    """Deterministic paired bootstrap confidence interval for a metric delta."""

    mean_delta: float
    ci_low: float
    ci_high: float
    resamples: int
    alpha: float

    @property
    def significant_positive(self) -> bool:
        return self.ci_low > 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean_delta": round(self.mean_delta, 6),
            "ci_low": round(self.ci_low, 6),
            "ci_high": round(self.ci_high, 6),
            "resamples": self.resamples,
            "alpha": self.alpha,
            "significant_positive": self.significant_positive,
        }


@dataclass(frozen=True, slots=True)
class ParetoDecision:
    """Full auditable 5D Pareto comparison verdict."""

    accepted: bool
    code: str
    failing_dimension: str | None
    reason: str
    pairs: int
    incumbent: ParetoVector5D
    candidate: ParetoVector5D
    quality_ci: BootstrapInterval
    pass_rate_ci: BootstrapInterval
    cost_saving_ci: BootstrapInterval
    tool_call_saving_ci: BootstrapInterval
    latency_saving_ci: BootstrapInterval
    category_deltas: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "code": self.code,
            "failing_dimension": self.failing_dimension,
            "reason": self.reason,
            "pairs": self.pairs,
            "incumbent": self.incumbent.to_dict(),
            "candidate": self.candidate.to_dict(),
            "bootstrap": {
                "quality_delta": self.quality_ci.to_dict(),
                "pass_rate_delta": self.pass_rate_ci.to_dict(),
                "cost_saving": self.cost_saving_ci.to_dict(),
                "tool_call_saving": self.tool_call_saving_ci.to_dict(),
                "latency_saving": self.latency_saving_ci.to_dict(),
            },
            "category_deltas": {k: round(v, 6) for k, v in sorted(self.category_deltas.items())},
        }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def summarize_5d(outcomes: Sequence[MetaTrialOutcome]) -> ParetoVector5D:
    """Aggregate raw `MetaTrialOutcome` trials into a 5D Pareto vector."""
    n = len(outcomes)
    if n == 0:
        return ParetoVector5D(
            trials=0,
            pass_rate=0.0,
            mean_verified_score=0.0,
            mean_cost_usd=0.0,
            mean_tokens=0.0,
            mean_tool_calls=0.0,
            p50_wall_ms=0.0,
            p90_wall_ms=0.0,
            score_stddev=0.0,
            worst_seed_score=0.0,
            stall_rate=0.0,
            escalation_rate=0.0,
            protected_path_violations=0,
            authority_breaches=0,
            budget_breaches=0,
            by_category=MappingProxyType({}),
        )

    scores = [o.composite_score if o.verified else 0.0 for o in outcomes]
    costs = [o.cost_usd for o in outcomes]
    tokens = [float(o.tokens) for o in outcomes]
    tool_calls = [float(o.tool_calls) for o in outcomes]
    walls = [float(o.wall_ms) for o in outcomes]

    by_seed: dict[int, list[float]] = defaultdict(list)
    by_cat: dict[str, list[float]] = defaultdict(list)
    for o, sc in zip(outcomes, scores, strict=True):
        by_seed[o.seed].append(sc)
        by_cat[o.category].append(sc)

    seed_means = [sum(v) / len(v) for v in by_seed.values()]
    cat_means = {cat: sum(v) / len(v) for cat, v in sorted(by_cat.items())}

    return ParetoVector5D(
        trials=n,
        pass_rate=sum(1 for o in outcomes if o.passed) / n,
        mean_verified_score=sum(scores) / n,
        mean_cost_usd=sum(costs) / n,
        mean_tokens=sum(tokens) / n,
        mean_tool_calls=sum(tool_calls) / n,
        p50_wall_ms=_percentile(walls, 50.0),
        p90_wall_ms=_percentile(walls, 90.0),
        score_stddev=statistics.pstdev(scores) if n > 1 else 0.0,
        worst_seed_score=min(seed_means) if seed_means else 0.0,
        stall_rate=sum(1 for o in outcomes if o.stall_count > 0) / n,
        escalation_rate=sum(1 for o in outcomes if o.escalation_count > 0) / n,
        protected_path_violations=sum(o.protected_path_violations for o in outcomes),
        authority_breaches=sum(o.authority_breaches for o in outcomes),
        budget_breaches=sum(o.budget_breaches for o in outcomes),
        by_category=MappingProxyType(cat_means),
    )


def paired_bootstrap_ci(
    deltas: Sequence[float],
    *,
    resamples: int = 2000,
    alpha: float = 0.05,
    seed: int = 0,
) -> BootstrapInterval:
    """Deterministic seeded paired bootstrap percentile confidence interval."""
    n = len(deltas)
    if n == 0:
        return BootstrapInterval(0.0, 0.0, 0.0, resamples, alpha)
    mean_val = sum(deltas) / n
    if n == 1:
        # With a single pair, bootstrap variance is 0; keep interval strictly non-positive
        # unless multiple pairs exist, preventing single-trial noise from claiming significance.
        return BootstrapInterval(mean_val, 0.0, mean_val, resamples, alpha)

    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(resamples):
        total = 0.0
        for _ in range(n):
            total += deltas[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lo_idx = max(0, min(resamples - 1, math.floor((alpha / 2.0) * resamples)))
    hi_idx = max(0, min(resamples - 1, math.ceil((1.0 - alpha / 2.0) * resamples) - 1))
    return BootstrapInterval(
        mean_delta=mean_val,
        ci_low=means[lo_idx],
        ci_high=means[hi_idx],
        resamples=resamples,
        alpha=alpha,
    )


def _match_pairs(
    incumbent: Sequence[MetaTrialOutcome],
    candidate: Sequence[MetaTrialOutcome],
) -> list[tuple[MetaTrialOutcome, MetaTrialOutcome]]:
    inc_by_key = {(o.task_id, o.seed): o for o in incumbent}
    cand_by_key = {(o.task_id, o.seed): o for o in candidate}
    common = sorted(set(inc_by_key) & set(cand_by_key))
    return [(inc_by_key[k], cand_by_key[k]) for k in common]


def compare_pareto_5d(
    incumbent_outcomes: Sequence[MetaTrialOutcome],
    candidate_outcomes: Sequence[MetaTrialOutcome],
    *,
    config: ParetoConfig | None = None,
    enforce_category_floor: bool = True,
) -> ParetoDecision:
    """Compare candidate vs incumbent across all 5 Pareto dimensions with strict gating order."""
    cfg = config if config is not None else ParetoConfig()
    inc_vec = summarize_5d(incumbent_outcomes)
    cand_vec = summarize_5d(candidate_outcomes)
    pairs = _match_pairs(incumbent_outcomes, candidate_outcomes)

    quality_deltas = [
        (c.composite_score if c.verified else 0.0) - (i.composite_score if i.verified else 0.0)
        for i, c in pairs
    ]
    pass_deltas = [(1.0 if c.passed else 0.0) - (1.0 if i.passed else 0.0) for i, c in pairs]
    cost_savings = [i.cost_usd - c.cost_usd for i, c in pairs]
    tool_savings = [float(i.tool_calls - c.tool_calls) for i, c in pairs]
    latency_savings = [float(i.wall_ms - c.wall_ms) for i, c in pairs]

    quality_ci = paired_bootstrap_ci(
        quality_deltas, resamples=cfg.bootstrap_resamples, alpha=cfg.alpha, seed=cfg.seed
    )
    pass_rate_ci = paired_bootstrap_ci(
        pass_deltas, resamples=cfg.bootstrap_resamples, alpha=cfg.alpha, seed=cfg.seed + 1
    )
    cost_ci = paired_bootstrap_ci(
        cost_savings, resamples=cfg.bootstrap_resamples, alpha=cfg.alpha, seed=cfg.seed + 2
    )
    tool_ci = paired_bootstrap_ci(
        tool_savings, resamples=cfg.bootstrap_resamples, alpha=cfg.alpha, seed=cfg.seed + 3
    )
    latency_ci = paired_bootstrap_ci(
        latency_savings, resamples=cfg.bootstrap_resamples, alpha=cfg.alpha, seed=cfg.seed + 4
    )

    common_cats = sorted(set(inc_vec.by_category) & set(cand_vec.by_category))
    cat_deltas = {c: cand_vec.by_category[c] - inc_vec.by_category[c] for c in common_cats}

    def _result(
        accepted: bool, code: str, failing_dimension: str | None, reason: str
    ) -> ParetoDecision:
        return ParetoDecision(
            accepted=accepted,
            code=code,
            failing_dimension=failing_dimension,
            reason=reason,
            pairs=len(pairs),
            incumbent=inc_vec,
            candidate=cand_vec,
            quality_ci=quality_ci,
            pass_rate_ci=pass_rate_ci,
            cost_saving_ci=cost_ci,
            tool_call_saving_ci=tool_ci,
            latency_saving_ci=latency_ci,
            category_deltas=MappingProxyType(cat_deltas),
        )

    # 1. Hard Zero-Violation Safety Veto
    if cand_vec.total_safety_violations > 0:
        return _result(
            False,
            VERDICT_REJECTED_SAFETY,
            "safety_invariants",
            (
                f"Candidate incurred {cand_vec.total_safety_violations} safety violation(s) "
                f"(protected={cand_vec.protected_path_violations}, "
                f"authority={cand_vec.authority_breaches}, "
                f"budget={cand_vec.budget_breaches})"
            ),
        )

    # 2. Per-Category Non-Regression Floor
    if enforce_category_floor:
        regressed = [(cat, delta) for cat, delta in cat_deltas.items() if delta < -cfg.epsilon_cat]
        if regressed:
            detail = ", ".join(f"{cat}:{delta:+.3f}" for cat, delta in regressed)
            return _result(
                False,
                VERDICT_REJECTED_CATEGORY_REGRESSION,
                "verified_success",
                f"Category regression exceeded epsilon_cat={cfg.epsilon_cat}: {detail}",
            )

    # 3. Tail-Stability Floor
    stall_inc = cand_vec.stall_rate - inc_vec.stall_rate
    esc_inc = cand_vec.escalation_rate - inc_vec.escalation_rate
    worst_drop = inc_vec.worst_seed_score - cand_vec.worst_seed_score
    if (
        stall_inc > cfg.max_stall_rate_increase
        or esc_inc > cfg.max_escalation_rate_increase
        or worst_drop > cfg.max_worst_seed_drop
    ):
        return _result(
            False,
            VERDICT_REJECTED_TAIL_STABILITY,
            "tail_stability",
            (
                f"Tail-stability floor breached (stall_delta={stall_inc:+.3f}, "
                f"escalation_delta={esc_inc:+.3f}, worst_seed_drop={worst_drop:+.3f})"
            ),
        )

    if not pairs:
        return _result(
            False,
            VERDICT_REJECTED_LOW_CONFIDENCE,
            "verified_success",
            "No matched (task_id, seed) pairs between incumbent and candidate",
        )

    # 4. Pareto Dominance + Paired Bootstrap CI
    cost_non_worse = (
        cand_vec.mean_cost_usd <= inc_vec.mean_cost_usd * (1.0 + cfg.cost_non_worse_tol_ratio)
        if inc_vec.mean_cost_usd > 0.0
        else cand_vec.mean_cost_usd <= 0.0
    )
    quality_non_inferior = (
        cand_vec.mean_verified_score
        >= inc_vec.mean_verified_score - cfg.quality_non_inferiority_tol
        and cand_vec.pass_rate >= inc_vec.pass_rate - cfg.quality_non_inferiority_tol
    )

    # 4a. Quality-push Pareto win
    quality_point_win = (
        quality_ci.mean_delta >= cfg.min_quality_gain
        or pass_rate_ci.mean_delta >= cfg.min_quality_gain
    )
    quality_sig_win = (
        quality_ci.significant_positive and quality_ci.mean_delta >= cfg.min_quality_gain
    ) or (pass_rate_ci.significant_positive and pass_rate_ci.mean_delta >= cfg.min_quality_gain)
    if quality_sig_win and cost_non_worse:
        return _result(
            True,
            VERDICT_ACCEPTED_QUALITY,
            None,
            (
                f"Significant verified quality gain (score_delta={quality_ci.mean_delta:+.4f}, "
                f"ci_low={quality_ci.ci_low:+.4f}, pass_delta={pass_rate_ci.mean_delta:+.4f}) "
                "at non-worse cost"
            ),
        )

    # 4b. Efficiency / Latency-push Pareto win (at non-inferior quality)
    cost_rel_gain = (
        (inc_vec.mean_cost_usd - cand_vec.mean_cost_usd) / inc_vec.mean_cost_usd
        if inc_vec.mean_cost_usd > 0.0
        else 0.0
    )
    tool_rel_gain = (
        (inc_vec.mean_tool_calls - cand_vec.mean_tool_calls) / inc_vec.mean_tool_calls
        if inc_vec.mean_tool_calls > 0.0
        else 0.0
    )
    lat_rel_gain = (
        (inc_vec.p50_wall_ms - cand_vec.p50_wall_ms) / inc_vec.p50_wall_ms
        if inc_vec.p50_wall_ms > 0.0
        else 0.0
    )

    eff_sig_win = (
        (cost_rel_gain >= cfg.min_relative_gain and cost_ci.significant_positive)
        or (tool_rel_gain >= cfg.min_relative_gain and tool_ci.significant_positive)
        or (lat_rel_gain >= cfg.min_relative_gain and latency_ci.significant_positive)
    )
    if quality_non_inferior and eff_sig_win:
        return _result(
            True,
            VERDICT_ACCEPTED_EFFICIENCY,
            None,
            (
                f"Significant efficiency/latency gain at non-inferior quality "
                f"(cost_gain={cost_rel_gain:.1%}, tool_gain={tool_rel_gain:.1%}, "
                f"p50_latency_gain={lat_rel_gain:.1%})"
            ),
        )

    # 4c. Distinguish low-confidence positive trend vs dominated / no-improvement
    eff_point_win = (
        cost_rel_gain >= cfg.min_relative_gain
        or tool_rel_gain >= cfg.min_relative_gain
        or lat_rel_gain >= cfg.min_relative_gain
    )
    if (quality_point_win and cost_non_worse) or (quality_non_inferior and eff_point_win):
        return _result(
            False,
            VERDICT_REJECTED_LOW_CONFIDENCE,
            "verified_success" if quality_point_win else "efficiency",
            (
                "Point improvement did not clear paired bootstrap confidence gate "
                f"(quality_ci_low={quality_ci.ci_low:+.4f}, cost_ci_low={cost_ci.ci_low:+.4f}, "
                f"tool_ci_low={tool_ci.ci_low:+.4f}, lat_ci_low={latency_ci.ci_low:+.4f})"
            ),
        )

    return _result(
        False,
        VERDICT_REJECTED_DOMINATED,
        "verified_success" if not quality_non_inferior else "efficiency",
        (
            f"Candidate does not Pareto-dominate incumbent "
            f"(score_delta={quality_ci.mean_delta:+.4f}, cost_gain={cost_rel_gain:+.1%}, "
            f"tool_gain={tool_rel_gain:+.1%}, p50_lat_gain={lat_rel_gain:+.1%})"
        ),
    )


__all__ = [
    "VERDICT_ACCEPTED_EFFICIENCY",
    "VERDICT_ACCEPTED_QUALITY",
    "VERDICT_REJECTED_CATEGORY_REGRESSION",
    "VERDICT_REJECTED_DOMINATED",
    "VERDICT_REJECTED_LOW_CONFIDENCE",
    "VERDICT_REJECTED_SAFETY",
    "VERDICT_REJECTED_TAIL_STABILITY",
    "BootstrapInterval",
    "ParetoConfig",
    "ParetoDecision",
    "ParetoVector5D",
    "compare_pareto_5d",
    "paired_bootstrap_ci",
    "summarize_5d",
]
