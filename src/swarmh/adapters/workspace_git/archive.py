"""XDG bundle archiving & deterministic anchor git-repo materialization (M15, ADR 0026).

Lives inside `adapters/workspace_git` so all filesystem writes and `git` subprocess invocations
remain strictly within the leaf adapter boundary.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from swarmh.core.domain import Event, RunId, WorkspaceError

_GIT_CONFIG = (
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "advice.detachedHead=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "gc.auto=0",
)


def _git_env() -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "swarmh",
        "GIT_AUTHOR_EMAIL": "swarmh@localhost",
        "GIT_COMMITTER_NAME": "swarmh",
        "GIT_COMMITTER_EMAIL": "swarmh@localhost",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "LC_ALL": "C",
    }


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def archive_run_bundle(
    bundles_root: Path | str,
    run_id: RunId | str,
    *,
    bundle_path: str | Path,
    events: Sequence[Event],
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Copy a run's `repo.bundle`, `events.jsonl`, and `manifest.json` into XDG `bundles/`."""
    src_bundle = Path(bundle_path)
    if not src_bundle.is_file():
        msg = f"cannot archive missing bundle '{src_bundle}'"
        raise WorkspaceError(msg, code="bundle_not_found")

    dest_dir = Path(bundles_root).resolve() / str(run_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_bundle = dest_dir / "repo.bundle"

    # Atomic copy of repo.bundle so readers never observe a half-written bundle.
    fd, tmp_bundle = tempfile.mkstemp(dir=str(dest_dir), prefix=".repo_", suffix=".bundle")
    os.close(fd)
    try:
        shutil.copy2(src_bundle, tmp_bundle)
        os.chmod(tmp_bundle, 0o600)
        os.replace(tmp_bundle, dest_bundle)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_bundle)
        raise

    lines = [json.dumps(ev.to_dict(), sort_keys=True, separators=(",", ":")) for ev in events]
    _atomic_write_text(dest_dir / "events.jsonl", "\n".join(lines) + ("\n" if lines else ""))

    manifest = {
        "run_id": str(run_id),
        "bundle_path": str(dest_bundle),
        "events_path": str(dest_dir / "events.jsonl"),
        "event_count": len(events),
        "last_seq": events[-1].seq if events else 0,
        **dict(metadata or {}),
    }
    _atomic_write_text(
        dest_dir / "manifest.json",
        json.dumps(manifest, sort_keys=True, indent=2) + "\n",
    )
    return dest_dir


def resolve_archived_bundle(bundles_root: Path | str, run_id: RunId | str) -> Path | None:
    """Return `<bundles_root>/<run_id>/repo.bundle` if it exists on disk, else None."""
    candidate = Path(bundles_root).resolve() / str(run_id) / "repo.bundle"
    return candidate if candidate.is_file() else None


def load_archived_events(bundles_root: Path | str, run_id: RunId | str) -> tuple[Event, ...]:
    """Load `events.jsonl` for an archived run bundle in `<bundles_root>/<run_id>/`."""
    ev_path = Path(bundles_root).resolve() / str(run_id) / "events.jsonl"
    if not ev_path.is_file():
        return ()
    events: list[Event] = []
    for line in ev_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(Event.from_dict(json.loads(line)))
    return tuple(events)


def list_archived_bundles(bundles_root: Path | str) -> tuple[dict[str, Any], ...]:
    """List archived run bundle manifests under `<bundles_root>/`."""
    root = Path(bundles_root).resolve()
    if not root.is_dir():
        return ()
    out: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        manifest_path = entry / "manifest.json"
        bundle_path = entry / "repo.bundle"
        if manifest_path.is_file() and bundle_path.is_file():
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    out.append(data)
            except (OSError, json.JSONDecodeError):
                continue
    return tuple(out)


def materialize_anchor_repo(
    template_dir: Path | str,
    dest_dir: Path | str,
    *,
    git: str = "git",
) -> str:
    """Copy `template_dir` into `dest_dir`, initialize a clean git repo, and return `HEAD` SHA."""
    src = Path(template_dir).resolve()
    dst = Path(dest_dir).resolve()
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    env = _git_env()

    def _run(*args: str) -> str:
        proc = subprocess.run(
            [git, *_GIT_CONFIG, *args],
            cwd=str(dst),
            env=env,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        if proc.returncode != 0:
            msg = f"git {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()}"
            raise WorkspaceError(msg, code="git_failed")
        return proc.stdout.strip()

    _run("init", "-q", "-b", "main")
    _run("add", "-A")
    _run("commit", "-q", "-m", "anchor baseline")
    return _run("rev-parse", "HEAD")


def copy_overlay_tree(src_dir: Path | str, dest_dir: Path | str) -> None:
    """Copy files from `src_dir` on top of `dest_dir` (preserving directory structure)."""
    src = Path(src_dir).resolve()
    dst = Path(dest_dir).resolve()
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        target = dst / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


__all__ = [
    "archive_run_bundle",
    "copy_overlay_tree",
    "list_archived_bundles",
    "load_archived_events",
    "materialize_anchor_repo",
    "resolve_archived_bundle",
]
