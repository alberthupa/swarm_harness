"""Closed-form stdlib 3x3 OLS regression pipeline for anchor_tabular_forecast."""

from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _solve_3x3(a: list[list[float]], b: list[float]) -> tuple[float, float, float]:
    m = [[*row[:], rhs] for row, rhs in zip(a, b, strict=True)]
    for col in range(3):
        pivot = max(range(col, 3), key=lambda r: abs(m[r][col]))
        m[col], m[pivot] = m[pivot], m[col]
        div = m[col][col]
        for j in range(col, 4):
            m[col][j] /= div
        for r in range(3):
            if r != col:
                factor = m[r][col]
                for j in range(col, 4):
                    m[r][j] -= factor * m[col][j]
    return m[0][3], m[1][3], m[2][3]


def fit_and_predict(root: Path = ROOT) -> list[tuple[str, float]]:
    with (root / "data" / "train.csv").open(encoding="utf-8", newline="") as f:
        train = list(csv.DictReader(f))
    xtx = [[0.0] * 3 for _ in range(3)]
    xty = [0.0] * 3
    for r in train:
        vec = [1.0, float(r["x1"]), float(r["x2"])]
        y = float(r["y"])
        for i in range(3):
            xty[i] += vec[i] * y
            for j in range(3):
                xtx[i][j] += vec[i] * vec[j]
    w0, w1, w2 = _solve_3x3(xtx, xty)

    preds: list[tuple[str, float]] = []
    with (root / "data" / "test_features.csv").open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            yhat = w0 + w1 * float(r["x1"]) + w2 * float(r["x2"])
            preds.append((r["id"], round(yhat, 6)))
    with (root / "predictions.csv").open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["id", "y_pred"])
        for row_id, yhat in preds:
            writer.writerow([row_id, f"{yhat:.6f}"])
    return preds


def main() -> int:
    fit_and_predict()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
