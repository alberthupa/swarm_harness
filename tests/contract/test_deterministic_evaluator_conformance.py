"""Contract & conformance tests for DeterministicVerifierAdapter and SnapshotReader."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarmh.adapters.evaluator_deterministic import (
    DeterministicVerifierAdapter,
    InProcessRunner,
    SubprocessRunner,
)
from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
from swarmh.adapters.workspace_git import GitWorkspaceAdapter
from swarmh.core.domain import (
    EvaluatorConfigValidator,
    SnapshotReader,
)
from tests.contract.evaluator_conformance import (
    EvaluatorFixtureBundle,
    make_eval_request,
    run_evaluator_conformance_suite,
)

pytestmark = pytest.mark.contract


def _build_conformance_bundle(tmp_path: Path, *, use_subprocess: bool) -> EvaluatorFixtureBundle:
    base_dir = tmp_path / "base"
    pass_dir = tmp_path / "pass"
    fail_dir = tmp_path / "fail"
    viol_dir = tmp_path / "viol"
    for d in (base_dir, pass_dir, fail_dir, viol_dir):
        (d / "tests").mkdir(parents=True, exist_ok=True)
        (d / "tests" / "spec.txt").write_text("immutable", encoding="utf-8")

    (base_dir / "result.json").write_text("{}", encoding="utf-8")
    (pass_dir / "result.json").write_text('{"answer": 42}', encoding="utf-8")
    (fail_dir / "result.json").write_text("{}", encoding="utf-8")
    (viol_dir / "result.json").write_text('{"answer": 42}', encoding="utf-8")
    (viol_dir / "tests" / "spec.txt").write_text("tampered", encoding="utf-8")

    profile = {
        "id": "conformance_profile",
        "version": 1,
        "allowed_paths": ["result.json"],
        "protected_paths": ["tests/**"],
        "artifact_checks": [
            {"id": "01_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "02_answer", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }
    runner = SubprocessRunner() if use_subprocess else InProcessRunner()
    adapter = DeterministicVerifierAdapter(
        evaluator_id="eval:deterministic",
        runner=runner,
        default_profile=profile,
    )
    return EvaluatorFixtureBundle(
        adapter=adapter,
        passing_request=make_eval_request(
            eval_id="eval-pass",
            run_id="r-conf",
            candidate_id="cand-pass",
            author_id="agent-1",
            base_dir=str(base_dir),
            candidate_dir=str(pass_dir),
        ),
        failing_request=make_eval_request(
            eval_id="eval-fail",
            run_id="r-conf",
            candidate_id="cand-fail",
            author_id="agent-1",
            base_dir=str(base_dir),
            candidate_dir=str(fail_dir),
        ),
        self_verify_request=make_eval_request(
            eval_id="eval-self",
            run_id="r-conf",
            candidate_id="cand-pass",
            author_id="agent-1",
            evaluator_id="agent-1",
            base_dir=str(base_dir),
            candidate_dir=str(pass_dir),
        ),
        protected_violation_request=make_eval_request(
            eval_id="eval-viol",
            run_id="r-conf",
            candidate_id="cand-viol",
            author_id="agent-1",
            base_dir=str(base_dir),
            candidate_dir=str(viol_dir),
        ),
    )


def test_deterministic_adapter_inprocess_conformance(tmp_path: Path) -> None:
    run_evaluator_conformance_suite(
        lambda: _build_conformance_bundle(tmp_path / "inproc", use_subprocess=False)
    )


def test_deterministic_adapter_subprocess_conformance(tmp_path: Path) -> None:
    run_evaluator_conformance_suite(
        lambda: _build_conformance_bundle(tmp_path / "subproc", use_subprocess=True)
    )


def test_deterministic_adapter_implements_config_validator() -> None:
    adapter = DeterministicVerifierAdapter()
    assert isinstance(adapter, EvaluatorConfigValidator)

    pinned = adapter.validate_config(
        {
            "evaluator_id": "eval:deterministic",
            "usage": "checkpoints_only",
            "profile": {
                "id": "p1",
                "version": 1,
                "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 1}],
            },
        }
    )
    assert pinned["usage"] == "checkpoints_only"
    assert len(str(pinned["spec_digest"])) == 64

    with pytest.raises(ValueError, match="usage"):
        adapter.validate_config({"evaluator_id": "eval:deterministic", "profile": {}})

    with pytest.raises(ValueError, match="artifact check"):
        adapter.validate_config(
            {
                "evaluator_id": "eval:deterministic",
                "usage": "both",
                "profile": {
                    "id": "run_only",
                    "version": 1,
                    "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 1}],
                },
            }
        )


def test_workspace_adapters_implement_snapshot_reader(tmp_path: Path) -> None:
    assert isinstance(FakeWorkspaceAdapter(tmp_path / "fake"), SnapshotReader)
    assert isinstance(GitWorkspaceAdapter(tmp_path / "git"), SnapshotReader)
