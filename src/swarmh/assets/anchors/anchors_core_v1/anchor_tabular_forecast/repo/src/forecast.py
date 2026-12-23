"""Baseline naive constant-zero forecast script (high RMSE, incomplete rows)."""

from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    with (ROOT / "data" / "test_features.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    with (ROOT / "predictions.csv").open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["id", "y_pred"])
        for row in rows[:5]:
            writer.writerow([row["id"], "0.0"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
