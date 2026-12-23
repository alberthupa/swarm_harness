"""Frozen evaluator for anchor_feature_cli_filter."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src" / "cli_filter.py"

DATA = [
    {"id": 1, "env": "prod", "status": "ok", "cost": 10},
    {"id": 2, "env": "dev", "status": "ok", "cost": 5},
    {"id": 3, "env": "prod", "status": "fail", "cost": 20},
    {"id": 4, "env": "prod", "status": "ok", "cost": 30},
]


def _run(*args: str) -> list[dict]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=json.dumps(DATA),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def main() -> int:
    # 1. Existing flags still work.
    assert _run("--limit", "2", "--fields", "id,env") == [
        {"id": 1, "env": "prod"},
        {"id": 2, "env": "dev"},
    ]
    # 2. Single --where equality predicate.
    assert [r["id"] for r in _run("--where", "env=prod")] == [1, 3, 4]
    # 3. Multiple --where predicates including != plus --limit + --fields.
    assert _run(
        "--where", "env=prod", "--where", "status!=fail", "--limit", "1", "--fields", "id"
    ) == [{"id": 1}]
    print(json.dumps({"passed": 3, "total": 3, "score": 1.0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
