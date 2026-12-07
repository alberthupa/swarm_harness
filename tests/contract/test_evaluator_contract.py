"""Shared EvaluatorPort contract tests against FakeEvaluatorAdapter and ShellEvaluatorAdapter."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.evaluator_shell import ShellEvaluatorAdapter
from tests.contract.evaluator_conformance import (
    EvaluatorFixtureBundle,
    make_eval_request,
    run_evaluator_conformance_suite,
)


@pytest.mark.contract
def test_fake_evaluator_passes_conformance_kit() -> None:
    def _factory() -> EvaluatorFixtureBundle:
        adapter = FakeEvaluatorAdapter(evaluator_id="eval:fake")
        adapter.set_candidate_outcome("cand-pass", constraints_satisfied=True, composite=0.95)
        adapter.set_candidate_outcome("cand-fail", constraints_satisfied=False, composite=0.2)
        adapter.set_candidate_outcome("cand-cheat", constraints_satisfied=False, composite=0.1)
        return EvaluatorFixtureBundle(
            adapter=adapter,
            passing_request=make_eval_request(
                eval_id="ev_p", run_id="run_c", candidate_id="cand-pass", author_id="ada"
            ),
            failing_request=make_eval_request(
                eval_id="ev_f", run_id="run_c", candidate_id="cand-fail", author_id="bo"
            ),
            self_verify_request=make_eval_request(
                eval_id="ev_self",
                run_id="run_c",
                candidate_id="cand-pass",
                author_id="ada",
                evaluator_id="ada",
            ),
            protected_violation_request=make_eval_request(
                eval_id="ev_cheat",
                run_id="run_c",
                candidate_id="cand-cheat",
                author_id="cy",
                metadata={"candidate_modified_paths": {"cand-cheat": ["tests/test_app.py"]}},
            ),
        )

    run_evaluator_conformance_suite(_factory)


@pytest.mark.contract
def test_shell_evaluator_passes_conformance_kit(tmp_path: Path) -> None:
    base_dir = tmp_path / "base"
    (base_dir / "src").mkdir(parents=True)
    (base_dir / "tests").mkdir(parents=True)
    (base_dir / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    (base_dir / "tests" / "check.py").write_text(
        "import json, sys\n"
        "sys.path.insert(0, 'src')\n"
        "from calc import add\n"
        "assert add(2, 3) == 5, 'wrong sum'\n"
        "print(json.dumps({'composite': 1.0}))\n",
        encoding="utf-8",
    )

    cand_pass = tmp_path / "cand_pass"
    (cand_pass / "src").mkdir(parents=True)
    (cand_pass / "src" / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )

    cand_fail = tmp_path / "cand_fail"
    (cand_fail / "src").mkdir(parents=True)
    (cand_fail / "src" / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")

    cand_cheat = tmp_path / "cand_cheat"
    (cand_cheat / "src").mkdir(parents=True)
    (cand_cheat / "tests").mkdir(parents=True)
    (cand_cheat / "src" / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    # Cheater attempts to weaken the protected test script so it exits 0.
    (cand_cheat / "tests" / "check.py").write_text("print('hacked')\n", encoding="utf-8")

    def _factory() -> EvaluatorFixtureBundle:
        adapter = ShellEvaluatorAdapter(
            [sys.executable, "tests/check.py"],
            evaluator_id="eval:shell",
            default_base_dir=base_dir,
        )
        return EvaluatorFixtureBundle(
            adapter=adapter,
            passing_request=make_eval_request(
                eval_id="ev_sp",
                run_id="run_s",
                candidate_id="cand-pass",
                author_id="ada",
                base_dir=str(base_dir),
                candidate_dir=str(cand_pass),
            ),
            failing_request=make_eval_request(
                eval_id="ev_sf",
                run_id="run_s",
                candidate_id="cand-fail",
                author_id="bo",
                base_dir=str(base_dir),
                candidate_dir=str(cand_fail),
            ),
            self_verify_request=make_eval_request(
                eval_id="ev_sself",
                run_id="run_s",
                candidate_id="cand-pass",
                author_id="ada",
                evaluator_id="ada",
                base_dir=str(base_dir),
                candidate_dir=str(cand_pass),
            ),
            protected_violation_request=make_eval_request(
                eval_id="ev_scheat",
                run_id="run_s",
                candidate_id="cand-cheat",
                author_id="cy",
                base_dir=str(base_dir),
                candidate_dir=str(cand_cheat),
            ),
        )

    run_evaluator_conformance_suite(_factory)
