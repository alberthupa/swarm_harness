"""M10-T4 unit tests: bench suite parsing, trial plan, simulation, comparison, promotion."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from swarm_harness.core.learning import (
    BenchRecord,
    BenchSuite,
    BenchSuiteError,
    compare,
    plan_trials,
    promotions_for,
    simulate_candidates,
)
from swarm_harness.presets import available_bench_suites, load_bench_suite


def _suite() -> dict[str, Any]:
    return load_bench_suite("bench_policy_ab")


def test_shipped_suites_parse() -> None:
    for name in available_bench_suites():
        suite = BenchSuite.from_dict(load_bench_suite(name))
        assert suite.baseline != suite.treatment
        assert len(plan_trials(suite)) == len(suite.seeds) * len(suite.tasks) * len(suite.arms)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.pop("policies"), "missing 'policies'"),
        (lambda d: d.update(arms=d["arms"][:1]), "at least two arms"),
        (lambda d: d["arms"][0].update(policy="nope"), "unknown policy"),
        (lambda d: d.update(seeds=[1, 1]), "distinct"),
        (lambda d: d.update(compare={"baseline": "A-truth", "treatment": "A-truth"}), "differ"),
        (lambda d: d["policies"][0]["agents"].append(d["policies"][0]["agents"][0]), "duplicate"),
        (lambda d: d["tasks"].append(copy.deepcopy(d["tasks"][0])), "task ids must be unique"),
    ],
)
def test_suite_validation(mutate: Any, message: str) -> None:
    data = _suite()
    mutate(data)
    with pytest.raises(BenchSuiteError, match=message):
        BenchSuite.from_dict(data)


def test_bench_id_is_a_content_address() -> None:
    a = BenchSuite.from_dict(_suite())
    assert a.bench_id == BenchSuite.from_dict(_suite()).bench_id
    assert a.bench_id != a.with_seeds([9]).bench_id
    assert a.bench_id.startswith("policy-ab-")


def test_plan_is_seed_major_and_run_ids_are_stable() -> None:
    suite = BenchSuite.from_dict(_suite()).with_seeds([3, 4])
    trials = plan_trials(suite)
    assert [t.seed for t in trials[:4]] == [3, 3, 3, 3]
    assert [t.arm.name for t in trials[:2]] == ["A-truth", "B-vote"]
    assert trials[0].run_id == f"bench-{suite.bench_id}-parser-speedup-A-truth-s3"
    assert [t.index for t in trials] == list(range(len(trials)))


def test_simulation_is_deterministic_and_paired_across_arms() -> None:
    suite = BenchSuite.from_dict(_suite())
    task = suite.tasks[0]
    truth = suite.policies["truth"].agents
    vote = suite.policies["vote"].agents
    a = simulate_candidates(task, 1, truth)
    assert a == simulate_candidates(task, 1, truth)
    assert a == simulate_candidates(task, 1, vote)  # same roster, same seed: same candidates
    assert a != simulate_candidates(task, 2, truth)
    assert all(0.0 <= c.composite <= 1.0 for c in a)


def _rec(
    arm: str,
    seed: int,
    *,
    passed: bool,
    score: float,
    cost: float = 0.1,
    adopted: list[str] | None = None,
) -> BenchRecord:
    return BenchRecord(
        bench_id="b",
        trial=0,
        task_id="t",
        task_category="bugfix",
        arm=arm,
        seed=seed,
        base_commit="c",
        run_id=f"r-{arm}-{seed}",
        policy="p",
        transition="a/b/c",
        rsi=arm == "rsi",
        explored=False,
        adopted=json.dumps(adopted or []),
        outcome="accepted",
        passed=passed,
        score=score if passed else 0.0,
        constraints_ok=passed,
        cost_usd=cost,
        tokens=10,
        wall_ms=5,
    )


def test_comparison_and_pass_rate_promotion() -> None:
    records = [
        _rec("cold", 0, passed=False, score=0.9),
        _rec("cold", 1, passed=True, score=0.7),
        _rec("rsi", 0, passed=True, score=0.8, adopted=["prior:p1", "lesson:l1"]),
        _rec("rsi", 1, passed=True, score=0.7, adopted=["prior:p2"]),
    ]
    cmp = compare(records, "cold", "rsi")
    assert (cmp.baseline.pass_rate, cmp.treatment.pass_rate) == (0.5, 1.0)
    assert cmp.improved_metric == "pass_rate"
    assert cmp.paired_score_delta == pytest.approx(0.4)
    promos = promotions_for("b", cmp, records)
    assert {(p.kind, p.ref_id) for p in promos} == {
        ("prior", "p1"),
        ("lesson", "l1"),
        ("prior", "p2"),
    }
    assert all(p.metric == "pass_rate" and p.delta == pytest.approx(0.5) for p in promos)


def test_score_per_dollar_promotion_needs_equal_pass_rate() -> None:
    cheaper = [
        _rec("cold", 0, passed=True, score=0.8, cost=0.4),
        _rec("rsi", 0, passed=True, score=0.8, cost=0.1, adopted=["prior:p"]),
    ]
    cmp = compare(cheaper, "cold", "rsi")
    assert cmp.improved_metric == "score_per_usd"
    assert len(promotions_for("b", cmp, cheaper)) == 1

    worse = [
        _rec("cold", 0, passed=True, score=0.8, cost=0.4),
        _rec("cold", 1, passed=True, score=0.8, cost=0.4),
        _rec("rsi", 0, passed=True, score=0.8, cost=0.01, adopted=["prior:p"]),
        _rec("rsi", 1, passed=False, score=0.0, cost=0.01),
    ]
    cmp = compare(worse, "cold", "rsi")
    assert cmp.improved_metric is None  # cheaper but fails more: no promotion
    assert promotions_for("b", cmp, worse) == ()


def test_only_items_adopted_by_passing_treatment_runs_are_promoted() -> None:
    records = [
        _rec("cold", 0, passed=False, score=0.0),
        _rec("rsi", 0, passed=True, score=0.8, adopted=["prior:good"]),
        _rec("rsi", 1, passed=False, score=0.0, adopted=["prior:bad"]),
        _rec("cold", 1, passed=False, score=0.0),
    ]
    promos = promotions_for("b", compare(records, "cold", "rsi"), records)
    assert [p.ref_id for p in promos] == ["good"]


def test_min_improvement_threshold() -> None:
    records = [
        _rec("cold", 0, passed=True, score=0.8, cost=0.10),
        _rec("rsi", 0, passed=True, score=0.8, cost=0.095, adopted=["prior:p"]),
    ]
    assert compare(records, "cold", "rsi").improved_metric == "score_per_usd"
    assert compare(records, "cold", "rsi", min_improvement=0.1).improved_metric is None
