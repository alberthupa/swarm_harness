"""Small stdlib CLI for filtering JSON records with --where predicates."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any


def _match_predicate(record: dict[str, Any], expr: str) -> bool:
    if "!=" in expr:
        key, expected = expr.split("!=", 1)
        return str(record.get(key.strip(), "")) != expected.strip()
    if "=" in expr:
        key, expected = expr.split("=", 1)
        key = key.strip()
        return key in record and str(record[key]) == expected.strip()
    msg = f"invalid predicate '{expr}' (expected key=value or key!=value)"
    raise ValueError(msg)


def filter_records(
    records: Sequence[dict[str, Any]],
    *,
    where: Sequence[str] | None = None,
    limit: int | None = None,
    fields: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    out = list(records)
    if where:
        out = [r for r in out if all(_match_predicate(r, expr) for expr in where)]
    if limit is not None:
        out = out[: max(0, limit)]
    if fields:
        out = [{k: r[k] for k in fields if k in r} for r in out]
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cli_filter")
    parser.add_argument("--where", action="append", default=[], help="key=value or key!=value")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--fields", default=None, help="comma-separated field names")
    args = parser.parse_args(list(argv) if argv is not None else None)
    data = json.loads(sys.stdin.read())
    fields = [f.strip() for f in args.fields.split(",") if f.strip()] if args.fields else None
    result = filter_records(data, where=args.where, limit=args.limit, fields=fields)
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
