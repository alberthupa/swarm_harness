"""Pure unit tests for progress log rendering and milestone validation (M0-T5)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from scripts.new_progress import render_progress_document, validate_milestone_id


def test_validate_milestone_id_accepts_valid_ids() -> None:
    assert validate_milestone_id("M0") == "M0"
    assert validate_milestone_id("m11") == "M11"


@pytest.mark.parametrize("bad_id", ["", "0", "M", "M100", "milestone-0", "../M0"])
def test_validate_milestone_id_rejects_invalid_ids(bad_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid milestone id"):
        validate_milestone_id(bad_id)


def test_render_progress_document_substitutes_placeholders() -> None:
    template = (
        "# <Milestone id> — <title>\n"
        "- Started: <ISO date> by <agent/model id>\n"
        "### <ISO timestamp> — <agent/model id>\n"
    )
    fixed_now = datetime(2026, 12, 6, 14, 30, 0, tzinfo=UTC)
    rendered = render_progress_document(
        template,
        "M0",
        title="Repo bootstrap & task check gate",
        now=fixed_now,
    )
    assert "# M0 — Repo bootstrap & task check gate" in rendered
    assert "- Started: 2026-12-06 by <agent/model id>" in rendered
    assert "### 2026-12-06T14:30:00Z — <agent/model id>" in rendered
