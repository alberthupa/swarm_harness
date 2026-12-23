"""Public tests for jsonl_parser."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jsonl_parser import JsonlParseError, parse_jsonl


def test_basic_records() -> None:
    assert parse_jsonl('{"a": 1}\n{"b": 2}\n') == [{"a": 1}, {"b": 2}]


def test_escaped_newline_preserved() -> None:
    raw = '{"msg": "line1\\nline2"}\r\n\r\n{"ok": true}\r\n'
    assert parse_jsonl(raw) == [{"msg": "line1\nline2"}, {"ok": True}]


def test_one_based_error_line() -> None:
    try:
        parse_jsonl('{"ok": 1}\n\n{bad}\n')
    except JsonlParseError as exc:
        assert exc.line_number == 3, f"expected line 3, got {exc.line_number}"
    else:
        raise AssertionError("expected JsonlParseError")


if __name__ == "__main__":
    test_basic_records()
    test_escaped_newline_preserved()
    test_one_based_error_line()
    print("OK")
