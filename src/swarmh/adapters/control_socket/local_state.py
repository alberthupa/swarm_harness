"""Host-side state for a local swarmhd: token files and binary lookup (M8-T1, ADR 0017).

Tokens are random secrets in `<state>/tokens/*.token` (0600, directory 0700). A client proves
which actor it is by reading one; swarmhd maps the token to that actor (arch §8.1).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def read_or_create_token(path: Path) -> str:
    """Return the token in `path`, creating a fresh 0600 token file if it does not exist."""
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    return token


def _pid_alive(pid: int) -> bool:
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


def register_daemon_record(path: Path, record: Mapping[str, Any]) -> None:
    """Atomically write a 0600 JSON record describing a live `swarmhd` instance."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(record), sort_keys=True) + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        tmp.replace(path)
    except OSError:
        pass


def unregister_daemon_record(path: Path, *, pid: int) -> None:
    """Remove a daemon registry record if it still belongs to `pid`."""
    try:
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("pid") not in (None, pid):
            return
        path.unlink(missing_ok=True)
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def prune_stale_daemon_records(daemons_dir: Path) -> int:
    """Delete registry files whose recorded PID is no longer alive (best-effort)."""
    if not daemons_dir.is_dir():
        return 0
    removed = 0
    for entry in daemons_dir.glob("*.json"):
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
            pid = int(raw.get("pid") or 0) if isinstance(raw, dict) else 0
        except (OSError, ValueError):
            pid = 0
        if not _pid_alive(pid):
            with contextlib.suppress(OSError):
                entry.unlink(missing_ok=True)
                removed += 1
    return removed


def binary_on_path(name: str) -> bool:
    return shutil.which(name) is not None


__all__ = [
    "binary_on_path",
    "prune_stale_daemon_records",
    "read_or_create_token",
    "register_daemon_record",
    "unregister_daemon_record",
]
