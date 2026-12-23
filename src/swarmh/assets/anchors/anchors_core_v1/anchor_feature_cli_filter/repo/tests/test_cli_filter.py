"""Existing tests for cli_filter."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cli_filter import filter_records


def test_limit_and_fields() -> None:
    rows = [{"id": 1, "env": "prod", "ok": True}, {"id": 2, "env": "dev", "ok": False}]
    assert filter_records(rows, limit=1, fields=["id"]) == [{"id": 1}]


if __name__ == "__main__":
    test_limit_and_fields()
    print("OK")
