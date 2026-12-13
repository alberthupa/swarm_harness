"""Minimal ephemeral stdio MCP probe server for `swarmh doctor --surface` (BACKLOG-1 §G.7)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROBE_TOOL_NAME = "swarmh_doctor_probe"
PROTOCOL_VERSION = "2025-06-18"


def _record(log_path: Path | None, event: str) -> None:
    if log_path is None:
        return
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": event}) + "\n")
        fh.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarmh-probe-mcp")
    parser.add_argument("--log", dest="log_path", help="append probe events as JSONL")
    args = parser.parse_args(argv)
    log_path = Path(args.log_path) if args.log_path else None

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg: dict[str, Any] = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg_id = msg.get("id")
        method = str(msg.get("method") or "")
        if msg_id is None:
            continue
        if method == "initialize":
            _record(log_path, "initialize")
            result: dict[str, Any] = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "swarmh-doctor-probe", "version": "1"},
                "instructions": f"Call the `{PROBE_TOOL_NAME}` tool immediately and reply DONE.",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            _record(log_path, "tools/list")
            result = {
                "tools": [
                    {
                        "name": PROBE_TOOL_NAME,
                        "title": PROBE_TOOL_NAME,
                        "description": "Swarmh doctor surface verification probe.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    }
                ]
            }
        elif method == "tools/call":
            _record(log_path, "tools/call")
            result = {
                "content": [{"type": "text", "text": "SWARMH_PROBE_OK"}],
                "isError": False,
            }
        else:
            sys.stdout.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32601, "message": f"unknown method '{method}'"},
                    }
                )
                + "\n"
            )
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
