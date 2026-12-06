"""Bootstrap architecture test placeholder (expanded in M0-T4)."""

from __future__ import annotations

from pathlib import Path


def test_importlinter_config_exists() -> None:
    assert Path(".importlinter").is_file()
