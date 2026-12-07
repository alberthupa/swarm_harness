"""Shell evaluator adapter with clean-room checkout and protected-path firewall (M5-T5)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import (
    DEFAULT_PROTECTED_PATHS,
    EvaluationRequest,
    EvaluationResult,
    assert_independent_evaluator,
    is_allowed_path,
    is_protected_path,
    normalize_rel_path,
)

_IGNORED_DIRS: frozenset[str] = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache"})


def _collect_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not root.exists():
        return files
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
        base = Path(dirpath)
        for fname in filenames:
            full = base / fname
            rel = normalize_rel_path(full.relative_to(root).as_posix())
            files[rel] = full
    return files


def _files_equal(left: Path, right: Path) -> bool:
    return left.read_bytes() == right.read_bytes()


def _prepare_clean_room(
    base_dir: Path,
    candidate_dir: Path | None,
    clean_room: Path,
    *,
    allowed_paths: Sequence[str],
    protected_paths: Sequence[str],
) -> list[str]:
    """Assemble clean-room checkout: base + allowed candidate edits + immutable protected overlay.

    Returns sorted relative paths where the candidate attempted to add, modify, or delete a
    protected evaluation path (reported separately as proposed test additions per arch §12.1).
    """
    base_files = _collect_files(base_dir)
    for rel, src in base_files.items():
        dst = clean_room / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    violations: set[str] = set()
    if candidate_dir is None or not candidate_dir.exists():
        return []

    cand_files = _collect_files(candidate_dir)

    # 1. Detect added or modified files in candidate_dir.
    for rel, cand_path in sorted(cand_files.items()):
        base_path = base_files.get(rel)
        changed = base_path is None or not _files_equal(base_path, cand_path)
        if not changed:
            continue
        if is_protected_path(rel, protected_paths):
            violations.add(rel)
            continue
        if is_allowed_path(rel, allowed_paths, protected_paths):
            dst = clean_room / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cand_path, dst)

    # 2. Detect deleted files in candidate_dir.
    for rel in sorted(base_files.keys()):
        if rel in cand_files:
            continue
        if is_protected_path(rel, protected_paths):
            violations.add(rel)
            continue
        if is_allowed_path(rel, allowed_paths, protected_paths):
            target = clean_room / rel
            if target.exists():
                target.unlink()

    # 3. Explicitly re-overlay every protected path from base_dir (defense in depth).
    for rel, src in base_files.items():
        if is_protected_path(rel, protected_paths):
            dst = clean_room / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    return sorted(violations)


def _parse_stdout_metrics(stdout: str) -> dict[str, float]:
    """Optionally parse a JSON object (full output or last JSON line) of numeric metrics."""
    text = stdout.strip()
    if not text:
        return {}
    candidates = [text]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        candidates.append(lines[-1])
    for snippet in candidates:
        if not snippet.startswith("{"):
            continue
        try:
            parsed = json.loads(snippet)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            metrics: dict[str, float] = {}
            for key, val in parsed.items():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    metrics[str(key)] = float(val)
            return metrics
    return {}


class ShellEvaluatorAdapter:
    """Runs an independent verification command in a clean-room checkout (arch_summary.md §12.1).

    Invariants:
    - Enforces `producer != evaluator` via `assert_independent_evaluator`.
    - Builds a fresh temporary clean-room checkout from `base_dir`, applies only allowed source
      paths from the candidate, and overlays protected evaluation paths from `base_dir`.
    - Runs as an isolated subprocess with strict timeout and captured stdout/stderr.
    """

    def __init__(
        self,
        command: Sequence[str] | str,
        *,
        evaluator_id: str = "eval:shell",
        version: str = "1.0.0",
        default_base_dir: str | Path | None = None,
        default_allowed_paths: Sequence[str] = (),
        default_protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
        default_timeout_seconds: float = 30.0,
        use_shell: bool = False,
        env_overrides: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(command, str):
            self._command: tuple[str, ...] | str = command
            self._use_shell = True
        else:
            if not command:
                msg = "ShellEvaluatorAdapter requires a non-empty command"
                raise ValueError(msg)
            self._command = tuple(str(c) for c in command)
            self._use_shell = bool(use_shell)
        self._evaluator_id = evaluator_id
        self._version = version
        self._default_base_dir = Path(default_base_dir) if default_base_dir is not None else None
        self._default_allowed_paths = tuple(str(p) for p in default_allowed_paths)
        self._default_protected_paths = tuple(str(p) for p in default_protected_paths)
        self._default_timeout_seconds = float(default_timeout_seconds)
        self._env_overrides = dict(env_overrides) if env_overrides is not None else {}

    @property
    def evaluator_id(self) -> str:
        return self._evaluator_id

    @property
    def version(self) -> str:
        return self._version

    def _run_in_clean_room(
        self,
        clean_room: Path,
        *,
        timeout_seconds: float,
    ) -> tuple[bool, int | None, bool, str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(clean_room),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("VIRTUAL_ENV", "PYTHONPATH", "LANG", "LC_ALL"):
            if key in os.environ:
                env[key] = os.environ[key]
        env.update(self._env_overrides)

        try:
            proc = subprocess.run(
                self._command,
                cwd=str(clean_room),
                shell=self._use_shell,
                timeout=timeout_seconds,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            return (proc.returncode == 0, proc.returncode, False, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired as exc:
            out = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            err = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            return (False, None, True, out, err)

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        effective_eval_id = request.evaluator_id or self._evaluator_id
        assert_independent_evaluator(effective_eval_id, request.candidate_authors)
        assert_independent_evaluator(self._evaluator_id, request.candidate_authors)

        base_dir_raw = request.base_dir or (
            str(self._default_base_dir) if self._default_base_dir is not None else None
        )
        allowed = request.allowed_paths or self._default_allowed_paths
        protected = request.protected_paths or self._default_protected_paths
        timeout_s = (
            float(request.timeout_seconds)
            if request.timeout_seconds > 0
            else self._default_timeout_seconds
        )

        target_cids = [str(c) for c in request.candidate_ids] if request.candidate_ids else ["base"]
        scores: dict[str, dict[str, Any]] = {}
        constraints: dict[str, bool] = {}
        violations: dict[str, list[str]] = {}
        outputs: dict[str, dict[str, Any]] = {}
        unresolved: list[str] = []

        for cid in target_cids:
            with tempfile.TemporaryDirectory(prefix=f"swarm_eval_{cid}_") as tmp_dir:
                clean_room = Path(tmp_dir)
                cand_dir_str = request.candidate_dirs.get(cid)
                cand_dir = Path(cand_dir_str) if cand_dir_str is not None else None

                cand_violations: list[str] = []
                if base_dir_raw is not None:
                    cand_violations = _prepare_clean_room(
                        Path(base_dir_raw),
                        cand_dir,
                        clean_room,
                        allowed_paths=allowed,
                        protected_paths=protected,
                    )
                elif cand_dir is not None and cand_dir.exists():
                    cand_violations = _prepare_clean_room(
                        cand_dir,
                        None,
                        clean_room,
                        allowed_paths=allowed,
                        protected_paths=protected,
                    )

                if cand_violations:
                    violations[cid] = cand_violations
                    unresolved.append(
                        f"Candidate '{cid}' modified protected path(s): {cand_violations}"
                    )

                passed, exit_code, timed_out, stdout, stderr = self._run_in_clean_room(
                    clean_room,
                    timeout_seconds=timeout_s,
                )
                metrics = _parse_stdout_metrics(stdout)
                composite = metrics.get("composite", 1.0 if passed else 0.0)
                cand_score_dict: dict[str, Any] = {
                    **metrics,
                    "composite": float(composite),
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                }
                scores[cid] = cand_score_dict
                constraints[cid] = bool(passed and not timed_out)
                outputs[cid] = {
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "stdout_tail": stdout[-2000:],
                    "stderr_tail": stderr[-2000:],
                }
                if timed_out:
                    unresolved.append(f"Candidate '{cid}' evaluation timed out after {timeout_s}s")

        artifact: dict[str, Any] = {
            "scores": scores,
            "confidence": 1.0,
            "constraints_satisfied": constraints,
            "unresolved_issues": unresolved,
            "protected_path_violations": violations,
            "outputs": outputs,
        }
        return EvaluationResult(
            eval_id=request.eval_id,
            run_id=request.run_id,
            at_seq=request.at_seq,
            category=request.category,
            artifact=artifact,
            process={},
            recommended_action=None,
            evaluator_id=effective_eval_id,
            evaluator_version=self._version,
            criteria_revision=request.criteria_revision,
            candidate_revisions=dict(request.candidate_revisions),
            protected_path_violations=violations,
        )


__all__ = ["ShellEvaluatorAdapter"]
