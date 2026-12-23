"""User config adapters implementing `UserConfigPort` (M12, ADR 0024)."""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path

from swarmh.core.domain import UserConfig, parse_dotenv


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


class DotEnvUserEnvAdapter:
    """Read-only loader for `~/.config/swarmh/.env` (`UserEnvPort`).

    Reads fresh on lookup so rotating a secret in `.env` works immediately without restarting
    `swarmhd`. Never writes or logs secret contents.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser().resolve()

    @property
    def path(self) -> str:
        return str(self._path)

    def get(self, key: str) -> str | None:
        try:
            if not self._path.is_file():
                return None
            raw = self._path.read_text(encoding="utf-8")
        except OSError:
            return None
        val = parse_dotenv(raw).get(key)
        return val.strip() if val is not None and val.strip() else None


class InMemoryUserEnvAdapter:
    """In-memory `UserEnvPort` double for unit and integration tests."""

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values = {str(k): str(v) for k, v in (values or {}).items()}

    @property
    def path(self) -> str | None:
        return None

    def get(self, key: str) -> str | None:
        val = self._values.get(key)
        return val.strip() if val is not None and val.strip() else None


__all__ = [
    "DotEnvUserEnvAdapter",
    "InMemoryUserConfigAdapter",
    "InMemoryUserEnvAdapter",
    "JsonUserConfigAdapter",
]
