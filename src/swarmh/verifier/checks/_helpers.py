"""Pure path, parameter, and bounded-evidence helpers shared across check handlers."""

from __future__ import annotations

import fnmatch
import math
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from swarmh.verifier.model import CheckSpec, Finding
from swarmh.verifier.ports import SnapshotView, Subject

MAX_MESSAGE_CHARS = 300
MAX_EVIDENCE_ITEMS = 20
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024


def truncate_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def normalize_rel_path(path: Any) -> str:
    """Normalize a relative POSIX path, rejecting absolute paths, NUL bytes, and '..' escapes."""
    if not isinstance(path, str):
        msg = "Path must be a string"
        raise ValueError(msg)
    raw = path.replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        msg = f"Invalid relative path: {path!r}"
        raise ValueError(msg)
    if raw.startswith("/"):
        msg = f"Absolute paths are not allowed: {path!r}"
        raise ValueError(msg)
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        msg = f"Path traversal is not allowed: {path!r}"
        raise ValueError(msg)
    return str(PurePosixPath(*parts))


def normalize_pattern(pattern: Any) -> str:
    """Normalize a relative glob/path pattern while rejecting traversal or absolute prefixes."""
    if not isinstance(pattern, str):
        msg = "Path pattern must be a string"
        raise ValueError(msg)
    raw = pattern.replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        msg = f"Invalid path pattern: {pattern!r}"
        raise ValueError(msg)
    if raw.startswith("/"):
        msg = f"Absolute path patterns are not allowed: {pattern!r}"
        raise ValueError(msg)
    while raw.startswith("./"):
        raw = raw[2:]
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        msg = f"Path traversal in pattern is not allowed: {pattern!r}"
        raise ValueError(msg)
    return "/".join(parts)


def matches_pattern(rel_path: str, pattern: str) -> bool:
    """Return True if normalized `rel_path` matches a normalized glob/prefix pattern."""
    norm_path = normalize_rel_path(rel_path)
    norm_pat = normalize_pattern(pattern)
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    if norm_path == norm_pat or norm_path.startswith(norm_pat + "/"):
        return True
    return fnmatch.fnmatch(norm_path, norm_pat)


def matches_any_pattern(rel_path: str, patterns: Sequence[str]) -> bool:
    return any(matches_pattern(rel_path, pat) for pat in patterns)


def require_rel_path(params: Mapping[str, Any], key: str = "path") -> str:
    raw = params.get(key)
    if not isinstance(raw, str) or not raw.strip():
        msg = f"Check requires non-empty string parameter '{key}'"
        raise ValueError(msg)
    return normalize_rel_path(raw)


def require_nonempty_str(params: Mapping[str, Any], key: str) -> str:
    raw = params.get(key)
    if not isinstance(raw, str) or not raw.strip():
        msg = f"Check requires non-empty string parameter '{key}'"
        raise ValueError(msg)
    return raw


def require_int(params: Mapping[str, Any], key: str, *, min_value: int | None = None) -> int:
    raw = params.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int):
        msg = f"Check parameter '{key}' must be an integer"
        raise ValueError(msg)
    if min_value is not None and raw < min_value:
        msg = f"Check parameter '{key}' must be >= {min_value}"
        raise ValueError(msg)
    return raw


def optional_int(
    params: Mapping[str, Any], key: str, *, min_value: int | None = None
) -> int | None:
    if key not in params or params[key] is None:
        return None
    return require_int(params, key, min_value=min_value)


def optional_finite_float(params: Mapping[str, Any], key: str) -> float | None:
    if key not in params or params[key] is None:
        return None
    raw = params[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        msg = f"Check parameter '{key}' must be a finite number"
        raise ValueError(msg)
    val = float(raw)
    if not math.isfinite(val):
        msg = f"Check parameter '{key}' must be finite"
        raise ValueError(msg)
    return 0.0 if val == 0.0 else val


def require_snapshot(subject: Subject, spec: CheckSpec) -> SnapshotView | Finding:
    if subject.snapshot is None:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="error",
            code="missing_snapshot",
            message="Artifact snapshot view was not provided",
            visibility=spec.visibility,
        )
    return subject.snapshot


def read_snapshot_bytes(
    subject: Subject,
    spec: CheckSpec,
    rel_path: str,
) -> bytes | Finding:
    snap_or_err = require_snapshot(subject, spec)
    if isinstance(snap_or_err, Finding):
        return snap_or_err
    snap = snap_or_err
    size = snap.stat_size(rel_path)
    if size is None or not snap.exists(rel_path):
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="missing_file",
            message=f"Required file '{rel_path}' is missing",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )
    max_file_bytes = int(subject.limits.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES))
    if size > max_file_bytes:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="file_too_large",
            message=f"File '{rel_path}' exceeds byte limit ({size} > {max_file_bytes})",
            evidence={"path": rel_path, "actual_bytes": size, "max_bytes": max_file_bytes},
            visibility=spec.visibility,
        )
    data = snap.read_bytes(rel_path, max_bytes=max_file_bytes)
    if data is None:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="missing_file",
            message=f"Required file '{rel_path}' could not be read",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )
    return data


def read_snapshot_text(
    subject: Subject,
    spec: CheckSpec,
    rel_path: str,
    *,
    encoding: str = "utf-8",
) -> str | Finding:
    raw_or_err = read_snapshot_bytes(subject, spec, rel_path)
    if isinstance(raw_or_err, Finding):
        return raw_or_err
    try:
        return raw_or_err.decode(encoding)
    except UnicodeDecodeError as exc:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="invalid_encoding",
            message=f"File '{rel_path}' is not valid {encoding}",
            evidence={"path": rel_path, "encoding": encoding, "reason": truncate_text(str(exc))},
            visibility=spec.visibility,
        )


__all__ = [
    "DEFAULT_MAX_FILE_BYTES",
    "MAX_EVIDENCE_ITEMS",
    "MAX_MESSAGE_CHARS",
    "matches_any_pattern",
    "matches_pattern",
    "normalize_pattern",
    "normalize_rel_path",
    "optional_finite_float",
    "optional_int",
    "read_snapshot_bytes",
    "read_snapshot_text",
    "require_int",
    "require_nonempty_str",
    "require_rel_path",
    "require_snapshot",
    "truncate_text",
]
