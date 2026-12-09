"""Journaled, reference-counted workspace trust for Antigravity CLI settings.json (ADR 0022).

`agy` prompts interactively to trust unfamiliar directories unless the exact resolved path
appears in `~/.gemini/antigravity-cli/settings.json` under `trustedWorkspaces`. This journal
records every entry we add so pre-existing user entries are preserved, overlapping leases
share one entry, and dead-PID / inactive-run leases are cleaned up on boot.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import RunId, TrustLease, TrustReconciliationReport

_JOURNAL_SCHEMA_VERSION = 1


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
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class AgyTrustJournal:
    """Reference-counted trust journal over `settings.json` (`trustedWorkspaces`)."""

    def __init__(
        self,
        *,
        settings_path: Path,
        journal_path: Path | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
    ) -> None:
        self._settings_path = Path(settings_path)
        self._journal_path = (
            Path(journal_path)
            if journal_path is not None
            else self._settings_path.parent / "swarm_trust_journal.json"
        )
        self._lock_path = self._journal_path.with_suffix(".lock")
        self._is_pid_alive = is_pid_alive if is_pid_alive is not None else _default_is_pid_alive

    @property
    def settings_path(self) -> Path:
        return self._settings_path

    @property
    def journal_path(self) -> Path:
        return self._journal_path

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _read_settings(self) -> dict[str, Any]:
        if not self._settings_path.exists():
            return {}
        raw = self._settings_path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return dict(data) if isinstance(data, Mapping) else {}

    def _write_settings(self, data: Mapping[str, Any]) -> None:
        _atomic_write_text(self._settings_path, json.dumps(dict(data), indent=2) + "\n")

    def _read_journal(self) -> dict[str, Any]:
        if not self._journal_path.exists():
            return {"version": _JOURNAL_SCHEMA_VERSION, "leases": {}, "owned_paths": []}
        raw = self._journal_path.read_text(encoding="utf-8").strip()
        if not raw:
            return {"version": _JOURNAL_SCHEMA_VERSION, "leases": {}, "owned_paths": []}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"version": _JOURNAL_SCHEMA_VERSION, "leases": {}, "owned_paths": []}
        leases = data.get("leases")
        owned = data.get("owned_paths")
        return {
            "version": int(data.get("version", _JOURNAL_SCHEMA_VERSION)),
            "leases": dict(leases) if isinstance(leases, Mapping) else {},
            "owned_paths": list(owned) if isinstance(owned, list) else [],
        }

    def _write_journal(self, journal: Mapping[str, Any]) -> None:
        _atomic_write_text(
            self._journal_path,
            json.dumps(dict(journal), indent=2, sort_keys=True) + "\n",
        )

    def _canonical(self, workspace_path: str) -> str:
        return str(Path(workspace_path).expanduser().resolve())

    def acquire(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
        owner_pid: int | None = None,
    ) -> TrustLease:
        canonical = self._canonical(workspace_path)
        pid = os.getpid() if owner_pid is None else owner_pid
        lease = TrustLease(
            lease_id=f"agy_{uuid.uuid4().hex[:12]}",
            harness="agy",
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=canonical,
            owner_pid=pid,
        )
        with self._locked():
            journal = self._read_journal()
            settings = self._read_settings()
            trusted_raw = settings.get("trustedWorkspaces")
            trusted = [str(p) for p in trusted_raw] if isinstance(trusted_raw, list) else []

            if canonical not in trusted:
                trusted.append(canonical)
                settings["trustedWorkspaces"] = trusted
                self._write_settings(settings)
                if canonical not in journal["owned_paths"]:
                    journal["owned_paths"].append(canonical)

            journal["leases"][lease.lease_id] = {
                "lease_id": lease.lease_id,
                "run_id": str(lease.run_id),
                "agent_id": lease.agent_id,
                "workspace_path": canonical,
                "owner_pid": pid,
            }
            self._write_journal(journal)
        return lease

    def release(self, lease_id: str) -> bool:
        with self._locked():
            journal = self._read_journal()
            rec = journal["leases"].pop(lease_id, None)
            if rec is None:
                return False
            path = str(rec["workspace_path"])
            still_held = any(
                str(other["workspace_path"]) == path for other in journal["leases"].values()
            )
            if not still_held and path in journal["owned_paths"]:
                journal["owned_paths"].remove(path)
                self._remove_trusted_path(path)
            self._write_journal(journal)
            return True

    def reconcile(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        active_set = {str(rid) for rid in active_run_ids} if active_run_ids is not None else None
        removed_ids: list[str] = []
        removed_paths: list[str] = []

        with self._locked():
            journal = self._read_journal()
            for lease_id, rec in sorted(list(journal["leases"].items())):
                pid = int(rec.get("owner_pid", 0))
                run_id = str(rec.get("run_id", ""))
                stale_pid = not self._is_pid_alive(pid)
                stale_run = active_set is not None and run_id not in active_set
                if stale_pid or stale_run:
                    journal["leases"].pop(lease_id, None)
                    removed_ids.append(lease_id)

            active_paths = {str(rec["workspace_path"]) for rec in journal["leases"].values()}
            remaining_owned: list[str] = []
            for path in list(journal["owned_paths"]):
                if path in active_paths:
                    remaining_owned.append(path)
                else:
                    if self._remove_trusted_path(path):
                        removed_paths.append(path)
            journal["owned_paths"] = remaining_owned
            if removed_ids or removed_paths:
                self._write_journal(journal)

        return TrustReconciliationReport(
            removed_lease_ids=tuple(removed_ids),
            cleaned_workspaces=tuple(removed_paths),
            retained_workspaces=tuple(remaining_owned),
        )

    def active_leases(self) -> tuple[TrustLease, ...]:
        with self._locked():
            journal = self._read_journal()
            return tuple(
                TrustLease(
                    lease_id=str(rec["lease_id"]),
                    harness="agy",
                    run_id=RunId(str(rec["run_id"])),
                    agent_id=str(rec["agent_id"]),
                    workspace_path=str(rec["workspace_path"]),
                    owner_pid=int(rec["owner_pid"]),
                )
                for _, rec in sorted(journal["leases"].items())
            )

    def _remove_trusted_path(self, path: str) -> bool:
        if not self._settings_path.exists():
            return False
        settings = self._read_settings()
        trusted_raw = settings.get("trustedWorkspaces")
        if not isinstance(trusted_raw, list):
            return False
        filtered = [str(p) for p in trusted_raw if str(p) != path]
        if len(filtered) == len(trusted_raw):
            return False
        settings["trustedWorkspaces"] = filtered
        self._write_settings(settings)
        return True


__all__ = ["AgyTrustJournal"]
