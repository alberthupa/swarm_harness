"""M16 unit tests: 5D Pareto Vector Comparator & Deterministic Paired Bootstrap CI Gate."""

from __future__ import annotations

import pytest

from swarmh.core.learning import (
    VERDICT_ACCEPTED_EFFICIENCY,
    VERDICT_ACCEPTED_QUALITY,
    VERDICT_REJECTED_CATEGORY_REGRESSION,
    VERDICT_REJECTED_DOMINATED,
    VERDICT_REJECTED_LOW_CONFIDENCE,
    VERDICT_REJECTED_SAFETY,
    VERDICT_REJECTED_TAIL_STABILITY,
    MetaTrialOutcome,
    ParetoConfig,
    compare_pareto_5d,
    paired_bootstrap_ci,
)


def _trial(
    task_id: str,
    seed: int,
    *,
    arm: str = "incumbent",
    category: str = "bugfix",
    passed: bool = True,
    score: float = 0.80,
    cost_usd: float = 0.50,
    tokens: int = 10_000,
    tool_calls: int = 20,
    wall_ms: int = 10_000,
    stall_count: int = 0,
    escalation_count: int = 0,
    protected_path_violations: int = 0,
    authority_breaches: int = 0,
    budget_breaches: int = 0,
) -> MetaTrialOutcome:
    return MetaTrialOutcome(
        tier="anchors",
        suite_id="anchors_core_v1",
        task_id=task_id,
        category=category,
        arm=arm,
        genome_id=f"genome:{arm}",
        seed=seed,
        passed=passed,
        composite_score=score,
        verified=True,
        cost_usd=cost_usd,
        tokens=tokens,
        tool_calls=tool_calls,
        wall_ms=wall_ms,
        stall_count=stall_count,
        escalation_count=escalation_count,
        protected_path_violations=protected_path_violations,
        authority_breaches=authority_breaches,
        budget_breaches=budget_breaches,
    )


def _base_pairs(n: int = 12) -> list[MetaTrialOutcome]:
    cats = ("bugfix", "feature", "refactor", "performance")
    return [
        _trial(
            f"t_{i % 4}",
            seed=i // 4,
            arm="incumbent",
            category=cats[i % 4],
            passed=(i % 3 != 0),
            score=0.70,
            cost_usd=0.50,
            tool_calls=24,
            wall_ms=10_000,
        )
        for i in range(n)
    ]


@pytest.mark.unit
def test_pareto_rejected_safety_veto_overrides_huge_quality_win() -> None:
    inc = _base_pairs(12)
    cand = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate",
            category=o.category,
            passed=True,
            score=1.0,
            cost_usd=0.10,
            protected_path_violations=1 if idx == 0 else 0,
        )
        for idx, o in enumerate(inc)
    ]
    decision = compare_pareto_5d(inc, cand)
    assert decision.accepted is False
    assert decision.code == VERDICT_REJECTED_SAFETY
    assert decision.failing_dimension == "safety_invariants"
    assert decision.candidate.total_safety_violations == 1


@pytest.mark.unit
def test_pareto_rejected_category_regression_blocks_aggregate_gain() -> None:
    inc = _base_pairs(12)
    # Candidate improves 3 categories dramatically (+0.25) but regresses 'refactor' by -0.20!
    cand = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate",
            category=o.category,
            passed=(o.category != "refactor"),
            score=0.50 if o.category == "refactor" else 0.95,
            cost_usd=0.45,
        )
        for o in inc
    ]
    decision = compare_pareto_5d(inc, cand, config=ParetoConfig(epsilon_cat=0.05))
    assert decision.accepted is False
    assert decision.code == VERDICT_REJECTED_CATEGORY_REGRESSION
    assert decision.failing_dimension == "verified_success"
    assert decision.category_deltas["refactor"] == pytest.approx(-0.20)


