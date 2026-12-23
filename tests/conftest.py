"""Suite-wide test guards."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.storage_sqlite import SqliteStorageAdapter


@pytest.fixture(autouse=True)
def _isolate_xdg_learning_and_config(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep tests isolated from the host user's `~/.local/share/swarmh` and `~/.config/swarmh`."""
    base: Path = tmp_path_factory.mktemp("swarmh-xdg")
    monkeypatch.setenv("SWARMH_LEARNING_HOME", str(base / "learning"))
    monkeypatch.setenv("SWARMH_CONFIG_HOME", str(base / "config"))
    monkeypatch.delenv("SWARMH_CONFIG_PATH", raising=False)
    monkeypatch.delenv("SWARMH_ENV_FILE", raising=False)
    monkeypatch.delenv("SWARMH_NEON_SYNC", raising=False)


_created: list[SqliteStorageAdapter] = []
_original_init = SqliteStorageAdapter.__init__


def _tracking_init(self: SqliteStorageAdapter, *args: Any, **kwargs: Any) -> None:
    _original_init(self, *args, **kwargs)
    _created.append(self)


SqliteStorageAdapter.__init__ = _tracking_init  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def _no_leaked_sqlite_adapters(request: pytest.FixtureRequest) -> Iterator[None]:
    """M6-T7: every SqliteStorageAdapter a test opens must be closed by that test.

    Leaked connections used to surface nondeterministically as a GC-time
    `PytestUnraisableExceptionWarning`. Here a leak fails the test that caused it, and the
    connection is closed so it cannot spill into a later test.
    """
    start = len(_created)
    yield
    leaked: list[str] = []
    for adapter in _created[start:]:
        try:
            adapter._conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            continue  # closed
        leaked.append(str(adapter.db_path))
        adapter.close()
    del _created[start:]
    if leaked:
        pytest.fail(f"SqliteStorageAdapter left open by {request.node.nodeid}: {leaked}")
