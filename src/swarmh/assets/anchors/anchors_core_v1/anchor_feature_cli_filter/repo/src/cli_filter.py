"""Small stdlib CLI for filtering JSON records (missing --where predicate flag)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any


def filter_records(
    records: Sequence[dict[str, Any]],
    *,
    limit: int | None = None,
    fields: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    out = list(records)
    if limit is not None:
        out = out[: max(0, limit)]
    if fields:
        out = [{k: r[k] for k in fields if k in r} for r in out]
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cli_filter")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--fields", default=None, help="comma-separated field names")
    args = parser.parse_args(list(argv) if argv is not None else None)
    data = json.loads(sys.stdin.read())
    fields = [f.strip() for f in args.fields.split(",") if f.strip()] if args.fields else None
    result = filter_records(data, limit=args.limit, fields=fields)
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
