"""Correctness tests for dedup_preserve_order."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dedup import dedup_preserve_order


def test_order_preserved() -> None:
    assert dedup_preserve_order(["b", "a", "b", "c", "a"]) == ["b", "a", "c"]
    assert dedup_preserve_order([]) == []


if __name__ == "__main__":
    test_order_preserved()
    print("OK")
