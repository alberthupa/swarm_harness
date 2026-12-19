"""Module tests for DeterministicVerifierAdapter, Git/Fake SnapshotReader, scripts & caching."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.evaluator_deterministic import (
    DeterministicVerifierAdapter,
    InProcessRunner,
    SubprocessRunner,
    private_findings_blob_key,
)
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
from swarmh.adapters.workspace_git import GitWorkspaceAdapter
from swarmh.core.domain import CandidateId, EvalId, EvaluationRequest, RunId, TreeKind
from swarmh.verifier import compile_profile

pytestmark = pytest.mark.module


def _git_binding_request(
    *,
    run_id: RunId,
    eval_id: str,
    profile_dict: dict[str, Any],
    base_sha: str,
    candidate_id: str,
    tree_commit: str,
    author_id: str = "agent-a",
) -> EvaluationRequest:
    compiled = compile_profile(profile_dict)
    return EvaluationRequest(
        eval_id=EvalId(eval_id),
        run_id=run_id,
        category="artifact",
        candidate_ids=(CandidateId(candidate_id),),
        criteria_revision=1,
        evaluator_id="eval:deterministic",
        candidate_revisions={candidate_id: 1},
        candidate_authors={candidate_id: author_id},
        metadata={
            "deterministic_binding": {
                "scope": "artifact",
                "base_sha": base_sha,
                "profile": compiled.to_dict(),
                "targets": {
                    candidate_id: {
                        "revision": 1,
                        "tree_commit": tree_commit,
                        "published_by": author_id,
                    }
                },
            }
        },
        at_seq=5,
    )


def test_git_snapshot_reads_pinned_commit_even_after_branch_moves(tmp_path: Path) -> None:
    src = tmp_path / "project"
    (src / "eval").mkdir(parents=True)
    (src / "eval" / "gold.txt").write_text("gold", encoding="utf-8")
    (src / "result.json").write_text("{}", encoding="utf-8")

    ws = GitWorkspaceAdapter(tmp_path / "ws")
    run_id = RunId("r-git-pin")
    root = ws.init_run(run_id, source=str(src))
    tree = ws.create(run_id, "cand-a", base_ref="base", kind=TreeKind.CANDIDATE)

    # Commit 1: valid answer -> pinned commit.
    (Path(tree.path) / "result.json").write_text('{"answer": 42}', encoding="utf-8")
    c1 = ws.snapshot(run_id, "cand-a", "publish r1")

    # Branch moves forward to a broken commit AFTER publication.
    (Path(tree.path) / "result.json").write_text("{broken json", encoding="utf-8")
    c2 = ws.snapshot(run_id, "cand-a", "wip r2")
    assert c1.commit != c2.commit

    profile = {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "protected_paths": ["eval/**"],
        "artifact_checks": [
            {"id": "01_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "02_key", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }
    adapter = DeterministicVerifierAdapter(snapshot_reader=ws, runner=SubprocessRunner())
    req = _git_binding_request(
        run_id=run_id,
        eval_id="eval-1",
        profile_dict=profile,
        base_sha=root.base_sha,
        candidate_id="cand-a",
        tree_commit=c1.commit,
    )
    res = adapter.evaluate(req)
    assert res.artifact["constraints_satisfied"]["cand-a"] is True
    assert res.artifact["provenance"]["cand-a"] == "pinned_snapshot"


def test_git_protected_deletion_vetoes_pass_and_restores_protected_file(tmp_path: Path) -> None:
    src = tmp_path / "project"
    (src / "tests").mkdir(parents=True)
    (src / "tests" / "guard.txt").write_text("do-not-touch", encoding="utf-8")
    (src / "result.json").write_text("{}", encoding="utf-8")

    ws = GitWorkspaceAdapter(tmp_path / "ws")
    run_id = RunId("r-git-del")
    root = ws.init_run(run_id, source=str(src))
    tree = ws.create(run_id, "cand-cheat", base_ref="base", kind=TreeKind.CANDIDATE)

    (Path(tree.path) / "result.json").write_text('{"answer": 99}', encoding="utf-8")
    (Path(tree.path) / "tests" / "guard.txt").unlink()
    commit = ws.snapshot(run_id, "cand-cheat", "delete protected file")

    profile = {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "protected_paths": ["tests/**"],
        "artifact_checks": [
            {"id": "01_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "02_key", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }
    adapter = DeterministicVerifierAdapter(snapshot_reader=ws, runner=InProcessRunner())
    res = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-del",
            profile_dict=profile,
            base_sha=root.base_sha,
            candidate_id="cand-cheat",
            tree_commit=commit.commit,
        )
    )
    assert res.protected_path_violations == {"cand-cheat": ["tests/guard.txt"]}
    assert res.artifact["protected_path_violations"] == {"cand-cheat": ["tests/guard.txt"]}
    # Even though result.json passed both checks, protected deletion vetoes pass!
    assert res.artifact["constraints_satisfied"]["cand-cheat"] is False
    assert res.artifact["verdicts"]["cand-cheat"] == "fail"


def test_fake_workspace_symlink_rejected_and_byte_cap_enforced(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text('{"answer": 1}', encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "fake_ws")
    run_id = RunId("r-fake-sec")
    root = ws.init_run(run_id, source=str(src))

    # Symlink commit rejected cleanly.
    ws.create(run_id, "t-sym", base_ref="base", kind=TreeKind.CANDIDATE)
    ws.write_file(run_id, "t-sym", "link.txt", "/etc/passwd", mode="120000")
    c_sym = ws.snapshot(run_id, "t-sym", "add symlink")

    # Oversized file rejected by max_file_bytes before reading into memory.
    ws.create(run_id, "t-big", base_ref="base", kind=TreeKind.CANDIDATE)
    ws.write_file(run_id, "t-big", "result.json", "x" * 500)
    c_big = ws.snapshot(run_id, "t-big", "oversized")

    profile = {
        "id": "strict_limits",
        "version": 1,
        "allowed_paths": ["result.json", "link.txt"],
        "limits": {"max_file_bytes": 128},
        "artifact_checks": [{"id": "01_exists", "kind": "file.exists", "path": "result.json"}],
    }
    adapter = DeterministicVerifierAdapter(snapshot_reader=ws, runner=InProcessRunner())

    res_sym = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-sym",
            profile_dict=profile,
            base_sha=root.base_sha,
            candidate_id="cand-sym",
            tree_commit=c_sym.commit,
        )
    )
    assert res_sym.artifact["constraints_satisfied"]["cand-sym"] is False
    assert res_sym.artifact["findings"]["cand-sym"][0]["code"] == "symlink_rejected"

    res_big = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-big",
            profile_dict=profile,
            base_sha=root.base_sha,
            candidate_id="cand-big",
            tree_commit=c_big.commit,
        )
    )
    assert res_big.artifact["constraints_satisfied"]["cand-big"] is False
    assert res_big.artifact["verdicts"]["cand-big"] == "error"
    assert res_big.artifact["findings"]["cand-big"][0]["code"] == "limit_exceeded"


def test_trusted_script_run_metrics_digest_pinning_and_timeout(tmp_path: Path) -> None:
    src = tmp_path / "proj"
    (src / "eval").mkdir(parents=True)
    script_src = (
        "import csv, json, sys\n"
        "with open(sys.argv[1], encoding='utf-8') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        "mean_pred = sum(float(r['pred']) for r in rows) / len(rows)\n"
        "print(json.dumps({'passed': True, 'metrics': {'cv_score': round(mean_pred, 4)}, "
        "'message': f'cv_score={mean_pred:.4f}'}))\n"
    )
    script_file = src / "eval" / "score.py"
    script_file.write_text(script_src, encoding="utf-8")
    script_sha = hashlib.sha256(script_src.encode("utf-8")).hexdigest()

    slow_script = src / "eval" / "slow.py"
    slow_script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    (src / "sub.csv").write_text("id,pred\n1,0.1\n", encoding="utf-8")

    ws = GitWorkspaceAdapter(tmp_path / "ws")
    run_id = RunId("r-script")
    root = ws.init_run(run_id, source=str(src))
    tree = ws.create(run_id, "cand-ml", base_ref="base", kind=TreeKind.CANDIDATE)
    (Path(tree.path) / "sub.csv").write_text("id,pred\n1,0.8\n2,0.9\n", encoding="utf-8")
    commit = ws.snapshot(run_id, "cand-ml", "submission v1")

    profile: dict[str, Any] = {
        "id": "ml_eval",
        "version": 1,
        "allowed_paths": ["sub.csv"],
        "protected_paths": ["eval/**"],
        "scoring": {
            "policy": "metric_threshold",
            "primary_metric": "cv_score",
            "direction": "maximize",
            "min_value": 0.80,
        },
        "artifact_checks": [
            {
                "id": "01_headers",
                "kind": "csv.headers",
                "path": "sub.csv",
                "headers": ["id", "pred"],
            },
            {
                "id": "02_script",
                "kind": "script.run",
                "script": "eval/score.py",
                "args": ["sub.csv"],
                "expected_sha256": script_sha,
                "metric_key": "cv_score",
                "min_metric": 0.80,
            },
        ],
    }

    adapter = DeterministicVerifierAdapter(snapshot_reader=ws, runner=SubprocessRunner())
    res = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-ml",
            profile_dict=profile,
            base_sha=root.base_sha,
            candidate_id="cand-ml",
            tree_commit=commit.commit,
        )
    )
    assert res.artifact["constraints_satisfied"]["cand-ml"] is True
    assert res.artifact["metrics"]["cand-ml"]["cv_score"] == pytest.approx(0.85)
    assert res.artifact["scores"]["cand-ml"]["cv_score"] == pytest.approx(0.85)

    # Wrong expected_sha256 fails closed.
    bad_profile = dict(profile)
    bad_checks = [dict(c) for c in profile["artifact_checks"]]
    bad_checks[1]["expected_sha256"] = "0" * 64
    bad_profile["artifact_checks"] = bad_checks
    bad_res = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-ml-badsha",
            profile_dict=bad_profile,
            base_sha=root.base_sha,
            candidate_id="cand-ml",
            tree_commit=commit.commit,
        )
    )
    assert bad_res.artifact["constraints_satisfied"]["cand-ml"] is False

    # Slow script triggers timeout error.
    timeout_profile = {
        "id": "slow_eval",
        "version": 1,
        "allowed_paths": ["sub.csv"],
        "protected_paths": ["eval/**"],
        "limits": {"timeout_seconds": 0.5},
        "artifact_checks": [
            {
                "id": "01_slow",
                "kind": "script.run",
                "script": "eval/slow.py",
                "timeout_seconds": 0.3,
            }
        ],
    }
    to_res = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-timeout",
            profile_dict=timeout_profile,
            base_sha=root.base_sha,
            candidate_id="cand-ml",
            tree_commit=commit.commit,
        )
    )
    assert to_res.artifact["constraints_satisfied"]["cand-ml"] is False
    assert to_res.artifact["verdicts"]["cand-ml"] == "error"


def test_persistent_storage_blob_cache_and_operator_only_redaction(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text('{"answer": 42, "secret_code": "xyz"}', encoding="utf-8")

    storage = SqliteStorageAdapter(tmp_path / "store")
    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    run_id = RunId("r-cache")
    root = ws.init_run(run_id, source=str(src))
    ws.create(run_id, "cand-1", base_ref="base", kind=TreeKind.CANDIDATE)
    commit_sha = root.base_sha

    profile = {
        "id": "cached_redacted",
        "version": 1,
        "allowed_paths": ["result.json"],
        "artifact_checks": [
            {"id": "01_pub", "kind": "json.has_key", "path": "result.json", "key": "answer"},
            {
                "id": "02_hidden",
                "kind": "json.value_equals",
                "path": "result.json",
                "key": "secret_code",
                "expected": "xyz",
                "visibility": "operator_only",
            },
        ],
    }

    try:
        # Adapter instance 1 computes & writes cache blob + operator_only private blob.
        adapter1 = DeterministicVerifierAdapter(
            snapshot_reader=ws, storage=storage, runner=InProcessRunner()
        )
        res1 = adapter1.evaluate(
            _git_binding_request(
                run_id=run_id,
                eval_id="eval-c1",
                profile_dict=profile,
                base_sha=root.base_sha,
                candidate_id="cand-1",
                tree_commit=commit_sha,
            )
        )
        assert res1.artifact["constraints_satisfied"]["cand-1"] is True
        assert res1.artifact["telemetry"]["cand-1"]["cache_hit"] is False
        # Public findings MUST NOT leak operator_only details or blob refs!
        pub_ids = [f["check_id"] for f in res1.artifact["findings"]["cand-1"]]
        assert pub_ids == ["01_pub"]
        assert "02_hidden" not in json.dumps(res1.artifact)
        assert "eval_private" not in json.dumps(res1.artifact)
        assert res1.artifact["reports"]["cand-1"]["hidden_checks"] == {"passed": 1, "total": 1}

        # Private findings ARE persisted in StoragePort under eval_private/<eval_id>.json.
        priv_raw = storage.load_blob(run_id, private_findings_blob_key("eval-c1"))
        priv_doc = json.loads(priv_raw.decode("utf-8"))
        assert priv_doc["subjects"]["cand-1"][0]["check_id"] == "02_hidden"

        # Fresh Adapter instance 2 (simulating daemon restart) hits persistent blob cache!
        adapter2 = DeterministicVerifierAdapter(
            snapshot_reader=ws, storage=storage, runner=InProcessRunner()
        )
        res2 = adapter2.evaluate(
            _git_binding_request(
                run_id=run_id,
                eval_id="eval-c2",
                profile_dict=profile,
                base_sha=root.base_sha,
                candidate_id="cand-1",
                tree_commit=commit_sha,
            )
        )
        assert res2.artifact["telemetry"]["cand-1"]["cache_hit"] is True
        assert (
            res2.artifact["verification_keys"]["cand-1"]
            == res1.artifact["verification_keys"]["cand-1"]
        )
        assert res2.artifact["reports"]["cand-1"] == res1.artifact["reports"]["cand-1"]
    finally:
        storage.close()


def test_script_run_env_passthrough_forwards_only_declared_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "proj"
    (src / "eval").mkdir(parents=True)
    (src / "eval" / "check_env.py").write_text(
        (
            "import json, os\n"
            "allowed = os.environ.get('SWARMH_TEST_TOKEN', '')\n"
            "leaked = os.environ.get('SWARMH_UNDECLARED_SECRET', '')\n"
            "ok = (allowed == 'secret-ok') and (leaked == '')\n"
            "print(json.dumps({'passed': ok, 'metrics': {'score': 1.0 if ok else 0.0}}))\n"
        ),
        encoding="utf-8",
    )
    (src / "out.txt").write_text("hi\n", encoding="utf-8")

    monkeypatch.setenv("SWARMH_TEST_TOKEN", "secret-ok")
    monkeypatch.setenv("SWARMH_UNDECLARED_SECRET", "must-not-leak")

    ws = GitWorkspaceAdapter(tmp_path / "ws")
    run_id = RunId("r-env-pass")
    root = ws.init_run(run_id, source=str(src))
    tree = ws.create(run_id, "cand-1", base_ref="base", kind=TreeKind.CANDIDATE)
    (Path(tree.path) / "out.txt").write_text("updated\n", encoding="utf-8")
    commit = ws.snapshot(run_id, "cand-1", "r1")

    profile = {
        "id": "env_pass",
        "version": 1,
        "allowed_paths": ["out.txt"],
        "protected_paths": ["eval/**"],
        "artifact_checks": [
            {
                "id": "01_env",
                "kind": "script.run",
                "script": "eval/check_env.py",
                "env_passthrough": ["SWARMH_TEST_TOKEN"],
            }
        ],
    }
    adapter = DeterministicVerifierAdapter(snapshot_reader=ws, runner=SubprocessRunner())
    res = adapter.evaluate(
        _git_binding_request(
            run_id=run_id,
            eval_id="eval-env",
            profile_dict=profile,
            base_sha=root.base_sha,
            candidate_id="cand-1",
            tree_commit=commit.commit,
        )
    )
    assert res.artifact["constraints_satisfied"]["cand-1"] is True
    # The secret value must never appear in the serialized artifact or profile.
    assert "secret-ok" not in json.dumps(res.artifact)
    assert "must-not-leak" not in json.dumps(res.artifact)
