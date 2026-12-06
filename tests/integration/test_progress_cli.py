"""Integration tests for progress/TEMPLATE.md and progress:new file creation (M0-T5)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.new_progress import create_progress_file

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_create_progress_file_from_real_template_and_no_overwrite(tmp_path: Path) -> None:
    progress_dir = tmp_path / "progress"
    progress_dir.mkdir()
    shutil.copy2(REPO_ROOT / "progress" / "TEMPLATE.md", progress_dir / "TEMPLATE.md")

    fixed_now = datetime(2026, 12, 6, 14, 45, 0, tzinfo=UTC)
    created = create_progress_file(
        "M0",
        title="Repo bootstrap & task check gate",
        progress_dir=progress_dir,
        now=fixed_now,
    )
    assert created == progress_dir / "M0.md"
    content = created.read_text(encoding="utf-8")
    assert content.startswith("# M0 — Repo bootstrap & task check gate")
    assert "## Status" in content
    assert "## Task checklist" in content
    assert "## Log (append-only, newest last)" in content
    assert "## Definition of Done (filled at close)" in content
    assert "## Handoff note" in content

    with pytest.raises(FileExistsError, match="append-only"):
        create_progress_file("M0", progress_dir=progress_dir, now=fixed_now)
