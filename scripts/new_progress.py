"""Create a milestone progress file from progress/TEMPLATE.md (project.md §4)."""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

MILESTONE_RE = re.compile(r"^M[0-9]{1,2}$")
DEFAULT_PROGRESS_DIR = Path(__file__).resolve().parents[1] / "progress"


def validate_milestone_id(milestone_id: str) -> str:
    """Validate and normalize a milestone identifier like M0 or M11."""
    normalized = milestone_id.strip().upper()
    if not MILESTONE_RE.match(normalized):
        msg = f"Invalid milestone id '{milestone_id}'. Expected format like M0, M1, M11."
        raise ValueError(msg)
    return normalized


def render_progress_document(
    template: str,
    milestone_id: str,
    *,
    title: str | None = None,
    now: datetime | None = None,
) -> str:
    """Populate template placeholders for a new milestone progress log."""
    normalized_id = validate_milestone_id(milestone_id)
    current = now if now is not None else datetime.now(tz=UTC)
    iso_date = current.date().isoformat()
    iso_ts = current.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    rendered = template.replace("<Milestone id>", normalized_id)
    rendered = rendered.replace("<ISO date>", iso_date)
    rendered = rendered.replace("<ISO timestamp>", iso_ts)
    if title is not None:
        rendered = rendered.replace("<title>", title)
    return rendered


def create_progress_file(
    milestone_id: str,
    *,
    title: str | None = None,
    progress_dir: Path = DEFAULT_PROGRESS_DIR,
    now: datetime | None = None,
) -> Path:
    """Create progress/<MILESTONE>.md from progress/TEMPLATE.md without overwriting."""
    normalized_id = validate_milestone_id(milestone_id)
    template_path = progress_dir / "TEMPLATE.md"
    if not template_path.is_file():
        msg = f"Template not found at {template_path}"
        raise FileNotFoundError(msg)

    target_path = progress_dir / f"{normalized_id}.md"
    if target_path.exists():
        msg = (
            f"Progress file already exists: {target_path}. "
            "Progress logs are append-only and must not be overwritten."
        )
        raise FileExistsError(msg)

    template_text = template_path.read_text(encoding="utf-8")
    rendered = render_progress_document(template_text, normalized_id, title=title, now=now)
    target_path.write_text(rendered, encoding="utf-8")
    return target_path


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: new_progress.py <MILESTONE> [TITLE]", file=sys.stderr)
        return 2

    milestone_id = argv[1]
    title = " ".join(argv[2:]).strip() if len(argv) > 2 else None
    try:
        created = create_progress_file(milestone_id, title=title or None)
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Created {created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
