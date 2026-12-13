"""Host-side state for a local swarmhd: token files and binary lookup (M8-T1, ADR 0017).

Tokens are random secrets in `<state>/tokens/*.token` (0600, directory 0700). A client proves
which actor it is by reading one; swarmhd maps the token to that actor (arch §8.1).
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
from pathlib import Path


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


def binary_on_path(name: str) -> bool:
    return shutil.which(name) is not None


__all__ = ["binary_on_path", "read_or_create_token"]
