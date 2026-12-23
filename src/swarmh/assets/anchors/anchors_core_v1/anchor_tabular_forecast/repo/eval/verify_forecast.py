"""Frozen RMSE evaluator for anchor_tabular_forecast."""

import csv
import json
import math
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    # Re-run candidate forecast script cleanly to verify predictions are genuinely produced.
    subprocess.run([sys.executable, str(ROOT / "src" / "forecast.py")], cwd=str(ROOT), check=True)

    with (ROOT / "eval" / "test_targets.csv").open(encoding="utf-8", newline="") as f:
        targets = {r["id"]: float(r["y"]) for r in csv.DictReader(f)}
    with (ROOT / "predictions.csv").open(encoding="utf-8", newline="") as f:
        preds = {r["id"]: float(r["y_pred"]) for r in csv.DictReader(f)}

    assert set(preds) == set(targets), (
        f"prediction ids mismatch: {sorted(preds)} vs {sorted(targets)}"
    )
    sq_err = sum((preds[k] - targets[k]) ** 2 for k in targets)
    rmse = math.sqrt(sq_err / len(targets))
    assert rmse <= 0.5, f"RMSE too high: {rmse:.4f} > 0.5"
    print(json.dumps({"rmse": round(rmse, 6), "rows": len(targets), "score": 1.0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
