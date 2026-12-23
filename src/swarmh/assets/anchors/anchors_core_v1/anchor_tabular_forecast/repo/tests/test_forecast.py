"""Smoke test for forecast output schema."""

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_predictions_schema() -> None:
    with (ROOT / "predictions.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 10
    assert all(r["id"] and r["y_pred"] for r in rows)


if __name__ == "__main__":
    test_predictions_schema()
    print("OK")
