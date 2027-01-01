"""Path resolution for local project state (`.swarmh`) and global XDG learning/config homes (M12).

Pure stdlib module with zero internal imports (enforced by `.importlinter`):
both `swarmhd` and stateless clients (`swarmh` CLI, launcher) resolve identical paths.

Resolution order:
- Local state dir:   `--state-dir` -> `$SWARMH_STATE_DIR` -> `./.swarmh`
- Learning home:     `--learning-home` -> `$SWARMH_LEARNING_HOME` -> `$XDG_DATA_HOME/swarmh`
                     -> `~/.local/share/swarmh`
- User config path:  explicit path -> `$SWARMH_CONFIG_PATH` -> `$SWARMH_CONFIG_HOME/config.json`
                     -> `$XDG_CONFIG_HOME/swarmh/config.json` -> `~/.config/swarmh/config.json`
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_STATE_DIR_NAME = ".swarmh"
APP_DIR_NAME = "swarmh"
DAEMONS_DIR_NAME = "daemons"
LEDGER_FILENAME = "ledger.db"
USER_CONFIG_FILENAME = "config.json"
USER_ENV_FILENAME = ".env"
SOCKET_FILENAME = "swarmhd.sock"
WEB_INFO_FILENAME = "web.json"


def _env_nonempty(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def resolve_state_dir(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Resolve the project-local `.swarmh` state directory."""
    source = env if env is not None else os.environ
    raw: str | Path
    if explicit is not None and str(explicit).strip():
        raw = explicit
    else:
        from_env = _env_nonempty(source, "SWARMH_STATE_DIR")
        raw = from_env if from_env is not None else DEFAULT_STATE_DIR_NAME
    path = Path(raw).expanduser()
    if not path.is_absolute() and cwd is not None:
        return (cwd / path).resolve()
    return path.resolve()


def resolve_learning_home(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the global cross-repo learning home (ledger, genomes, bundles, suites)."""
    source = env if env is not None else os.environ
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    from_env = _env_nonempty(source, "SWARMH_LEARNING_HOME")
    if from_env is not None:
        return Path(from_env).expanduser().resolve()
    xdg_data = _env_nonempty(source, "XDG_DATA_HOME")
    if xdg_data is not None:
        return (Path(xdg_data).expanduser() / APP_DIR_NAME).resolve()
    base_home = home if home is not None else Path.home()
    return (base_home / ".local" / "share" / APP_DIR_NAME).resolve()


def resolve_daemons_dir(
    explicit_learning_home: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the global registry directory of running `swarmhd` instances."""
    return resolve_learning_home(explicit_learning_home, env=env, home=home) / DAEMONS_DIR_NAME


def daemon_registry_path(state_dir: str | Path, daemons_dir: Path) -> Path:
    """Deterministic registry file path for one `swarmhd` state directory."""
    key = hashlib.sha256(str(Path(state_dir).expanduser().resolve()).encode("utf-8")).hexdigest()[
        :16
    ]
    return daemons_dir / f"{key}.json"


def resolve_config_home(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the global user config directory."""
    source = env if env is not None else os.environ
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    from_env = _env_nonempty(source, "SWARMH_CONFIG_HOME")
    if from_env is not None:
        return Path(from_env).expanduser().resolve()
    xdg_config = _env_nonempty(source, "XDG_CONFIG_HOME")
    if xdg_config is not None:
        return (Path(xdg_config).expanduser() / APP_DIR_NAME).resolve()
    base_home = home if home is not None else Path.home()
    return (base_home / ".config" / APP_DIR_NAME).resolve()


def resolve_user_config_path(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the user-level JSON config file (`~/.config/swarmh/config.json`)."""
    source = env if env is not None else os.environ
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    from_env = _env_nonempty(source, "SWARMH_CONFIG_PATH")
    if from_env is not None:
        return Path(from_env).expanduser().resolve()
    return resolve_config_home(env=source, home=home) / USER_CONFIG_FILENAME


def resolve_user_env_path(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the user-level secrets `.env` file (`~/.config/swarmh/.env`)."""
    source = env if env is not None else os.environ
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    from_env = _env_nonempty(source, "SWARMH_ENV_FILE")
    if from_env is not None:
        return Path(from_env).expanduser().resolve()
    return resolve_config_home(env=source, home=home) / USER_ENV_FILENAME


@dataclass(frozen=True, slots=True)
class SwarmPaths:
    """Unified view of local project state and global XDG learning/config homes."""

    state_dir: Path
    learning_home: Path
    config_path: Path

    @classmethod
    def resolve(
        cls,
        *,
        state_dir: str | Path | None = None,
        learning_home: str | Path | None = None,
        config_path: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        cwd: Path | None = None,
    ) -> SwarmPaths:
        return cls(
            state_dir=resolve_state_dir(state_dir, env=env, cwd=cwd),
            learning_home=resolve_learning_home(learning_home, env=env, home=home),
            config_path=resolve_user_config_path(config_path, env=env, home=home),
        )

    # -- project-local paths (./.swarmh) ---------------------------------------------------

    @property
    def socket(self) -> Path:
        return self.state_dir / SOCKET_FILENAME

    @property
    def tokens(self) -> Path:
        return self.state_dir / "tokens"

    @property
    def store(self) -> Path:
        return self.state_dir / "store"

    @property
    def workspaces(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def web_info(self) -> Path:
        return self.state_dir / WEB_INFO_FILENAME

    @property
    def env_path(self) -> Path:
        return self.config_path.parent / USER_ENV_FILENAME

    # -- global learning home (~/.local/share/swarmh) --------------------------------------

    @property
    def daemons(self) -> Path:
        return self.learning_home / DAEMONS_DIR_NAME

    @property
    def ledger(self) -> Path:
        return self.learning_home / LEDGER_FILENAME

    @property
    def genomes(self) -> Path:
        return self.learning_home / "genomes"

    @property
    def bundles(self) -> Path:
        return self.learning_home / "bundles"

    @property
    def suites(self) -> Path:
        return self.learning_home / "suites"

    @property
    def anchors(self) -> Path:
        return self.suites / "anchors"

    @property
    def holdouts(self) -> Path:
        return self.suites / "holdouts"


__all__ = [
    "APP_DIR_NAME",
    "DAEMONS_DIR_NAME",
    "DEFAULT_STATE_DIR_NAME",
    "LEDGER_FILENAME",
    "SOCKET_FILENAME",
    "USER_CONFIG_FILENAME",
    "USER_ENV_FILENAME",
    "WEB_INFO_FILENAME",
    "SwarmPaths",
    "daemon_registry_path",
    "resolve_config_home",
    "resolve_daemons_dir",
    "resolve_learning_home",
    "resolve_state_dir",
    "resolve_user_config_path",
    "resolve_user_env_path",
]
