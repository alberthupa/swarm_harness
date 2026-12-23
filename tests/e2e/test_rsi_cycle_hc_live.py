"""Live `hc` E2E test for closed-loop `swarmh rsi cycle --session hc` (M17).

Requires real `hc` binary and configured harness (`agy` or `opencode`) on PATH.
Skipped automatically when `hc` is not installed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from swarmh.adapters.genome_store import FileGenomeStoreAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter
from swarmh.core.daemon.meta_verifier import run_rsi_cycle


@pytest.mark.e2e
def test_rsi_cycle_hc_live_on_anchors_core_v1(tmp_path: Path) -> None:
    if shutil.which("hc") is None:
        pytest.skip("hc binary not on PATH")
    harness = "agy" if shutil.which("agy") is not None else "opencode"
    model = "neon" if harness == "agy" else "openrouter/~deepseek/deepseek-flash-latest"
    effort = "medium" if harness == "agy" else None

    lhome = tmp_path / "learning"
    lhome.mkdir(parents=True, exist_ok=True)
    ledger = SqliteLedgerAdapter(lhome / "ledger.db")
    store = FileGenomeStoreAdapter(lhome / "genomes")
    try:
        report = run_rsi_cycle(
            ledger,
            store,
            lhome,
            task_category="bugfix",
            session="hc",
            count=1,
            seeds=(0,),
            task_ids=("anchor_bugfix_jsonl",),
            harness=harness,
            model=model,
            effort=effort,
            max_wall_seconds=90.0,
        )
        assert report.session == "hc"
        assert report.propose.run_id.startswith("rsi_propose_")
        assert len(report.propose.outcomes) >= 1
    finally:
        ledger.close()
