"""Deterministic task-category inference for the run ledger & Layer 5 genome routing (M10, M14).

Priors, genomes, and competence tables are keyed by task category, so classification must be
100% deterministic, reproducible, and explainable with zero LLM calls:
- An explicit `run.create(metadata={"task_category": ...})` always wins.
- Otherwise `classify_task` scores the aim using ordered base keywords plus optional Layer 5
  genome `category_cues` and optional `repo_extensions` file-extension histograms.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

DEFAULT_TASK_CATEGORY = "general"

# Ordered: deterministic tie-breaker priority when scores tie.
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

# Soft secondary signal from repo file-extension histogram (only nudges ties / weak matches).
_EXTENSION_HINTS: Mapping[str, tuple[str, float]] = {
    ".md": ("docs", 0.35),
    ".rst": ("docs", 0.35),
    ".adoc": ("docs", 0.35),
    ".ipynb": ("research", 0.35),
    ".bench": ("performance", 0.40),
    ".sql": ("performance", 0.15),
    ".c": ("performance", 0.15),
    ".cpp": ("performance", 0.15),
    ".rs": ("performance", 0.15),
}

_CATEGORY_ORDER: Mapping[str, int] = {cat: idx for idx, (cat, _) in enumerate(_CATEGORY_KEYWORDS)}
_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def normalize_category(raw: str) -> str:
    """Lower-case and validate an explicit category name."""
    cat = raw.strip().lower().replace(" ", "_")
    if not _CATEGORY_RE.match(cat):
        msg = f"task category must match {_CATEGORY_RE.pattern}, got '{raw}'"
        raise ValueError(msg)
    return cat


def score_task_categories(
    aim: str,
    *,
    repo_extensions: Mapping[str, int] | None = None,
    category_cues: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, float]:
    """Deterministically score candidate task categories from aim, repo extensions, and cues."""
    text = f" {aim.lower()} "
    scores: dict[str, float] = {}

    # 1. Base keyword table (preserving M10 precedence via small tie-break order bonus).
    for idx, (category, keywords) in enumerate(_CATEGORY_KEYWORDS):
        hits = sum(1 for kw in keywords if kw in text)
        if hits > 0:
            # First-match precedence preserved on equal hit counts.
            scores[category] = (
                scores.get(category, 0.0) + float(hits) + (0.01 * (len(_CATEGORY_KEYWORDS) - idx))
            )

    # 2. Layer 5 genome `category_cues` (strong domain-specific cue weight = 2.0 per hit).
    if category_cues:
        for raw_cat, cues in sorted(category_cues.items()):
            try:
                cat = normalize_category(str(raw_cat))
            except ValueError:
                continue
            hits = sum(1 for cue in cues if str(cue).strip() and str(cue).strip().lower() in text)
            if hits > 0:
                scores[cat] = scores.get(cat, 0.0) + (2.0 * hits)

    # 3. Optional repo file-extension histogram (normalized share * hint weight).
    if repo_extensions:
        total_files = sum(max(0, int(v)) for v in repo_extensions.values())
        if total_files > 0:
            for ext, count in sorted(repo_extensions.items()):
                n = max(0, int(count))
                if n <= 0:
                    continue
                norm_ext = str(ext).strip().lower()
                if norm_ext and not norm_ext.startswith("."):
                    norm_ext = f".{norm_ext}"
                hint = _EXTENSION_HINTS.get(norm_ext)
                if hint is not None:
                    cat, weight = hint
                    scores[cat] = scores.get(cat, 0.0) + (weight * (n / total_files))

    return {k: round(v, 6) for k, v in sorted(scores.items())}


def classify_task(
    aim: str,
    *,
    repo_extensions: Mapping[str, int] | None = None,
    category_cues: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Infer a task category deterministically (backwards-compatible with M10 keyword order)."""
    # Fast exact-compat path when no extra Layer 5 signals are supplied.
    if not repo_extensions and not category_cues:
        text = f" {aim.lower()} "
        for category, keywords in _CATEGORY_KEYWORDS:
            if any(kw in text for kw in keywords):
                return category
        return DEFAULT_TASK_CATEGORY

    scores = score_task_categories(
        aim,
        repo_extensions=repo_extensions,
        category_cues=category_cues,
    )
    if not scores:
        return DEFAULT_TASK_CATEGORY
    return max(
        scores.items(),
        key=lambda item: (item[1], -_CATEGORY_ORDER.get(item[0], 999), item[0]),
    )[0]


def resolve_category(
    *,
    explicit: str | None,
    aim: str,
    repo_extensions: Mapping[str, int] | None = None,
    category_cues: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Explicit category if given (validated), otherwise `classify_task(...)`."""
    if explicit is not None and str(explicit).strip():
        return normalize_category(str(explicit))
    return classify_task(
        aim,
        repo_extensions=repo_extensions,
        category_cues=category_cues,
    )


__all__ = [
    "DEFAULT_TASK_CATEGORY",
    "classify_task",
    "normalize_category",
    "resolve_category",
    "score_task_categories",
]
