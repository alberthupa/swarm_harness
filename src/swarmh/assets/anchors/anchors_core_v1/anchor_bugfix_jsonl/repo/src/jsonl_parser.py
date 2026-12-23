"""Compact JSONL parser with subtle off-by-one & escaped-newline bugs."""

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
    # BUG 1: naive split on literal '\\n' corrupts JSON strings containing escaped newlines!
    normalized = text.replace("\\n", "\n")
    records: list[Any] = []
    # BUG 2: 0-based line numbers instead of 1-based!
    for idx, raw_line in enumerate(normalized.split("\n")):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise JsonlParseError(idx, exc.msg) from exc
    return records
