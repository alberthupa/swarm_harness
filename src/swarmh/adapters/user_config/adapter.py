"""User config adapters implementing `UserConfigPort` (M12, ADR 0024)."""

from __future__ import annotations

import contextlib
import json
import os
import threading
from pathlib import Path

from swarmh.core.domain import UserConfig


class JsonUserConfigAdapter:
    """Atomic JSON file persistence for `~/.config/swarmh/config.json` (mode 0600)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser().resolve()
        self._lock = threading.RLock()

    @property
    def path(self) -> str:
        return str(self._path)

    def load(self) -> UserConfig:
        with self._lock:
            if not self._path.exists():
                return UserConfig()
            raw = self._path.read_text(encoding="utf-8")
            if not raw.strip():
                return UserConfig()
            data = json.loads(raw)
            if not isinstance(data, dict):
                msg = f"user config {self._path} must be a JSON object"
                raise ValueError(msg)
            return UserConfig.from_dict(data)

    def save(self, config: UserConfig) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(f"{self._path.suffix}.tmp.{os.getpid()}")
            payload = json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n"
            tmp.write_text(payload, encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)


class InMemoryUserConfigAdapter:
    """In-memory `UserConfigPort` double for pure unit and module tests."""

    def __init__(self, initial: UserConfig | None = None) -> None:
        self._config = initial if initial is not None else UserConfig()
        self._lock = threading.RLock()

    @property
    def path(self) -> str | None:
        return None

    def load(self) -> UserConfig:
        with self._lock:
            return self._config

    def save(self, config: UserConfig) -> None:
        with self._lock:
            self._config = config


__all__ = ["InMemoryUserConfigAdapter", "JsonUserConfigAdapter"]
