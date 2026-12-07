"""Pure domain firewall rules for independent evaluation (M5-T5, arch §1.2 #4, §12.1-12.2)."""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath

from swarm_harness.core.domain.errors import EvaluatorIdentityError

DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "tests/**",
    "tests/*",
    "eval/**",
    "eval/*",
    "benchmarks/**",
    "benchmarks/*",
)


def normalize_rel_path(path: str) -> str:
    """Normalize a relative file path to canonical POSIX form without leading './'."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return str(PurePosixPath(cleaned.lstrip("/")))


def _matches_pattern(rel_path: str, pattern: str) -> bool:
    norm_path = normalize_rel_path(rel_path)
    norm_pat = normalize_rel_path(pattern)
    if not norm_pat or norm_pat == ".":
        return False
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if norm_pat.endswith("/"):
        prefix = norm_pat.rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if norm_path == norm_pat or norm_path.startswith(norm_pat + "/"):
        return True
    return fnmatch.fnmatch(norm_path, norm_pat)


def is_protected_path(rel_path: str, protected_paths: Sequence[str]) -> bool:
    """Return True if `rel_path` falls within any protected evaluation path pattern."""
    return any(_matches_pattern(rel_path, pattern) for pattern in protected_paths)


def is_allowed_path(
    rel_path: str,
    allowed_paths: Sequence[str],
    protected_paths: Sequence[str],
) -> bool:
    """Return True if a candidate is allowed to modify `rel_path` inside the clean-room checkout.

    Protected paths are ALWAYS denied regardless of `allowed_paths`.
    If `allowed_paths` is empty, any non-protected path is allowed.
    """
    if is_protected_path(rel_path, protected_paths):
        return False
    if not allowed_paths:
        return True
    return any(_matches_pattern(rel_path, pattern) for pattern in allowed_paths)


def assert_independent_evaluator(
    evaluator_id: str | None,
    candidate_authors: Mapping[str, str],
) -> None:
    """Enforce arch_summary.md §1.2 Rule 4: Producer != Evaluator.

    Raises `EvaluatorIdentityError` if `evaluator_id` is missing/blank or matches any
    evaluated candidate's author identity (including `agent:<id>` prefixed aliases).
    """
    if evaluator_id is None or not evaluator_id.strip():
        raise EvaluatorIdentityError(
            evaluator_id or "",
            None,
            None,
            reason="Evaluator must declare a non-empty independent evaluator_id",
        )
    norm_eval = evaluator_id.strip()
    for cid, author_id in sorted(candidate_authors.items()):
        norm_author = author_id.strip()
        if not norm_author:
            continue
        if norm_eval == norm_author or norm_eval == f"agent:{norm_author}":
            raise EvaluatorIdentityError(norm_eval, cid, norm_author)


__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "assert_independent_evaluator",
    "is_allowed_path",
    "is_protected_path",
    "normalize_rel_path",
]
