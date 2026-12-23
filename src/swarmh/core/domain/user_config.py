"""User-level configuration contract (`~/.config/swarmh/config.json`, M12, ADR 0024).

Stores non-secret, user-switchable preferences such as whether cloud Neon telemetry sync is
enabled. Credentials (e.g. `SWARMH_NEON_DATABASE_URL`) are strictly kept out of user config
files and read only from process environment variables.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

USER_CONFIG_SCHEMA_VERSION = 1
DEFAULT_NEON_BATCH_SIZE = 100
DEFAULT_NEON_FLUSH_INTERVAL_SECONDS = 2.0
DEFAULT_NEON_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class NeonConfig:
    """Switchable settings for Neon Serverless HTTPS trace/ledger sync (no secrets)."""

    enabled: bool = False
    batch_size: int = DEFAULT_NEON_BATCH_SIZE
    flush_interval_seconds: float = DEFAULT_NEON_FLUSH_INTERVAL_SECONDS
    timeout_seconds: float = DEFAULT_NEON_TIMEOUT_SECONDS
    instance_label: str | None = None

    def __post_init__(self) -> None:
        if self.batch_size < 1 or self.batch_size > 1000:
            msg = f"neon.batch_size must be in [1, 1000], got {self.batch_size}"
            raise ValueError(msg)
        if self.flush_interval_seconds <= 0:
            msg = f"neon.flush_interval_seconds must be > 0, got {self.flush_interval_seconds}"
            raise ValueError(msg)
        if self.timeout_seconds <= 0:
            msg = f"neon.timeout_seconds must be > 0, got {self.timeout_seconds}"
            raise ValueError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "batch_size": self.batch_size,
            "flush_interval_seconds": self.flush_interval_seconds,
            "timeout_seconds": self.timeout_seconds,
            "instance_label": self.instance_label,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NeonConfig:
        raw_label = data.get("instance_label")
        label = str(raw_label).strip() if raw_label not in (None, "") else None
        return cls(
            enabled=bool(data.get("enabled", False)),
            batch_size=int(data.get("batch_size", DEFAULT_NEON_BATCH_SIZE)),
            flush_interval_seconds=float(
                data.get("flush_interval_seconds", DEFAULT_NEON_FLUSH_INTERVAL_SECONDS)
            ),
            timeout_seconds=float(data.get("timeout_seconds", DEFAULT_NEON_TIMEOUT_SECONDS)),
            instance_label=label,
        )


@dataclass(frozen=True, slots=True)
class UserConfig:
    """User-level swarmh preferences persisted at `$XDG_CONFIG_HOME/swarmh/config.json`."""

    schema_version: int = USER_CONFIG_SCHEMA_VERSION
    neon: NeonConfig = field(default_factory=NeonConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "neon": self.neon.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UserConfig:
        raw_neon = data.get("neon")
        neon = NeonConfig.from_dict(raw_neon) if isinstance(raw_neon, Mapping) else NeonConfig()
        return cls(
            schema_version=int(data.get("schema_version", USER_CONFIG_SCHEMA_VERSION)),
            neon=neon,
        )


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse simple `KEY=VALUE` / `export KEY=VALUE` dotenv lines (pure stdlib).

    Supports single/double-quoted values, blank lines, and `#` comments.
    """
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        values[key] = val
    return values


@runtime_checkable
class UserConfigPort(Protocol):
    """Persistence port for user-level configuration (implemented in `adapters/user_config`)."""

    @property
    def path(self) -> str | None: ...

    def load(self) -> UserConfig: ...

    def save(self, config: UserConfig) -> None: ...


@runtime_checkable
class UserEnvPort(Protocol):
    """Read-only port for user-level secret dotenv files (`~/.config/swarmh/.env`)."""

    @property
    def path(self) -> str | None: ...

    def get(self, key: str) -> str | None: ...


__all__ = [
    "DEFAULT_NEON_BATCH_SIZE",
    "DEFAULT_NEON_FLUSH_INTERVAL_SECONDS",
    "DEFAULT_NEON_TIMEOUT_SECONDS",
    "USER_CONFIG_SCHEMA_VERSION",
    "NeonConfig",
    "UserConfig",
    "UserConfigPort",
    "UserEnvPort",
    "parse_dotenv",
]
