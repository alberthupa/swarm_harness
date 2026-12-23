"""Clean reference implementation for anchor_bugfix_jsonl."""

from __future__ import annotations

import json
from typing import Any


class JsonlParseError(ValueError):
    """Raised on malformed JSONL input with a 1-based line number."""

    def __init__(self, line_number: int, detail: str) -> None:
        self.line_number = line_number
        super().__init__(f"line {line_number}: {detail}")


def parse_jsonl(text: str) -> list[Any]:
    """Parse newline-delimited JSON objects/values, skipping blank lines."""
    records: list[Any] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise JsonlParseError(line_no, exc.msg) from exc
    return records
