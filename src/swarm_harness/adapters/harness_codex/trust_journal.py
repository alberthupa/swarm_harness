"""Advisory-locked, reference-counted workspace trust journal for Codex (M3-T5, arch §10.8).

Ensures Swarm Harness never leaves dangling workspace trust entries in `$CODEX_HOME/config.toml`
after a normal exit or a daemon crash, while strictly preserving any preexisting user trust.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import (
    HarnessDriverError,
    RunId,
    TrustLease,
    TrustReconciliationReport,
)

_BEGIN_PREFIX = "# >>> swarm-harness-trust:"
_END_PREFIX = "# <<< swarm-harness-trust:"
_MANAGED_BLOCK_RE = re.compile(
    r"(?ms)^# >>> swarm-harness-trust:([0-9a-f]+)\n.*?^# <<< swarm-harness-trust:\1\n?"
)


def _workspace_key(workspace_path: str) -> str:
    return str(Path(workspace_path).resolve())


def _workspace_hash(canonical_path: str) -> str:
    return hashlib.sha256(canonical_path.encode("utf-8")).hexdigest()[:16]


def _default_is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _toml_escape_basic_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _format_managed_trust_block(canonical_path: str) -> str:
    digest = _workspace_hash(canonical_path)
    escaped = _toml_escape_basic_string(canonical_path)
    return (
        f"{_BEGIN_PREFIX}{digest}\n"
        f"[projects.{escaped}]\n"
        'trust_level = "trusted"\n'
        f"{_END_PREFIX}{digest}\n"
    )


def _remove_managed_block(config_text: str, digest: str) -> str:
    pattern = re.compile(
        rf"(?ms)\n?^{re.escape(_BEGIN_PREFIX)}{re.escape(digest)}\n"
        rf".*?^{re.escape(_END_PREFIX)}{re.escape(digest)}\n?"
    )
    updated = pattern.sub("\n", config_text)
    # Clean trailing extra blank lines introduced by block removal while keeping file tidy.
    return updated.lstrip("\n") if not config_text.startswith("\n") else updated


def _has_preexisting_project_entry(config_text: str, canonical_path: str) -> bool:
    if not config_text.strip():
        return False
    try:
        parsed = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"Cannot parse Codex config.toml while managing trust: {exc}"
        raise HarnessDriverError(msg) from exc
    projects = parsed.get("projects")
    if not isinstance(projects, dict):
        return False
    return canonical_path in projects


class CodexTrustJournal:
    """Advisory-locked (`flock`), reference-counted trust journal for Codex workspaces."""

    def __init__(
        self,
        *,
        codex_home: Path,
        journal_path: Path | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
    ) -> None:
        self._codex_home = Path(codex_home)
        self._config_path = self._codex_home / "config.toml"
        self._journal_path = (
            Path(journal_path)
            if journal_path is not None
            else self._codex_home / ".swarm-harness-trust-journal.json"
        )
        self._lock_path = Path(f"{self._journal_path}.lock")
        self._is_pid_alive = is_pid_alive if is_pid_alive is not None else _default_is_pid_alive

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def journal_path(self) -> Path:
        return self._journal_path

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _load_journal_locked(self) -> dict[str, Any]:
        if not self._journal_path.exists():
            return {"version": 1, "workspaces": {}}
        raw = self._journal_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {"version": 1, "workspaces": {}}
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("workspaces"), dict):
            msg = f"Corrupt trust journal at {self._journal_path}"
            raise HarnessDriverError(msg)
        return data

    def _save_journal_locked(self, data: dict[str, Any]) -> None:
        encoded = json.dumps(data, indent=2, sort_keys=True) + "\n"
        _atomic_write_text(self._journal_path, encoded)

    def _read_config_locked(self) -> str:
        if not self._config_path.exists():
            return ""
        return self._config_path.read_text(encoding="utf-8")

    def _ensure_trust_block_locked(self, canonical_path: str) -> None:
        digest = _workspace_hash(canonical_path)
        text = self._read_config_locked()
        if f"{_BEGIN_PREFIX}{digest}" in text:
            return
        block = _format_managed_trust_block(canonical_path)
        if text and not text.endswith("\n"):
            text += "\n"
        if text:
            text += "\n"
        _atomic_write_text(self._config_path, text + block)

    def _remove_trust_block_locked(self, digest: str) -> bool:
        if not self._config_path.exists():
            return False
        text = self._read_config_locked()
        if f"{_BEGIN_PREFIX}{digest}" not in text:
            return False
        updated = _remove_managed_block(text, digest)
        _atomic_write_text(self._config_path, updated)
        return True

    def acquire(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
        owner_pid: int | None = None,
    ) -> TrustLease:
        """Acquire a reference-counted trust lease for `workspace_path`."""
        canonical = _workspace_key(workspace_path)
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        lease_id = f"tl_{uuid.uuid4().hex[:12]}"

        with self._locked():
            journal = self._load_journal_locked()
            workspaces: dict[str, dict[str, Any]] = journal["workspaces"]
            ws_entry = workspaces.get(canonical)

            if ws_entry is None:
                config_text = self._read_config_locked()
                digest = _workspace_hash(canonical)
                already_managed = f"{_BEGIN_PREFIX}{digest}" in config_text
                preexisting = (not already_managed) and _has_preexisting_project_entry(
                    config_text, canonical
                )
                ws_entry = {
                    "digest": digest,
                    "preexisting": preexisting,
                    "leases": [],
                }
                workspaces[canonical] = ws_entry
                if not preexisting:
                    self._ensure_trust_block_locked(canonical)
            else:
                preexisting = bool(ws_entry.get("preexisting", False))

            ws_entry["leases"].append(
                {
                    "lease_id": lease_id,
                    "run_id": str(run_id),
                    "agent_id": agent_id,
                    "owner_pid": pid,
                    "created_at_ms": int(time.time() * 1000),
                }
            )
            self._save_journal_locked(journal)

        return TrustLease(
            lease_id=lease_id,
            harness="codex",
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=canonical,
            owner_pid=pid,
            preexisting=preexisting,
        )

    def release(self, lease_id: str) -> bool:
        """Release a previously acquired lease; remove managed trust when refcount hits 0."""
        with self._locked():
            journal = self._load_journal_locked()
            workspaces: dict[str, dict[str, Any]] = journal["workspaces"]
            found = False

            for canonical in list(workspaces.keys()):
                entry = workspaces[canonical]
                leases: list[dict[str, Any]] = entry.get("leases", [])
                remaining = [item for item in leases if item.get("lease_id") != lease_id]
                if len(remaining) == len(leases):
                    continue
                found = True
                if remaining:
                    entry["leases"] = remaining
                else:
                    del workspaces[canonical]
                    if not bool(entry.get("preexisting", False)):
                        self._remove_trust_block_locked(str(entry["digest"]))
                break

            if found:
                self._save_journal_locked(journal)
            return found

    def reconcile(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        """Reconcile stale leases (dead PIDs or inactive runs) and sweep orphaned trust blocks."""
        active_set = {str(r) for r in active_run_ids} if active_run_ids is not None else None
        removed_ids: list[str] = []
        cleaned_workspaces: list[str] = []
        retained_workspaces: list[str] = []

        with self._locked():
            journal = self._load_journal_locked()
            workspaces: dict[str, dict[str, Any]] = journal["workspaces"]
            live_digests: set[str] = set()

            for canonical in sorted(workspaces.keys()):
                entry = workspaces[canonical]
                leases: list[dict[str, Any]] = entry.get("leases", [])
                kept: list[dict[str, Any]] = []
                for item in leases:
                    pid = int(item.get("owner_pid", -1))
                    run_id_str = str(item.get("run_id", ""))
                    pid_alive = self._is_pid_alive(pid)
                    run_active = active_set is None or run_id_str in active_set
                    if pid_alive and run_active:
                        kept.append(item)
                    else:
                        removed_ids.append(str(item["lease_id"]))

                digest = str(entry["digest"])
                if kept:
                    entry["leases"] = kept
                    live_digests.add(digest)
                    retained_workspaces.append(canonical)
                else:
                    del workspaces[canonical]
                    if not bool(entry.get("preexisting", False)):
                        self._remove_trust_block_locked(digest)
                        cleaned_workspaces.append(canonical)

            # Sweep any orphaned managed blocks in config.toml that have no live journal entry
            # (e.g., crash after writing config.toml but before committing journal).
            config_text = self._read_config_locked()
            if config_text:
                for match in _MANAGED_BLOCK_RE.finditer(config_text):
                    digest = match.group(1)
                    if digest not in live_digests and self._remove_trust_block_locked(digest):
                        cleaned_workspaces.append(f"orphan:{digest}")

            self._save_journal_locked(journal)

        return TrustReconciliationReport(
            removed_lease_ids=tuple(removed_ids),
            cleaned_workspaces=tuple(cleaned_workspaces),
            retained_workspaces=tuple(retained_workspaces),
        )

    def active_leases(self) -> tuple[TrustLease, ...]:
        """Inspect all currently recorded trust leases."""
        with self._locked():
            journal = self._load_journal_locked()
            leases: list[TrustLease] = []
            for canonical, entry in sorted(journal["workspaces"].items()):
                preexisting = bool(entry.get("preexisting", False))
                for item in entry.get("leases", ()):
                    leases.append(
                        TrustLease(
                            lease_id=str(item["lease_id"]),
                            harness="codex",
                            run_id=RunId(str(item["run_id"])),
                            agent_id=str(item["agent_id"]),
                            workspace_path=canonical,
                            owner_pid=int(item["owner_pid"]),
                            preexisting=preexisting,
                        )
                    )
            return tuple(leases)


__all__ = ["CodexTrustJournal"]
