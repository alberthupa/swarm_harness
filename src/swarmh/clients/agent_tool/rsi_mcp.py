"""Read-only RSI Proposer MCP stdio server (`swarmh-mcp --rsi-proposer`, M17).

Exposes strictly three read-only MCP tools to Meta-Swarm Proposer agents:
- `rsi_failure_clusters` -> `rsi.failure_clusters`
- `rsi_memory_lookup` -> `rsi.memory_lookup`
- `rsi_validate_genome` -> `rsi.validate_genome`

All calls run through `SwarmClient` with the agent's `swarm_agent` token so `swarmhd`
enforces holdout quarantine redaction server-side and grants zero write/promotion authority.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, TextIO

from swarmh.sdk import RpcError, SwarmClient
from swarmh.sdk.wire import INTERNAL_ERROR

MCP_PROTOCOL_VERSION = "2025-06-18"

RSI_PROPOSER_INSTRUCTIONS = (
    "You are an RSI Meta-Swarm Proposer with read-only ledger inspection tools.\n"
    "- Call `rsi_failure_clusters` to inspect failed, stalled, escalated, and high-cost runs.\n"
    "- Call `rsi_memory_lookup` to inspect active winners and rejected negative memory.\n"
    "- Call `rsi_validate_genome` to dry-run schema, AST purity, and hash deduplication.\n"
    "- You cannot advance genome promotion stages; publish validated candidates via your run's "
    "`candidate_publish` tool."
)

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

RSI_PROPOSER_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "rsi_failure_clusters",
        "title": "rsi.failure_clusters",
        "description": (
            "Aggregate failed, stalled, escalated, and high-token/tool-call runs by "
            "(task_category, trajectory_signature, diagnostic_kind) with phase marginals "
            "[read-only; holdouts redacted]"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_category": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "rsi_memory_lookup",
        "title": "rsi.memory_lookup",
        "description": (
            "Return active promoted winners and rejected/rolled-back negative memory "
            "(rsi_meta_verdicts) so dead-end edits are never repeated "
            "[read-only; holdouts redacted]"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_category": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "rsi_validate_genome",
        "title": "rsi.validate_genome",
        "description": (
            "Dry-run schema validation, cross-layer compatibility, Option-B AST purity, and "
            "hash deduplication against prior rsi_genomes/rsi_proposals [read-only]"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "genome": {"type": "object"},
                "overlay_sources": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["genome"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
)

_TOOL_TO_WIRE: Mapping[str, str] = {
    "rsi_failure_clusters": "rsi.failure_clusters",
    "rsi_memory_lookup": "rsi.memory_lookup",
    "rsi_validate_genome": "rsi.validate_genome",
}


def _text_result(data: Any, *, error: bool = False) -> dict[str, Any]:
    body = data if isinstance(data, str) else json.dumps(data, indent=2, sort_keys=True)
    res: dict[str, Any] = {"content": [{"type": "text", "text": body}], "isError": error}
    if isinstance(data, dict):
        res["structuredContent"] = data
    return res


class RsiProposerMcpServer:
    """Read-only MCP stdio server for RSI Meta-Swarm Proposer agents."""

    def __init__(self, client: SwarmClient, *, version: str = "0.1.0") -> None:
        self.client = client
        self.version = version

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        if msg_id is None:
            return None
        try:
            result = self._dispatch(str(method), params if isinstance(params, Mapping) else {})
        except RpcError as exc:
            code = INTERNAL_ERROR if exc.code == INTERNAL_ERROR else -32602
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": str(exc)}}
        except (KeyError, ValueError) as exc:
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
                "serverInfo": {"name": "swarmh-rsi-proposer-mcp", "version": self.version},
                "instructions": RSI_PROPOSER_INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [dict(t) for t in RSI_PROPOSER_TOOLS]}
        if method == "tools/call":
            name = str(params.get("name", ""))
            args = dict(params.get("arguments") or {})
            wire_method = _TOOL_TO_WIRE.get(name)
            if wire_method is None:
                return _text_result(
                    {"error": f"unknown or forbidden tool '{name}' on read-only rsi_proposer MCP"},
                    error=True,
                )
            res = self.client.call(wire_method, args)
            return _text_result(res)
        return None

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


__all__ = [
    "RSI_PROPOSER_INSTRUCTIONS",
    "RSI_PROPOSER_TOOLS",
    "RsiProposerMcpServer",
]
