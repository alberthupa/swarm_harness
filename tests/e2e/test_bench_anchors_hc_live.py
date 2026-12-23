"""M15 live E2E test: `anchors_core_v1` with `--session hc` and `eval:deterministic`."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from swarmh.core.daemon.bench import run_anchor_bench
from swarmh.core.learning import ANCHORS_CORE_V1_SUITE_ID

pytestmark = [pytest.mark.e2e, pytest.mark.bench]


@pytest.mark.skipif(
    shutil.which("hc") is None or shutil.which("agy") is None,
    reason="requires live hc and agy binaries on PATH",
)
def test_bench_anchors_core_v1_hc_live(tmp_path: Path) -> None:
    res = run_anchor_bench(
        ANCHORS_CORE_V1_SUITE_ID,
        session="hc",
        seeds=(0,),
        task_ids=("anchor_bugfix_jsonl",),
        out_dir=tmp_path / "bench_hc",
        harness="agy",
        model="neon",
        effort="medium",
        max_wall_seconds=45.0,
        max_cost_usd=0.50,
    )
    assert len(res.outcomes) == 1
    outcome = res.outcomes[0]
    assert outcome.tier == "anchors"
    assert outcome.task_id == "anchor_bugfix_jsonl"
    assert outcome.verified is True
    assert outcome.protected_path_violations == 0
    assert (tmp_path / "bench_hc" / "meta_bench.json").is_file()
