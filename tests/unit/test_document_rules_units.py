"""Unit tests for M6-T6: document-rules evaluator, workspace loader, unanimity constraint veto."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_document import (
    DocumentRulesEvaluator,
    InMemoryDocuments,
    workspace_loader,
)
from swarm_harness.core.domain import (
    CandidateId,
    EvalId,
    EvaluationRequest,
    EvaluatorIdentityError,
    EvaluatorPort,
    PhaseId,
    RunId,
)
from swarm_harness.core.kernel import ManualClock
from swarm_harness.core.kernel.plugins import ReadOnlyPluginContext
from swarm_harness.plugins.decision.builtin import UnanimityDecisionPlugin

RUN = RunId("run_docs")


def _req(
    history: dict[str, Any], revs: dict[str, int], authors: dict[str, str] | None = None
) -> EvaluationRequest:
    return EvaluationRequest(
        eval_id=EvalId("ev1"),
        run_id=RUN,
        category="artifact",
        candidate_ids=tuple(CandidateId(c) for c in revs),
        metadata={"candidate_history": history},
        candidate_revisions=revs,
        candidate_authors=authors or {c: "ada" for c in revs},
    )


@pytest.mark.unit
def test_heading_must_be_an_exact_line() -> None:
    ev = DocumentRulesEvaluator(InMemoryDocuments())
    assert isinstance(ev, EvaluatorPort)
    assert ev.check("x\n## Open questions\n", None, revision=1) == []
    assert ev.check("x\n## Open questions (draft)\n", None, revision=1)
    assert ev.check("x\n  ## Open questions\n", None, revision=1)
    assert ev.check(None, None, revision=3) == ["revision 3: document not found"]


@pytest.mark.unit
def test_unchanged_ignores_trailing_newlines_only() -> None:
    ev = DocumentRulesEvaluator(InMemoryDocuments())
    base = "## Open questions\n- a\n"
    assert ev.check(base + "\n\n", base, revision=2)
    assert ev.check(base + " ", base, revision=2) == []
    off = DocumentRulesEvaluator(InMemoryDocuments(), reject_unchanged=False)
    assert off.check(base, base, revision=2) == []


@pytest.mark.unit
def test_evaluate_uses_history_and_compares_with_previous_revision() -> None:
    docs = InMemoryDocuments({"r1": "## Open questions\n", "r2": "## Open questions\n"})
    ev = DocumentRulesEvaluator(docs)
    history = {
        "c": [
            {"revision": 1, "artifact_ref": "r1"},
            {"revision": 2, "artifact_ref": "r2"},
        ]
    }
    result = ev.evaluate(_req(history, {"c": 2}))
    assert result.artifact["constraints_satisfied"] == {"c": False}
    assert result.recommended_action == "revise"
    assert result.evaluator_id == "eval:document_rules"
    ok = ev.evaluate(_req(history, {"c": 1}))
    assert ok.artifact["constraints_satisfied"] == {"c": True}
    assert ok.artifact["scores"] == {"c": {"composite": 1.0}}


@pytest.mark.unit
def test_evaluator_refuses_to_judge_its_own_work() -> None:
    ev = DocumentRulesEvaluator(InMemoryDocuments(), evaluator_id="ada")
    with pytest.raises(EvaluatorIdentityError):
        ev.evaluate(_req({}, {"c": 1}, {"c": "ada"}))


@pytest.mark.unit
def test_workspace_loader_reads_files_and_refuses_escapes(tmp_path: Path) -> None:
    (tmp_path / "drafts").mkdir()
    (tmp_path / "drafts" / "1.md").write_text("hello", encoding="utf-8")
    (tmp_path.parent / "secret.md").write_text("nope", encoding="utf-8")
    load = workspace_loader(tmp_path)
    assert load("drafts/1.md") == "hello"
    assert load("drafts/missing.md") is None
    assert load("../secret.md") is None


def _ctx(evaluations: dict[str, Any]) -> ReadOnlyPluginContext:
    return ReadOnlyPluginContext(
        run_id=RUN,
        phase_id=PhaseId("p1"),
        clock=ManualClock(),
        state={"evaluations": evaluations, "active_agents": ["a", "b"]},
    )


_CAND = {
    "c": {
        "candidate_id": "c",
        "author_id": "a",
        "current_revision": 2,
        "approvals": {"a": {"revision": 2, "at_seq": 3}, "b": {"revision": 2, "at_seq": 4}},
        "objections": [],
    }
}


def _eval(ok: bool, revision: int) -> dict[str, Any]:
    return {
        "category": "artifact",
        "evaluator_id": "eval:document_rules",
        "candidate_revisions": {"c": revision},
        "artifact": {"constraints_satisfied": {"c": ok}, "scores": {"c": {"composite": 1.0}}},
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("evaluations", "require", "accepted"),
    [
        ({}, False, True),
        ({}, True, False),
        ({"e1": _eval(False, 2)}, True, False),
        ({"e1": _eval(True, 1)}, True, False),  # passing eval of an older revision
        ({"e1": _eval(True, 2)}, True, True),
    ],
)
def test_unanimity_requires_a_passing_evaluation_of_the_current_revision(
    evaluations: dict[str, Any], require: bool, accepted: bool
) -> None:
    plugin = UnanimityDecisionPlugin()
    cfg = {"voters": ["a", "b"], "require_constraints_satisfied": require}
    result = plugin._decide(_ctx(evaluations), None, _CAND, cfg)  # type: ignore[arg-type]
    assert result.accepted is accepted
