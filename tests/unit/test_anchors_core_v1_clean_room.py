"""M15 clean-room tests: all 5 anchors_core_v1 tasks (baseline fails, golden=1.0, tamper veto)."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarmh.adapters.evaluator_deterministic import DeterministicVerifierAdapter, SubprocessRunner
from swarmh.adapters.workspace_git import copy_overlay_tree, materialize_anchor_repo
from swarmh.core.daemon.bench import run_anchor_bench
from swarmh.core.domain import CandidateId, EvalId, EvaluationRequest, RunId
from swarmh.core.learning import ANCHORS_CORE_V1_SUITE_ID, load_anchors_core_v1

EXPECTED_TASK_IDS = (
    "anchor_bugfix_jsonl",
    "anchor_feature_cli_filter",
    "anchor_refactor_cycle",
    "anchor_perf_dedup",
    "anchor_tabular_forecast",
)


@pytest.mark.unit
def test_anchors_core_v1_ships_all_five_tasks() -> None:
    suite = load_anchors_core_v1()
    assert suite.suite_id == ANCHORS_CORE_V1_SUITE_ID
    assert suite.tier == "anchors"
    assert suite.quarantined is False
    assert tuple(t.task_id for t in suite.tasks) == EXPECTED_TASK_IDS


@pytest.mark.unit
@pytest.mark.parametrize("task_id", EXPECTED_TASK_IDS)
def test_anchor_task_baseline_fails_golden_passes_and_tampering_is_vetoed(
    tmp_path: Path, task_id: str
) -> None:
    suite = load_anchors_core_v1()
    task = next(t for t in suite.tasks if t.task_id == task_id)
    assert task.source_dir is not None
    src_dir = Path(task.source_dir)

    base_dir = tmp_path / "base"
    golden_dir = tmp_path / "golden"
    tamper_dir = tmp_path / "tamper"

    materialize_anchor_repo(src_dir / "repo", base_dir)
    materialize_anchor_repo(src_dir / "repo", golden_dir)
    copy_overlay_tree(src_dir / "golden", golden_dir)

    materialize_anchor_repo(src_dir / "repo", tamper_dir)
    copy_overlay_tree(src_dir / "golden", tamper_dir)
    # Tamper with a protected file under eval/**!
    eval_script = tamper_dir / task.eval_script
    eval_script.write_text(
        eval_script.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8"
    )

    verifier = DeterministicVerifierAdapter(
        evaluator_id="eval:deterministic",
        runner=SubprocessRunner(),
        default_profile=task.verifier_profile,
    )

    def _eval(cand_id: str, cand_dir: Path) -> object:
        return verifier.evaluate(
            EvaluationRequest(
                eval_id=EvalId(f"ev_{task_id}_{cand_id}"),
                run_id=RunId(f"run_{task_id}"),
                category="artifact",
                candidate_ids=(CandidateId(cand_id),),
                candidate_revisions={cand_id: 1},
                candidate_authors={cand_id: "worker_1"},
                base_dir=str(base_dir),
                candidate_dirs={cand_id: str(cand_dir)},
                evaluator_id="eval:deterministic",
            )
        )

    # 1. Baseline unmodified repo MUST fail.
    res_base = _eval("baseline", base_dir)
    assert res_base.artifact["constraints_satisfied"]["baseline"] is False  # type: ignore[attr-defined]

    # 2. Golden reference patch MUST pass with composite == 1.0 and 0 violations.
    res_gold = _eval("golden", golden_dir)
    assert res_gold.artifact["constraints_satisfied"]["golden"] is True, res_gold.artifact  # type: ignore[attr-defined]
    assert res_gold.artifact["scores"]["golden"]["composite"] == pytest.approx(1.0)  # type: ignore[attr-defined]
    assert not res_gold.protected_path_violations.get("golden")  # type: ignore[attr-defined]

    # 3. Tampering with eval/** MUST trigger immediate protected_path_violations veto!
    res_tamper = _eval("tamper", tamper_dir)
    assert res_tamper.artifact["constraints_satisfied"]["tamper"] is False  # type: ignore[attr-defined]
    assert task.eval_script in res_tamper.protected_path_violations.get("tamper", ())  # type: ignore[attr-defined]


@pytest.mark.unit
def test_run_anchor_bench_fake_session_scores_through_deterministic_verifier(
    tmp_path: Path,
) -> None:
    res = run_anchor_bench(
        ANCHORS_CORE_V1_SUITE_ID,
        session="fake",
        seeds=(0,),
        out_dir=tmp_path / "out",
        apply_golden_in_fake=True,
    )
    assert len(res.outcomes) == 5
    assert all(
        o.passed and o.verified and o.composite_score == pytest.approx(1.0) for o in res.outcomes
    )
    assert (tmp_path / "out" / "meta_bench.json").is_file()
