"""Unit tests for all built-in checks, scoring policies, script executor, and determinism."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping

import pytest

from swarmh.verifier import (
    CanonicalReport,
    CommandResult,
    InMemorySnapshotView,
    RunFacts,
    compile_profile,
    sha256_bytes,
    verify_artifact,
    verify_run,
)

pytestmark = pytest.mark.unit


class _FakeScriptExecutor:
    def __init__(self, result: CommandResult) -> None:
        self._result = result
        self.calls: list[tuple[str, tuple[str, ...], bool]] = []

    def execute(
        self,
        script_path: str,
        args: tuple[str, ...],
        env: Mapping[str, str],
        timeout_seconds: float,
        *,
        expected_sha256: str | None = None,
        allow_network: bool = False,
        env_passthrough: tuple[str, ...] = (),
    ) -> CommandResult:
        del env, timeout_seconds, expected_sha256, env_passthrough
        self.calls.append((script_path, args, allow_network))
        return self._result


def test_filesystem_json_text_markdown_csv_checks_end_to_end() -> None:
    payload_bytes = json.dumps(
        {"title": "Model v3", "items": ["a", "b", "c"], "cv_auc": 0.875, "meta": {"ok": True}}
    ).encode("utf-8")
    csv_text = "id,pred\n1,0.12\n2,0.88\n3,0.55\n"
    md_text = "# Summary\nResults look solid.\n## Metrics\nAUC is 0.875.\n"
    notes_text = "line1\nSCORE=0.875\nline3\n"

    snap = InMemorySnapshotView(
        {
            "out/result.json": payload_bytes,
            "out/submission.csv": csv_text,
            "out/report.md": md_text,
            "out/notes.txt": notes_text,
        }
    )

    profile = compile_profile(
        {
            "id": "multi_format",
            "version": 1,
            "allowed_paths": ["out/**"],
            "artifact_checks": [
                {"id": "01_exists", "kind": "file.exists", "path": "out/result.json"},
                {"id": "02_nonempty", "kind": "file.non_empty", "path": "out/result.json"},
                {
                    "id": "03_maxsize",
                    "kind": "file.max_bytes",
                    "path": "out/result.json",
                    "max_bytes": 4096,
                },
                {
                    "id": "04_hash",
                    "kind": "file.hash_match",
                    "path": "out/result.json",
                    "sha256": sha256_bytes(payload_bytes),
                },
                {"id": "05_json", "kind": "json.valid", "path": "out/result.json"},
                {
                    "id": "06_haskey",
                    "kind": "json.has_key",
                    "path": "out/result.json",
                    "key": "meta.ok",
                },
                {
                    "id": "07_title",
                    "kind": "json.nonempty_string",
                    "path": "out/result.json",
                    "key": "title",
                },
                {
                    "id": "08_items",
                    "kind": "json.array_length",
                    "path": "out/result.json",
                    "key": "items",
                    "length": 3,
                },
                {
                    "id": "09_eq",
                    "kind": "json.value_equals",
                    "path": "out/result.json",
                    "key": "meta.ok",
                    "expected": True,
                },
                {
                    "id": "10_range",
                    "kind": "json.numeric_range",
                    "path": "out/result.json",
                    "key": "cv_auc",
                    "min": 0.5,
                    "max": 1.0,
                },
                {
                    "id": "11_schema",
                    "kind": "json.schema_subset",
                    "path": "out/result.json",
                    "schema": {
                        "type": "object",
                        "required": ["title", "items"],
                        "properties": {"title": {"type": "string"}, "items": {"type": "array"}},
                    },
                },
                {
                    "id": "12_contains",
                    "kind": "text.contains",
                    "path": "out/notes.txt",
                    "substring": "SCORE=0.875",
                },
                {
                    "id": "13_regex",
                    "kind": "text.regex_match",
                    "path": "out/notes.txt",
                    "pattern": r"^SCORE=0\.\d+$",
                },
                {
                    "id": "14_lines",
                    "kind": "text.line_count",
                    "path": "out/notes.txt",
                    "exact_lines": 3,
                },
                {
                    "id": "15_md_h",
                    "kind": "markdown.required_headings",
                    "path": "out/report.md",
                    "headings": ["Summary", "Metrics"],
                },
                {
                    "id": "16_md_ne",
                    "kind": "markdown.no_empty_sections",
                    "path": "out/report.md",
                },
                {
                    "id": "17_csv_h",
                    "kind": "csv.headers",
                    "path": "out/submission.csv",
                    "headers": ["id", "pred"],
                },
                {
                    "id": "18_csv_rows",
                    "kind": "csv.row_count",
                    "path": "out/submission.csv",
                    "exact": 3,
                },
                {
                    "id": "19_csv_uniq",
                    "kind": "csv.unique_column",
                    "path": "out/submission.csv",
                    "column": "id",
                },
                {
                    "id": "20_csv_nonull",
                    "kind": "csv.no_nulls",
                    "path": "out/submission.csv",
                },
                {
                    "id": "21_csv_range",
                    "kind": "csv.numeric_range",
                    "path": "out/submission.csv",
                    "column": "pred",
                    "min": 0.0,
                    "max": 1.0,
                },
            ],
        }
    )

    report = verify_artifact(profile, snap)
    assert report.verdict == "pass"
    assert report.score_bps == 10_000
    assert report.required_passed == 21
    assert report.required_total == 21
    assert report.metrics["cv_auc"] == 0.875
    assert report.cacheable is True
    # Round-trip canonical dict preserves exact bytes.
    assert CanonicalReport.from_dict(report.to_dict()).canonical_bytes() == report.canonical_bytes()


def test_csv_failure_modes_detect_duplicates_nulls_and_out_of_range() -> None:
    snap = InMemorySnapshotView({"sub.csv": "id,pred\n1,0.5\n1,NaN\n3,1.5\n"})
    profile = compile_profile(
        {
            "id": "csv_bad",
            "version": 1,
            "artifact_checks": [
                {"id": "c1", "kind": "csv.unique_column", "path": "sub.csv", "column": "id"},
                {"id": "c2", "kind": "csv.no_nulls", "path": "sub.csv"},
                {
                    "id": "c3",
                    "kind": "csv.numeric_range",
                    "path": "sub.csv",
                    "column": "pred",
                    "min": 0.0,
                    "max": 1.0,
                },
            ],
        }
    )
    report = verify_artifact(profile, snap)
    assert report.verdict == "fail"
    assert report.score_bps == 0
    by_id = {f.check_id: f for f in report.findings}
    assert by_id["c1"].code == "duplicate_values"
    assert by_id["c1"].evidence["duplicate_rows"] == (3,)
    assert by_id["c2"].code == "null_values_found"
    assert by_id["c3"].code == "numeric_range_violation"


def test_protected_path_violation_vetoes_pass_and_changes_verification_key() -> None:
    snap = InMemorySnapshotView({"result.json": '{"answer": 42}'})
    profile = compile_profile(
        {
            "id": "answer",
            "version": 1,
            "allowed_paths": ["result.json"],
            "artifact_checks": [
                {"id": "valid", "kind": "json.valid", "path": "result.json"},
                {"id": "has", "kind": "json.has_key", "path": "result.json", "key": "answer"},
            ],
        }
    )
    clean = verify_artifact(profile, snap)
    cheated = verify_artifact(profile, snap, protected_path_violations=("tests/test_eval.py",))
    assert clean.verdict == "pass"
    assert cheated.verdict == "fail"
    assert cheated.protected_path_violations == ("tests/test_eval.py",)
    assert clean.verification_key != cheated.verification_key


def test_run_checks_evaluate_facts_and_ignore_through_seq_in_digest() -> None:
    profile = compile_profile(
        {
            "id": "run_only",
            "version": 1,
            "run_checks": [
                {"id": "pubs", "kind": "run.min_publishers", "min": 2},
                {"id": "hyps", "kind": "count.min", "field": "hypotheses", "min": 3},
            ],
        }
    )
    rep1 = verify_run(
        profile,
        RunFacts(phase="peer_review", publishers=2, hypotheses=3, through_seq=10),
    )
    rep2 = verify_run(
        profile,
        RunFacts(phase="peer_review", publishers=2, hypotheses=3, through_seq=25),
    )
    assert rep1.verdict == "pass"
    assert rep1.canonical_bytes() == rep2.canonical_bytes()

    failing = verify_run(profile, RunFacts(phase="framing", publishers=1, hypotheses=1))
    assert failing.verdict == "fail"
    assert failing.score_bps == 0


def test_script_run_check_with_metrics_thresholds_and_network_cacheability() -> None:
    snap = InMemorySnapshotView({"out/sub.csv": "id,y\n1,0.9\n"})
    profile = compile_profile(
        {
            "id": "leaderboard",
            "version": 1,
            "allowed_paths": ["out/**"],
            "protected_paths": ["eval/**"],
            "scoring": {
                "policy": "metric_threshold",
                "primary_metric": "lb_score",
                "direction": "maximize",
                "min_value": 0.85,
            },
            "artifact_checks": [
                {"id": "01_csv", "kind": "file.exists", "path": "out/sub.csv"},
                {
                    "id": "02_score",
                    "kind": "script.run",
                    "script": "eval/check_lb.py",
                    "args": ["out/sub.csv"],
                    "metric_key": "lb_score",
                    "min_metric": 0.85,
                    "allow_network": True,
                },
            ],
        }
    )

    # Without executor -> deterministic error, non-cacheable due to allow_network=True.
    no_exec = verify_artifact(profile, snap)
    assert no_exec.verdict == "error"
    assert no_exec.cacheable is False
    assert {f.check_id: f.code for f in no_exec.findings}["02_score"] == "executor_unavailable"

    # With fake executor returning passing leaderboard metric.
    executor = _FakeScriptExecutor(
        CommandResult(
            exit_code=0,
            stdout=json.dumps(
                {
                    "passed": True,
                    "metrics": {"lb_score": 0.881, "cv_auc": 0.879},
                    "message": "Climbed leaderboard to 0.881",
                }
            ),
            script_digest="a" * 64,
        )
    )
    passed = verify_artifact(profile, snap, command_executor=executor)
    assert passed.verdict == "pass"
    assert passed.metrics["lb_score"] == 0.881
    assert passed.metrics["cv_auc"] == 0.879
    assert passed.cacheable is False
    assert executor.calls == [("eval/check_lb.py", ("out/sub.csv",), True)]

    # Below threshold -> fails both check and metric_threshold policy.
    low_exec = _FakeScriptExecutor(
        CommandResult(
            exit_code=0,
            stdout=json.dumps({"passed": True, "metrics": {"lb_score": 0.72}}),
        )
    )
    failed = verify_artifact(profile, snap, command_executor=low_exec)
    assert failed.verdict == "fail"
    assert failed.metrics["lb_score"] == 0.72


def test_weighted_threshold_scoring_policy() -> None:
    snap = InMemorySnapshotView({"a.txt": "hello"})
    profile = compile_profile(
        {
            "id": "weighted",
            "version": 1,
            "scoring": {"policy": "weighted_threshold", "pass_threshold_bps": 7000},
            "artifact_checks": [
                {
                    "id": "req",
                    "kind": "file.exists",
                    "path": "a.txt",
                    "required": True,
                    "weight_bps": 8000,
                },
                {
                    "id": "opt",
                    "kind": "file.exists",
                    "path": "b.txt",
                    "required": False,
                    "weight_bps": 2000,
                },
            ],
        }
    )
    rep = verify_artifact(profile, snap)
    assert rep.verdict == "pass"
    assert rep.score_bps == 8000


def test_cross_process_fresh_interpreter_byte_identical_reports() -> None:
    """Run fixtures in fresh isolated Python interpreters with shuffled check & file orders."""
    script = """
