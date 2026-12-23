"""Agent-side MCP stdio bridge (`swarmh-mcp`, BACKLOG-1 §E, §G.2).

One thin stdio JSON-RPC 2.0 server per spawned agent. Identity comes strictly from environment
variables (`SWARMH_STATE_DIR`, `SWARMH_AUTH_FILE`/`SWARMH_TOKEN`, `SWARMH_RUN_ID`,
`SWARMH_AGENT_ID`); authentication is proven to `swarmhd` over `swarmhd.sock` via `session.hello`.
All tools come live from the daemon's authority-projected `tools/list` with `run_id` pre-bound,
plus `swarmh_brief` (backed by the read-only `agent.brief` extension).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from swarmh.clients.agent_tool.rsi_mcp import RsiProposerMcpServer
from swarmh.sdk import RpcError, SwarmClient
from swarmh.sdk.client import ConnectionClosedError
from swarmh.sdk.wire import INTERNAL_ERROR, METHOD_NOT_FOUND

MCP_PROTOCOL_VERSION = "2025-06-18"
BRIEF_TOOL_NAME = "swarmh_brief"
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_RETRY_BACKOFF_S = 0.5
_MAX_RETRY_BACKOFF_S = 4.0

PARTICIPANT_CONTRACT = (
    "You are a participant in a swarmh multi-agent run.\n"
    f"- Call `{BRIEF_TOOL_NAME}` whenever you need your current phase contract and required "
    "tool outputs.\n"
    "- Use these swarmh MCP tools directly instead of running shell commands to talk to swarmhd.\n"
    "- When you publish or revise a candidate, announce a concise summary to peers via "
    "`message_send` (if topology allows) or `blackboard_post`, and respond to peer critiques.\n"
    "- Do NOT poll `run_snapshot` in a loop waiting for peers. After completing your actions for "
    "the current step, END YOUR TURN so the harness can deliver incoming `<swarmh-message>` "
    "messages and phase nudges while you are idle."
)


def _package_version() -> str:
    try:
        return importlib.metadata.version("swarmh")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _brief_tool_schema() -> dict[str, Any]:
    return {
        "name": BRIEF_TOOL_NAME,
        "title": "agent.brief",
        "description": (
            "Return what the active swarmh protocol expects from you right now "
            "(phase, required outputs, peers, and imperative next steps) [read-only]"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


def _annotate_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    """Ensure every MCP tool advertises explicit MCP safety annotations."""
    entry = dict(tool)
    if "annotations" in entry:
        return entry
    desc = str(entry.get("description") or "")
    name = str(entry.get("name") or "")
    is_read_only = (
        "[read-only]" in desc
        or name in {BRIEF_TOOL_NAME, "run_snapshot", "run_status", "tree_diff"}
        or name.endswith(("_show", "_list", "_read"))
    )
    entry["annotations"] = {
        "readOnlyHint": is_read_only,
        "destructiveHint": False,
        "idempotentHint": is_read_only,
        "openWorldHint": False,
    }
    return entry


def _text_result(data: Any, *, error: bool = False) -> dict[str, Any]:
    body = data if isinstance(data, str) else json.dumps(data, indent=2, sort_keys=True)
    result: dict[str, Any] = {"content": [{"type": "text", "text": body}], "isError": error}
    if isinstance(data, dict):
        result["structuredContent"] = data
    return result


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionClosedError, OSError)):
        return True
    if isinstance(exc, RpcError) and exc.code == INTERNAL_ERROR:
        msg = exc.message.lower()
        return "timeout" in msg or "connection" in msg or "closed" in msg
    return False


class AgentMcpServer:
    """MCP stdio bridge for one authenticated swarmh participant."""

    def __init__(
        self,
        client: SwarmClient,
        *,
        run_id: str,
        agent_id: str,
        version: str | None = None,
        reconnect: Callable[[], SwarmClient] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
    ) -> None:
        self.client = client
        self.run_id = run_id
        self.agent_id = agent_id
        self.version = version if version is not None else _package_version()
        self._brief_uri = f"swarmh://run/{run_id}/brief"
        self._reconnect = reconnect
        self._max_attempts = max(1, int(max_attempts))
        self._retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.tool_calls = 0

    def _replace_client(self) -> None:
        if self._reconnect is None:
            raise ConnectionClosedError("no reconnect factory configured")
        old = self.client
        with contextlib.suppress(Exception):
            old.close()
        self.client = self._reconnect()

    def _call_daemon(self, method: str, params: Mapping[str, Any]) -> Any:
        attempts = self._max_attempts if self._reconnect is not None else 1
        last_error: RpcError | None = None
        for attempt in range(attempts):
            if getattr(self.client, "closed", None) is not None and self._reconnect is not None:
                try:
                    self._replace_client()
                except (OSError, RpcError) as exc:
                    last_error = (
                        exc if isinstance(exc, RpcError) else RpcError(INTERNAL_ERROR, str(exc))
                    )
                    if attempt + 1 >= attempts:
                        raise last_error from exc
                    if self._retry_backoff_s > 0:
                        time.sleep(min(self._retry_backoff_s * (2**attempt), _MAX_RETRY_BACKOFF_S))
                    continue
            try:
                return self.client.call(method, params)
            except (RpcError, OSError) as exc:
                rpc_exc = exc if isinstance(exc, RpcError) else RpcError(INTERNAL_ERROR, str(exc))
                if not _is_transient_error(exc) or attempt + 1 >= attempts:
                    raise rpc_exc from exc
                last_error = rpc_exc
                if self._retry_backoff_s > 0:
                    time.sleep(min(self._retry_backoff_s * (2**attempt), _MAX_RETRY_BACKOFF_S))
                try:
                    self._replace_client()
                except (OSError, RpcError) as reconn_exc:
                    last_error = (
                        reconn_exc
                        if isinstance(reconn_exc, RpcError)
                        else RpcError(INTERNAL_ERROR, str(reconn_exc))
                    )
        assert last_error is not None
        raise last_error

    def _fetch_brief(
        self, *, suppress_errors: bool = True, metered: bool = False
    ) -> dict[str, Any] | None:
        try:
            params: dict[str, Any] = {"run_id": self.run_id, "agent_id": self.agent_id}
            if metered:
                params["metered"] = True
            res = self._call_daemon("agent.brief", params)
            return dict(res) if isinstance(res, Mapping) else None
        except RpcError as exc:
            if suppress_errors or exc.code == METHOD_NOT_FOUND:
                return None
            raise

    def _build_instructions(self) -> str:
        brief = self._fetch_brief(suppress_errors=True)
        if brief is None:
            return PARTICIPANT_CONTRACT
        brief_text = str(brief.get("text") or "").strip()
        if not brief_text:
            return PARTICIPANT_CONTRACT
        return f"{PARTICIPANT_CONTRACT}\n\nCurrent phase brief:\n{brief_text}"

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
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": "swarmh-mcp", "version": self.version},
                "instructions": self._build_instructions(),
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            res = self._call_daemon(
                "tools/list",
                {"run_id": self.run_id, "prebind_run_id": True},
            )
            raw_tools = list(res.get("tools", ())) if isinstance(res, Mapping) else []
            tools = [_annotate_tool(t) for t in raw_tools if isinstance(t, Mapping)]
            tools.append(_brief_tool_schema())
            return {"tools": tools}
        if method == "tools/call":
            return self._call_tool(
                str(params.get("name", "")),
                dict(params.get("arguments") or {}),
            )
        if method == "resources/list":
            return {
                "resources": [
                    {
                        "uri": self._brief_uri,
                        "name": "Current Phase Brief",
                        "description": "Live phase contract and required outputs for this agent.",
                        "mimeType": "application/json",
                    }
                ]
            }
        if method == "resources/read":
            uri = str(params.get("uri", ""))
            if uri != self._brief_uri:
                raise ValueError(f"unknown resource '{uri}'")
            brief = self._fetch_brief(suppress_errors=True) or {
                "run_id": self.run_id,
                "agent_id": self.agent_id,
            }
            return {
                "contents": [
                    {
                        "uri": self._brief_uri,
                        "mimeType": "application/json",
                        "text": json.dumps(brief, indent=2, sort_keys=True),
                    }
                ]
            }
        return None

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.tool_calls += 1
        if name == BRIEF_TOOL_NAME:
            brief = self._fetch_brief(suppress_errors=False, metered=True)
            if brief is None:
                return _text_result(
                    {"error": "agent.brief is not available on this daemon"},
                    error=True,
                )
            return _text_result(brief)
        merged = {**arguments, "run_id": str(arguments.get("run_id") or self.run_id)}
        idem_key = f"mcp_{self.agent_id or 'agent'}_{uuid.uuid4().hex[:16]}"
        reply = self._call_daemon(
            "tools/call",
            {"name": name, "arguments": merged, "idempotency_key": idem_key},
        )
        if isinstance(reply, Mapping):
            return dict(reply)
        return _text_result(reply)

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


def _resolve_token_path(state_dir: Path, raw_auth: str) -> Path:
    candidate = Path(raw_auth)
    if candidate.is_absolute():
        return candidate
    return state_dir / "tokens" / candidate


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - process entrypoint
    parser = argparse.ArgumentParser(prog="swarmh-mcp", description="swarmh agent MCP stdio bridge")
    parser.add_argument("--state-dir", default=os.environ.get("SWARMH_STATE_DIR", ".swarmh"))
    parser.add_argument(
        "--token",
        default=os.environ.get("SWARMH_AUTH_FILE") or os.environ.get("SWARMH_TOKEN") or "",
    )
    parser.add_argument("--run-id", default=os.environ.get("SWARMH_RUN_ID", ""))
    parser.add_argument("--agent-id", default=os.environ.get("SWARMH_AGENT_ID", ""))
    parser.add_argument(
        "--rsi-proposer",
        action="store_true",
        help="run the read-only RSI Meta-Swarm Proposer MCP tool surface",
    )
    args = parser.parse_args(argv)

    root = Path(args.state_dir).resolve()
    if not args.token:
        print(
            "swarmh-mcp: missing SWARMH_AUTH_FILE / SWARMH_TOKEN (agent token required)",
            file=sys.stderr,
        )
        return 2
    if not args.rsi_proposer and not args.run_id:
        print("swarmh-mcp: missing SWARMH_RUN_ID", file=sys.stderr)
        return 2
    token_path = _resolve_token_path(root, args.token)
    try:
        token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"swarmh-mcp: cannot read token {token_path}: {exc}", file=sys.stderr)
        return 2

    sock = root / "swarmhd.sock"

    def _connect() -> SwarmClient:
        fresh_token = token_path.read_text(encoding="utf-8").strip()
        return SwarmClient.connect_unix(str(sock), token=fresh_token)

    try:
        client = _connect()
    except (OSError, RpcError) as exc:
        print(f"swarmh-mcp: cannot connect to {sock}: {exc}", file=sys.stderr)
        return 2

    if args.rsi_proposer:
        rsi_server = RsiProposerMcpServer(client, version=_package_version())
        try:
            rsi_server.serve(sys.stdin, sys.stdout)
        finally:
            rsi_server.client.close()
        return 0

    agent_id = args.agent_id or str((client.actor or {}).get("id") or "")
    server = AgentMcpServer(
        client,
        run_id=args.run_id,
        agent_id=agent_id,
        reconnect=_connect,
    )
    try:
        server.serve(sys.stdin, sys.stdout)
    finally:
        server.client.close()
    return 0


__all__ = [
    "BRIEF_TOOL_NAME",
    "MCP_PROTOCOL_VERSION",
    "PARTICIPANT_CONTRACT",
    "AgentMcpServer",
    "main",
]
