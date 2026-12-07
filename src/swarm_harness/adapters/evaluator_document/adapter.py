"""Document-rules artifact evaluator: the `swarm-debate.sh` publish checks (M6-T6, ADR 0014).

The prototype's `bb publish` refused a draft that (a) lacked a line exactly equal to
`## Open questions` or (b) was byte-identical to the draft it revised. Here those rules are an
independent artifact evaluator: it flags failing revisions with `constraints_satisfied=False`, and
a decision protocol configured with `require_constraints_satisfied` will not accept them.

Document text is resolved through a `DocumentLoader` (artifact_ref -> text). `InMemoryDocuments`
is the deterministic fake used by tests and presets; `workspace_loader` reads files under a
workspace root (no escaping the root).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import (
    EvaluationRequest,
    EvaluationResult,
    assert_independent_evaluator,
)

DocumentLoader = Callable[[str], str | None]
DEFAULT_REQUIRED_HEADINGS: tuple[str, ...] = ("## Open questions",)


class InMemoryDocuments:
    """Fake document store keyed by artifact_ref (deterministic, no I/O)."""

    def __init__(self, docs: Mapping[str, str] | None = None) -> None:
        self._docs: dict[str, str] = dict(docs or {})

    def put(self, ref: str, text: str) -> str:
        self._docs[ref] = text
        return ref

    def __call__(self, ref: str) -> str | None:
        return self._docs.get(ref)


def workspace_loader(root: str | Path) -> DocumentLoader:
    """Resolve artifact_refs as paths relative to `root`; refuses paths outside it."""
    base = Path(root).resolve()

    def _load(ref: str) -> str | None:
        target = (base / ref).resolve()
        if base != target and base not in target.parents:
            return None
        try:
            return target.read_text(encoding="utf-8")
        except OSError:
            return None

    return _load


def _normalize(text: str) -> str:
    # `printf '%s\n'` in the script: compare with exactly one trailing newline.
    return text.rstrip("\n") + "\n"


class DocumentRulesEvaluator:
    """Independent EvaluatorPort enforcing required headings and 'revision must change'."""

    def __init__(
        self,
        loader: DocumentLoader,
        *,
        evaluator_id: str = "eval:document_rules",
        version: str = "1.0.0",
        required_headings: Sequence[str] = DEFAULT_REQUIRED_HEADINGS,
        reject_unchanged: bool = True,
    ) -> None:
        self._loader = loader
        self._evaluator_id = evaluator_id
        self._version = version
        self._required = tuple(required_headings)
        self._reject_unchanged = reject_unchanged
        self._requests: list[EvaluationRequest] = []

    @property
    def evaluator_id(self) -> str:
        return self._evaluator_id

    @property
    def version(self) -> str:
        return self._version

    @property
    def requests(self) -> tuple[EvaluationRequest, ...]:
        return tuple(self._requests)

    def check(self, text: str | None, previous: str | None, *, revision: int) -> list[str]:
        """Return the rule violations for one revision (empty list = passes)."""
        if text is None:
            return [f"revision {revision}: document not found"]
        issues: list[str] = []
        lines = set(text.splitlines())
        for heading in self._required:
            if heading not in lines:
                issues.append(
                    f"revision {revision}: include a section headed '{heading}' "
                    "in the full document"
                )
        if (
            self._reject_unchanged
            and previous is not None
            and _normalize(previous) == _normalize(text)
        ):
            issues.append(
                f"revision {revision}: unchanged from revision {revision - 1}; "
                "review it for sign-off instead"
            )
        return issues

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        assert_independent_evaluator(self._evaluator_id, request.candidate_authors)
        self._requests.append(request)
        raw_history = request.metadata.get("candidate_history", {})
        history = raw_history if isinstance(raw_history, Mapping) else {}
        scores: dict[str, dict[str, float]] = {}
        constraints: dict[str, bool] = {}
        unresolved: list[str] = []
        details: dict[str, Any] = {}
        for cid_typed in request.candidate_ids:
            cid = str(cid_typed)
            revisions = [r for r in history.get(cid, ()) if isinstance(r, Mapping)]
            current_rev = request.candidate_revisions.get(cid)
            by_rev = {int(r["revision"]): r for r in revisions}
            if current_rev is None and by_rev:
                current_rev = max(by_rev)
            current = by_rev.get(int(current_rev)) if current_rev is not None else None
            prev = by_rev.get(int(current_rev) - 1) if current_rev is not None else None
            text = self._text(current)
            prev_text = self._text(prev)
            issues = self.check(text, prev_text, revision=int(current_rev or 0))
            ok = not issues
            constraints[cid] = ok
            scores[cid] = {"composite": 1.0 if ok else 0.0}
            unresolved.extend(f"{cid} {i}" for i in issues)
            details[cid] = {"revision": current_rev, "issues": issues}
        return EvaluationResult(
            eval_id=request.eval_id,
            run_id=request.run_id,
            at_seq=request.at_seq,
            category=request.category,
            artifact={
                "scores": scores,
                "confidence": 1.0,
                "constraints_satisfied": constraints,
                "unresolved_issues": unresolved,
                "document_rules": details,
            },
            process={},
            recommended_action=None if all(constraints.values()) else "revise",
            evaluator_id=self._evaluator_id,
            evaluator_version=self._version,
            criteria_revision=request.criteria_revision,
            candidate_revisions=dict(request.candidate_revisions),
        )

    def _text(self, rev: Mapping[str, Any] | None) -> str | None:
        if rev is None:
            return None
        ref = rev.get("artifact_ref")
        if isinstance(ref, str) and ref:
            return self._loader(ref)
        return None


__all__ = [
    "DEFAULT_REQUIRED_HEADINGS",
    "DocumentLoader",
    "DocumentRulesEvaluator",
    "InMemoryDocuments",
    "workspace_loader",
]
