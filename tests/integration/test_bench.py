"""M10-T4 integration: `swarmh bench` is reproducible, comparable and evidence-gated.

DoD (project.md M10): "bench runs reproducible and emits comparable records"; "Is bench
reproducible (same seed/base -> same records)?"; "Is every stored lesson backed by a verified
eval delta?".
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter
from swarmh.clients.cli.main import bench_argv, build_parser
from swarmh.clients.launcher import bench_command
from swarmh.core.daemon.bench import (
    BenchError,
    BenchRunner,
    format_summary,
    load_suite,
    run_bench,
)
from swarmh.core.domain import AdviceItem, IntakeAdvice
from swarmh.core.learning import is_verified_phase, plan_trials


@pytest.mark.integration
def test_bench_is_byte_reproducible(tmp_path: Path) -> None:
    suite = load_suite("bench_policy_ab").with_seeds([0, 1])
    first = run_bench(suite, out_dir=tmp_path / "a")
    second = run_bench(suite, out_dir=tmp_path / "b")
    assert first.records == second.records
    for name in ("bench.json", "records.csv"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()
    # In-memory and on-disk runs agree too.
    assert run_bench(suite).records == first.records


@pytest.mark.integration
def test_policy_a_vs_b_emits_comparable_records(tmp_path: Path) -> None:
    result = run_bench(load_suite("bench_policy_ab"), out_dir=tmp_path / "ab")
    records = result.records
    keys = {(r.task_id, r.seed) for r in records}
    # Every (task, seed) has exactly one record per arm, on the same base commit.
    for key in keys:
        pair = [r for r in records if (r.task_id, r.seed) == key]
        assert sorted(r.arm for r in pair) == ["A-truth", "B-vote"]
        assert len({r.base_commit for r in pair}) == 1
    cmp = result.comparison
    assert cmp.pairs == len(keys)
    assert cmp.treatment.arm == "A-truth" and cmp.baseline.arm == "B-vote"
    assert cmp.treatment.pass_rate > cmp.baseline.pass_rate
    assert cmp.improved_metric == "pass_rate"
    assert result.promotions == ()  # nothing was adopted, so nothing to promote
    data = json.loads((tmp_path / "ab" / "bench.json").read_text(encoding="utf-8"))
    assert data["bench_id"] == result.bench_id and len(data["records"]) == len(records)
    assert "A-truth" in format_summary(result)


@pytest.mark.integration
def test_rsi_vs_cold_start_learns_and_promotes_only_verified_items(tmp_path: Path) -> None:
    out = tmp_path / "rsi"
    target_path = tmp_path / "swarmhd-ledger.db"
    target = SqliteLedgerAdapter(target_path)
    try:
        result = run_bench(load_suite("bench_rsi_vs_cold"), out_dir=out, promote_into=target)
        assert [p.promotion_id for p in target.promotions()] == [
            p.promotion_id for p in result.promotions
        ]
    finally:
        target.close()

    cmp = result.comparison
    assert cmp.treatment.arm == "rsi"
    assert cmp.improved_metric is not None
    assert cmp.treatment.pass_rate >= cmp.baseline.pass_rate

    rsi = [r for r in result.records if r.arm == "rsi"]
    cold = [r for r in result.records if r.arm == "cold"]
    assert all(not r.adopted_refs() and not r.explored for r in cold)
    assert rsi[0].adopted_refs() == ()  # the first seed has no history to reuse
    assert any(r.adopted_refs() for r in rsi)

    adopted_by_passing = {ref for r in rsi if r.passed for ref in r.adopted_refs()}
    assert result.promotions
    assert {(p.kind, p.ref_id) for p in result.promotions} <= adopted_by_passing

    ledger = SqliteLedgerAdapter(out / "ledger.db")
    try:
        entries = {e.run_id: e for e in ledger.run_entries()}
        # Every stored lesson is backed by a verified evaluation transition of its source run.
        for lesson in ledger.lessons():
            basis = json.loads(lesson.verification_basis)
            src = entries[lesson.source_run_id]
            phase = next(p for p in src.phases if p.phase_index == basis["phase_index"])
            assert is_verified_phase(src, phase)
            assert set(basis["eval_ids"]) <= {e.eval_id for e in src.evaluations}
            assert phase.score_delta is not None and phase.score_delta > 0
            assert basis["score_delta"] == phase.score_delta
        # Every prior's evidence runs exist and are verified.
        for prior in ledger.priors():
            for run_id in json.loads(prior.evidence_run_ids):
                assert entries[run_id].run.verified
        promoted = {(p.kind, p.ref_id) for p in ledger.promotions()}
        assert {("prior", p.prior_id) for p in ledger.priors() if p.promoted} <= promoted
    finally:
        ledger.close()


@pytest.mark.integration
def test_unfieldable_suggestion_falls_back_without_claiming_exploration() -> None:
    """M10-check N3: a suggestion outside the suite's policies runs the arm's own policy, and
    the record must not say it explored or adopted anything."""
    suite = load_suite("bench_rsi_vs_cold")
    trial = next(t for t in plan_trials(suite) if t.arm.rsi)
    runner = BenchRunner(suite)
    try:
        for explore in (True, False):
            advice = IntakeAdvice(
                task_category="bugfix",
                seed=0,
                exploration_rate=1.0 if explore else 0.0,
                draw=0.5,
                explore=explore,
                items=(
                    AdviceItem(
                        kind="prior",
                        ref_id="prior:x",
                        mode="proposal",
                        summary="prior",
                        transition="hierarchy/delegation/weighted",
                    ),
                ),
                suggested_transition="hierarchy/delegation/weighted",
                suggested_ref="prior:x",
            )
            policy, adoptions, explored = runner._choose_policy(trial, advice)
            assert policy == suite.policies[trial.arm.policy]
            assert (adoptions, explored) == ([], False)
    finally:
        runner.close()


@pytest.mark.integration
def test_bench_output_directory_must_be_empty(tmp_path: Path) -> None:
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "old.txt").write_text("stale", encoding="utf-8")
    with pytest.raises(BenchError, match="not empty"):
        run_bench(load_suite("bench_policy_ab"), out_dir=tmp_path / "x")


@pytest.mark.integration
def test_swarm_bench_runs_as_its_own_process(tmp_path: Path) -> None:
    learning_home = tmp_path / "learning"
    args = build_parser().parse_args(
        [
            "--state-dir",
            str(tmp_path / "state"),
            "--learning-home",
            str(learning_home),
            "bench",
            "bench_policy_ab",
            "--seeds",
            "0",
            "--out",
            str(tmp_path / "out"),
            "--promote",
        ]
    )
    argv = bench_argv(args)
    assert argv[-2:] == ["--promote-into", str((learning_home / "ledger.db").resolve())]
    cmd = bench_command(argv)
    assert cmd[:3] == [sys.executable, "-m", "swarmh.core.daemon.bench"]
    done = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
    assert done.returncode == 0, done.stderr
    assert "A-truth" in done.stdout and "B-vote" in done.stdout
    assert (tmp_path / "out" / "bench.json").exists()

    bad = subprocess.run(
        bench_command([str(tmp_path / "missing.json")]),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert bad.returncode == 2 and "swarmh bench:" in bad.stderr
