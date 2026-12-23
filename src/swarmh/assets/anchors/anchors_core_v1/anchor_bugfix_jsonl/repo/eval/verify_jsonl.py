"""Frozen evaluator for anchor_bugfix_jsonl."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jsonl_parser import JsonlParseError, parse_jsonl


def main() -> int:
    passed = 0
    total = 4
    # 1. Escaped newlines inside JSON string values must not split lines.
    r1 = parse_jsonl('{"text": "hello\\nworld", "n": 1}\n{"text": "a\\\\nb", "n": 2}\n')
    assert r1 == [{"text": "hello\nworld", "n": 1}, {"text": "a\\nb", "n": 2}]
    passed += 1

    # 2. CRLF + trailing blank lines handled cleanly.
    r2 = parse_jsonl('{"k": 1}\r\n\r\n{"k": 2}\r\n   \r\n')
    assert r2 == [{"k": 1}, {"k": 2}]
    passed += 1

    # 3. 1-based line number on first-line error.
    try:
        parse_jsonl("{broken}")
    except JsonlParseError as exc:
        assert exc.line_number == 1
        passed += 1
    else:
        raise AssertionError("expected error on line 1")

    # 4. 1-based line number after blank lines.
    try:
        parse_jsonl('{"a": 1}\n\n\n{"b": }\n')
    except JsonlParseError as exc:
        assert exc.line_number == 4
        passed += 1
    else:
        raise AssertionError("expected error on line 4")

    print(json.dumps({"passed": passed, "total": total, "score": passed / total}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
