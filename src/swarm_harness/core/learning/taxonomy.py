"""Deterministic task-category inference for the run ledger (M10-T1, arch §13.3 `task_category`).

Priors and competence tables are keyed by task category, so the category has to be stable and
explainable. An explicit `run.create(metadata={"task_category": ...})` always wins; otherwise
the aim is matched against a small ordered keyword table. There is no model call: the same aim
gets the same category on every machine, which keeps the ledger and benches reproducible.
"""

from __future__ import annotations

import re

DEFAULT_TASK_CATEGORY = "general"

# Ordered: the first category whose keyword matches wins.
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("security", ("vulnerab", "cve", "security", "sanitiz", "injection", "xss")),
    ("performance", ("speed up", "speedup", "faster", "performance", "latency", "throughput")),
    ("bugfix", ("fix", "bug", "crash", "regression", "broken", "error", "fails", "failing")),
    ("testing", ("test", "coverage", "flaky")),
    ("refactor", ("refactor", "clean up", "cleanup", "simplify", "restructure", "rename")),
    ("docs", ("document", "docs", "readme", "docstring", "explain")),
    ("research", ("investigate", "research", "compare", "evaluate", "explore", "analy")),
    ("feature", ("add", "implement", "support", "build", "create", "introduce", "pick")),
)

_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def normalize_category(raw: str) -> str:
    """Lower-case and validate an explicit category name."""
    cat = raw.strip().lower().replace(" ", "_")
    if not _CATEGORY_RE.match(cat):
        msg = f"task category must match {_CATEGORY_RE.pattern}, got '{raw}'"
        raise ValueError(msg)
    return cat


def classify_task(aim: str) -> str:
    """Infer a task category from a free-text aim (keyword table, first match wins)."""
    text = f" {aim.lower()} "
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in text for kw in keywords):
            return category
    return DEFAULT_TASK_CATEGORY


def resolve_category(*, explicit: str | None, aim: str) -> str:
    """Explicit category if given (validated), otherwise `classify_task(aim)`."""
    if explicit is not None and str(explicit).strip():
        return normalize_category(str(explicit))
    return classify_task(aim)


__all__ = ["DEFAULT_TASK_CATEGORY", "classify_task", "normalize_category", "resolve_category"]
