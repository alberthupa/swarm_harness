"""MCP stdio server for an LLM operator agent (M8-T4, arch §14).

An MCP host (Claude Code, Codex, any MCP client) launches `python -m
swarm_harness.clients.operator --state-dir DIR` and gets one tool per registry primitive —
the list comes from swarmd (`tools/list`), so it is the registry, not a copy. Calling a
primitive tool does **not** execute it: it returns a preview (validated by swarmd against the
registry) with a `preview_id`. Only `confirm_preview` submits, through the command bus, as
the `operator` actor. The model translates intent; the gate and the authority stay in swarmd.

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout (MCP stdio).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import Any, TextIO

from swarm_harness.clients.operator.agent import OperatorAgent
from swarm_harness.clients.operator.translator import ProposedCall
from swarm_harness.sdk import RpcError, SwarmClient

MCP_PROTOCOL_VERSION = "2025-06-18"
CONFIRM_TOOL = "confirm_preview"
TRANSLATE_TOOL = "operator_request"

INSTRUCTIONS = (
    "You are the Swarm Harness operator. Each tool is one registry primitive. Calling it only "
    "PREVIEWS the command (validated, not executed) and returns a preview_id. Show the preview "
    f"to the user and call {CONFIRM_TOOL} with that preview_id only once they agree. "
    f"{TRANSLATE_TOOL} turns a plain-language request into previewed primitives."
)


def _text(data: Any, *, error: bool = False) -> dict[str, Any]:
    body = data if isinstance(data, str) else json.dumps(data, indent=2, sort_keys=True)
    result: dict[str, Any] = {"content": [{"type": "text", "text": body}], "isError": error}
    if isinstance(data, dict):
        result["structuredContent"] = data
    return result


class OperatorMcpServer:
    def __init__(self, client: SwarmClient, *, agent: OperatorAgent | None = None) -> None:
        self.client = client
        self.agent = agent if agent is not None else OperatorAgent(client)
        self._tools: list[dict[str, Any]] = []
        self._primitive_by_tool: dict[str, str] = {}

    def _load_tools(self) -> None:
        if self._tools:
            return
        for tool in self.client.call("tools/list")["tools"]:
            self._primitive_by_tool[str(tool["name"])] = str(tool["title"])
            self._tools.append(
                {**tool, "description": "PREVIEW ONLY (confirm to execute). " + tool["description"]}
            )
        self._tools.append(
            {
                "name": CONFIRM_TOOL,
                "title": "Execute a preview",
                "description": "Submit every valid command of a preview through the command bus.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"preview_id": {"type": "string"}},
                    "required": ["preview_id"],
                    "additionalProperties": False,
                },
            }
        )
        self._tools.append(
            {
                "name": TRANSLATE_TOOL,
                "title": "Plain-language request",
                "description": "Translate a request (e.g. 'approve all', 'pause the run') into "
                "previewed primitives with the built-in rule translator.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"run_id": {"type": "string"}, "text": {"type": "string"}},
                    "required": ["run_id", "text"],
                    "additionalProperties": False,
                },
            }
        )

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if msg_id is None:  # notification (e.g. notifications/initialized)
            return None
        try:
            result = self._dispatch(str(method), params)
        except (RpcError, KeyError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(exc)}}
        if result is None:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"unknown method '{method}'"},
            }
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
        if method == "initialize":
            return {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "swarm-operator", "version": "1"},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            self._load_tools()
            return {"tools": self._tools}
        if method == "tools/call":
            self._load_tools()
            return self._call(str(params.get("name")), dict(params.get("arguments") or {}))
        return None

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == CONFIRM_TOOL:
            preview_id = str(arguments.get("preview_id"))
            preview = self.agent.get(preview_id)
            if preview is None:
                return _text(f"unknown preview '{preview_id}'", error=True)
            if preview.executed:
                return _text(f"preview '{preview_id}' was already executed", error=True)
            replies = self.agent.execute(preview_id)
            summary = [
                {
                    "command_id": r["command_id"],
                    "status": r["status"],
                    "error_code": r.get("error_code"),
                    "reason": r.get("reason"),
                }
                for r in replies
            ]
            return _text(
                {"executed": summary}, error=any(r["status"] == "rejected" for r in replies)
            )
        if name == TRANSLATE_TOOL:
            preview = self.agent.preview(str(arguments["run_id"]), str(arguments["text"]))
            if not preview.items:
                return _text("no primitive matches that request", error=True)
            return _text(preview.to_dict())
        primitive = self._primitive_by_tool.get(name)
        if primitive is None:
            return _text(f"unknown tool '{name}'", error=True)
        call = ProposedCall(
            primitive,
            dict(arguments.get("params") or {}),
            str(arguments.get("mode", "command")),
            str(arguments.get("justification", "")),
        )
        preview = self.agent.preview_calls(
            str(arguments.get("run_id", "")), call.rationale or primitive, [call]
        )
        return _text(preview.to_dict(), error=not preview.executable)

    def serve(self, stdin: TextIO, stdout: TextIO) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                stdout.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "parse"},
                        }
                    )
                    + "\n"
                )
                stdout.flush()
                continue
            reply = self.handle(message)
            if reply is not None:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - process entrypoint
    import argparse
    import os
    from pathlib import Path

    parser = argparse.ArgumentParser(prog="swarm-operator-mcp")
    parser.add_argument("--state-dir", default=os.environ.get("SWARM_STATE_DIR", ".swarm"))
    args = parser.parse_args(argv)
    root = Path(args.state_dir).resolve()
    token = (root / "tokens" / "operator.token").read_text(encoding="utf-8").strip()
    client = SwarmClient.connect_unix(str(root / "swarmd.sock"), token=token)
    try:
        OperatorMcpServer(client).serve(sys.stdin, sys.stdout)
    finally:
        client.close()
    return 0


__all__ = ["CONFIRM_TOOL", "TRANSLATE_TOOL", "OperatorMcpServer", "main"]
