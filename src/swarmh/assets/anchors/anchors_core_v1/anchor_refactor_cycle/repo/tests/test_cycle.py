"""Tests for acyclic pkg imports and calculations."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pkg import LineItem, apply_discount, line_total


def test_pricing() -> None:
    item = LineItem("widget", unit_price=10.0, qty=2)
    assert line_total(item) == 22.0
    assert apply_discount(item, 0.25) == 16.5


if __name__ == "__main__":
    test_pricing()
    print("OK")