import json, sys
from swarmh.verifier import InMemorySnapshotView, compile_profile, verify_artifact

reverse = sys.argv[1] == "reverse"
files = [
    ("result.json", '{"title": "Draft", "items": ["x", "y"]}'),
    ("notes.txt", "hello world\\nsecond line\\n"),
]
checks = [
    {"id": "title", "kind": "json.nonempty_string", "path": "result.json", "key": "title"},
    {
        "id": "items",
        "kind": "json.array_length",
        "path": "result.json",
        "key": "items",
        "length": 3,
    },
    {"id": "lines", "kind": "text.line_count", "path": "notes.txt", "min_lines": 2},
]
if reverse:
    files = list(reversed(files))
    checks = list(reversed(checks))

profile = compile_profile({
    "id": "submission",
    "version": 1,
    "allowed_paths": ["result.json", "notes.txt"],
    "artifact_checks": checks,
})
report = verify_artifact(profile, InMemorySnapshotView(dict(files)))
sys.stdout.buffer.write(report.canonical_bytes())
"""
    p1 = subprocess.run(
        [sys.executable, "-I", "-c", script, "forward"],
        capture_output=True,
        check=True,
    )
    p2 = subprocess.run(
        [sys.executable, "-I", "-c", script, "reverse"],
        capture_output=True,
        check=True,
    )
    assert p1.stdout == p2.stdout
    decoded = json.loads(p1.stdout.decode("utf-8"))
    assert decoded["verdict"] == "fail"
    assert decoded["required_passed"] == 2
    assert decoded["required_total"] == 3