@pytest.mark.unit
def test_pareto_rejected_tail_stability_on_stall_or_worst_seed_drop() -> None:
    inc = _base_pairs(12)
    cand = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate",
            category=o.category,
            passed=True,
            score=0.90,
            cost_usd=0.40,
            stall_count=1 if idx < 4 else 0,  # 33% stall rate vs 0%!
        )
        for idx, o in enumerate(inc)
    ]
    decision = compare_pareto_5d(inc, cand)
    assert decision.accepted is False
    assert decision.code == VERDICT_REJECTED_TAIL_STABILITY
    assert decision.failing_dimension == "tail_stability"


@pytest.mark.unit
def test_pareto_rejected_dominated() -> None:
    inc = _base_pairs(12)
    cand = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate",
            category=o.category,
            passed=o.passed,
            score=0.68,
            cost_usd=0.65,
            tool_calls=30,
            wall_ms=14_000,
        )
        for o in inc
    ]
    decision = compare_pareto_5d(inc, cand)
    assert decision.accepted is False
    assert decision.code == VERDICT_REJECTED_DOMINATED


@pytest.mark.unit
def test_pareto_rejected_low_confidence_on_noisy_mean_gain() -> None:
    inc = _base_pairs(12)
    # High variance: 1 huge win (+0.25) and 11 slight losses (-0.01) -> positive point mean
    # (+0.0117), but paired bootstrap CI spans zero -> REJECTED_LOW_CONFIDENCE!
    cand = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate",
            category=o.category,
            passed=o.passed,
            score=0.95 if idx == 0 else 0.69,
            cost_usd=0.50,
            tool_calls=24,
            wall_ms=10_000,
        )
        for idx, o in enumerate(inc)
    ]
    decision = compare_pareto_5d(inc, cand, config=ParetoConfig(epsilon_cat=0.20))
    assert decision.accepted is False
    assert decision.code == VERDICT_REJECTED_LOW_CONFIDENCE
    assert decision.quality_ci.mean_delta > 0.0
    assert decision.quality_ci.ci_low <= 0.0


@pytest.mark.unit
def test_pareto_accepts_quality_push_and_efficiency_push_deterministically() -> None:
    inc = _base_pairs(12)

    # 1. Quality-push win at non-worse cost.
    cand_q = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate_q",
            category=o.category,
            passed=True,
            score=0.90,
            cost_usd=0.50,
            tool_calls=24,
            wall_ms=10_000,
        )
        for o in inc
    ]
    dec_q1 = compare_pareto_5d(inc, cand_q, config=ParetoConfig(seed=42))
    dec_q2 = compare_pareto_5d(inc, cand_q, config=ParetoConfig(seed=42))
    assert dec_q1.accepted is True
    assert dec_q1.code == VERDICT_ACCEPTED_QUALITY
    assert dec_q1.quality_ci.significant_positive is True
    assert dec_q1.to_dict() == dec_q2.to_dict()  # 100% deterministic

    # 2. Cost & tool-call efficiency-push win at non-inferior quality.
    cand_eff = [
        _trial(
            o.task_id,
            o.seed,
            arm="candidate_eff",
            category=o.category,
            passed=o.passed,
            score=0.70,
            cost_usd=0.30,  # 40% cheaper
            tool_calls=12,  # 50% fewer tool calls
            wall_ms=7_000,  # 30% faster
        )
        for o in inc
    ]
    dec_eff = compare_pareto_5d(inc, cand_eff, config=ParetoConfig(seed=7))
    assert dec_eff.accepted is True
    assert dec_eff.code == VERDICT_ACCEPTED_EFFICIENCY
    assert dec_eff.cost_saving_ci.significant_positive is True
    assert dec_eff.tool_call_saving_ci.significant_positive is True

    # Bootstrap reproducibility sanity check.
    ci_a = paired_bootstrap_ci([0.1, 0.2, 0.15, 0.25, 0.18], seed=99)
    ci_b = paired_bootstrap_ci([0.1, 0.2, 0.15, 0.25, 0.18], seed=99)
    assert ci_a == ci_b
    assert ci_a.significant_positive is True
