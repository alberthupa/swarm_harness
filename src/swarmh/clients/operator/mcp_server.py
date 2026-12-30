"""MCP stdio server for the operator / Front Agent (`swarmh-front-mcp`, M8-T4, M13, ADR 0025).

Launched as `swarmh-front-mcp` (or `python -m swarmh.clients.operator --state-dir DIR`),
authenticating strictly with `operator.token` (`ActorKind.OPERATOR`).

Tools exposed:
- Read-only concierge & monitoring tools: `ledger_advise`, `ledger_query`, `run_plan`,
  `runs_list`, `run_snapshot`, `run_events_tail`, `scoreboard_status`, `approvals_list`.
- Preview-only mutation tools: every public registry primitive from `tools/list`, plus
  `run_create_preview` and `operator_request`. Calling them NEVER mutates state; they return
  validated previews with a `preview_id`.
- `confirm_preview`: submits a validated preview through `CommandBus` strictly as `operator`.

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout (MCP stdio).
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from collections.abc import Mapping
from typing import Any, TextIO

from swarmh.clients.operator.agent import OperatorAgent
from swarmh.clients.operator.translator import ProposedCall
from swarmh.sdk import RpcError, SwarmClient

MCP_PROTOCOL_VERSION = "2025-06-18"
CONFIRM_TOOL = "confirm_preview"
TRANSLATE_TOOL = "operator_request"
LEDGER_ADVISE_TOOL = "ledger_advise"
LEDGER_QUERY_TOOL = "ledger_query"
RUN_PLAN_TOOL = "run_plan"
RUN_CREATE_PREVIEW_TOOL = "run_create_preview"
RUNS_LIST_TOOL = "runs_list"
RUN_SNAPSHOT_TOOL = "run_snapshot"
RUN_EVENTS_TAIL_TOOL = "run_events_tail"
SCOREBOARD_STATUS_TOOL = "scoreboard_status"
APPROVALS_LIST_TOOL = "approvals_list"
AGENTS_PROBE_TOOL = "agents_probe"

INSTRUCTIONS = (
    "You are the Swarm Harness Front Agent (authenticated strictly as `operator`). "
    "Use read-only tools (`ledger_advise`, `ledger_query`, `run_plan`, `agents_probe`, "
    "`runs_list`, `run_snapshot`, `run_events_tail`, `scoreboard_status`, `approvals_list`) "
    "to inspect history, verify agent responsiveness before launch, and monitor live runs. "
    "Every mutating primitive tool and `run_create_preview` only PREVIEWS commands (validated, "
    "not executed) and returns a preview_id. Call `agents_probe` with the `preview_id` (or "
    "proposed `agents`) before asking to confirm, show the preview to the user, and call "
    f"{CONFIRM_TOOL} with that preview_id only once they agree. "
    f"{TRANSLATE_TOOL} turns a plain-language request into previewed primitives."
)

_READONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _text(data: Any, *, error: bool = False) -> dict[str, Any]:
    body = data if isinstance(data, str) else json.dumps(data, indent=2, sort_keys=True)
    result: dict[str, Any] = {"content": [{"type": "text", "text": body}], "isError": error}
    if isinstance(data, dict):
        result["structuredContent"] = data
    return result


def _concierge_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": LEDGER_ADVISE_TOOL,
            "title": "RSI intake advice",
            "description": (
                "Preview learned priors, lessons, and recommended protocol transitions for an aim "
                "[read-only]"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "aim": {"type": "string"},
                    "task_category": {"type": "string"},
                    "seed": {"type": "integer"},
                    "run_id": {"type": "string"},
                },
                "required": ["aim"],
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": LEDGER_QUERY_TOOL,
            "title": "Query run ledger",
            "description": (
                "Query derived run-history ledger tables (runs, rsi_priors, rsi_lessons, "
                "competence, agent_pairings, phase_trajectories, evaluations) [read-only]"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "task_category": {"type": "string"},
                    "run_id": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": RUN_PLAN_TOOL,
            "title": "Plan run launch",
            "description": (
                "Resolve a run launch config (including Mode-A RSI defaults and source "
                "attribution) without creating or mutating any run [read-only]"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string"},
                    "aim": {"type": "string"},
                    "working_dir": {"type": "string"},
                    "config_text": {"type": "string"},
                    "intake_mode": {"type": "string", "enum": ["fast", "agent", "off"]},
                    "overrides": {"type": "object"},
                },
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": RUN_CREATE_PREVIEW_TOOL,
            "title": "Preview new run setup",
            "description": (
                "PREVIEW ONLY (confirm to execute). Build a validated preview of run.create "
                "(and optionally objective.propose + config.propose) using run.plan."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "aim": {"type": "string"},
                    "run_id": {"type": "string"},
                    "working_dir": {"type": "string"},
                    "approval_mode": {
                        "type": "string",
                        "enum": ["autonomous", "supervised", "manual"],
                    },
                    "intake_mode": {"type": "string", "enum": ["fast", "agent", "off"]},
                    "config_text": {"type": "string"},
                    "overrides": {"type": "object"},
                    "include_start": {"type": "boolean"},
                },
                "required": ["aim"],
                "additionalProperties": False,
            },
        },
        {
            "name": RUNS_LIST_TOOL,
            "title": "List runs",
            "description": "List all runs tracked by the local swarmhd [read-only]",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": RUN_SNAPSHOT_TOOL,
            "title": "Run snapshot",
            "description": "Read full current projections for a run [read-only]",
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": RUN_EVENTS_TAIL_TOOL,
            "title": "Tail run events",
            "description": "Read recent events from a run's append-only log [read-only]",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string"},
                    "after_seq": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["run_id"],
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": SCOREBOARD_STATUS_TOOL,
            "title": "Verifier scoreboard status",
            "description": (
                "Summarize deterministic verifier checkpoints, authoritative evaluation results, "
                "and process diagnostics for a run [read-only]"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": APPROVALS_LIST_TOOL,
            "title": "List pending approvals",
            "description": "List pending approval gates awaiting decision for a run [read-only]",
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
        {
            "name": AGENTS_PROBE_TOOL,
            "title": "Probe agent readiness",
            "description": (
                "Non-blocking parallel pre-flight probe checking every distinct "
                "(harness, model, effort) pairing for binary availability, valid provider prefix, "
                "auth/quota health, and response latency [read-only]"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agents": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Proposed agent specs [{agent_id, harness, model, effort}]",
                    },
                    "preview_id": {
                        "type": "string",
                        "description": (
                            "Preview ID returned by run_create_preview or config_propose"
                        ),
                    },
                    "run_id": {
                        "type": "string",
                        "description": "Existing run ID whose roster should be probed",
                    },
                    "working_dir": {"type": "string"},
                    "live": {"type": "boolean"},
                    "timeout_s": {"type": "number"},
                },
                "additionalProperties": False,
            },
            "annotations": _READONLY_ANNOTATIONS,
        },
    ]


class OperatorMcpServer:
    def __init__(self, client: SwarmClient, *, agent: OperatorAgent | None = None) -> None:
        self.client = client
        self.agent = agent if agent is not None else OperatorAgent(client)
        self._tools: list[dict[str, Any]] = []
        self._primitive_by_tool: dict[str, str] = {}

    def _load_tools(self) -> None:
        if self._tools:
            return
        seen: set[str] = set()
        for tool in self.client.call("tools/list")["tools"]:
            tname = str(tool["name"])
            if tname == RUN_SNAPSHOT_TOOL:
                continue  # provided cleanly by concierge tools below
            self._primitive_by_tool[tname] = str(tool["title"])
            self._tools.append(
                {**tool, "description": "PREVIEW ONLY (confirm to execute). " + tool["description"]}
            )
            seen.add(tname)
        for ctool in _concierge_tools():
            if ctool["name"] not in seen:
                self._tools.append(ctool)
                seen.add(ctool["name"])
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
                "serverInfo": {"name": "swarmh-front-mcp", "version": "1"},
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
        # -- read-only concierge tools -----------------------------------------------------
        if name == LEDGER_ADVISE_TOOL:
            params: dict[str, Any] = {"aim": str(arguments["aim"])}
            for key in ("task_category", "seed", "run_id"):
                if arguments.get(key) is not None:
                    params[key] = arguments[key]
            return _text(self.client.call("intake.advise", params))
        if name == LEDGER_QUERY_TOOL:
            qparams: dict[str, Any] = {"table": str(arguments.get("table") or "runs")}
            for key in ("task_category", "run_id", "limit"):
                if arguments.get(key) is not None:
                    qparams[key] = arguments[key]
            return _text(self.client.call("ledger.query", qparams))
        if name == RUN_PLAN_TOOL:
            return _text(self.client.plan_start(**arguments))
        if name == RUNS_LIST_TOOL:
            return _text({"runs": self.client.runs()})
        if name == RUN_SNAPSHOT_TOOL:
            return _text(self.client.snapshot(str(arguments["run_id"])))
        if name == RUN_EVENTS_TAIL_TOOL:
            run_id = str(arguments["run_id"])
            after_seq = int(arguments.get("after_seq", 0) or 0)
            limit = max(1, min(int(arguments.get("limit", 50) or 50), 1000))
            events = self.client.read_events(run_id, after_seq=after_seq, limit=limit)
            return _text({"run_id": run_id, "events": events, "count": len(events)})
        if name == SCOREBOARD_STATUS_TOOL:
            run_id = str(arguments["run_id"])
            snap = self.client.snapshot(run_id)
            eval_proj = snap["projections"].get("evaluation") or {}
            return _text(
                {
                    "run_id": run_id,
                    "snapshot_seq": snap["snapshot_seq"],
                    "latest_checkpoint_id": eval_proj.get("latest_checkpoint_id"),
                    "checkpoints": eval_proj.get("checkpoints") or {},
                    "pending_checkpoints": eval_proj.get("pending_checkpoints") or {},
                    "latest_eval_id": eval_proj.get("latest_eval_id"),
                    "results": eval_proj.get("results") or {},
                    "diagnostics": eval_proj.get("diagnostics") or [],
                }
            )
        if name == APPROVALS_LIST_TOOL:
            run_id = str(arguments["run_id"])
            snap = self.client.snapshot(run_id)
            pending = snap["projections"]["run_state"].get("pending_approvals") or {}
            return _text({"run_id": run_id, "pending_approvals": pending, "count": len(pending)})
        if name == AGENTS_PROBE_TOOL:
            return self._probe_agents(arguments)

        # -- preview & confirmation tools --------------------------------------------------
        if name == RUN_CREATE_PREVIEW_TOOL:
            return self._preview_run_create(arguments)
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

    def _probe_agents(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        agents_arg = arguments.get("agents")
        preview_id = arguments.get("preview_id")
        run_id = arguments.get("run_id")
        working_dir = (
            str(arguments["working_dir"])
            if arguments.get("working_dir") not in (None, "")
            else None
        )
        live = bool(arguments.get("live", True))
        timeout_s = float(arguments.get("timeout_s", 30.0))

        resolved_agents: list[Mapping[str, Any]] | None = None
        if agents_arg is not None:
            if not isinstance(agents_arg, list) or not agents_arg:
                return _text("'agents' must be a non-empty list", error=True)
            resolved_agents = [dict(a) for a in agents_arg if isinstance(a, Mapping)]
        elif preview_id not in (None, ""):
            preview = self.agent.get(str(preview_id))
            if preview is None:
                return _text(f"unknown preview '{preview_id}'", error=True)
            extracted: list[Mapping[str, Any]] = []
            for item in preview.items:
                if working_dir is None:
                    wd = item.call.params.get("working_dir")
                    if wd not in (None, ""):
                        working_dir = str(wd)
                raw = item.call.params.get("agents")
                if isinstance(raw, list):
                    extracted = [dict(a) for a in raw if isinstance(a, Mapping)]
                elif isinstance(item.call.params.get("harness"), str) and item.call.params.get(
                    "harness"
                ):
                    extracted.append(dict(item.call.params))
            if not extracted:
                return _text(f"preview '{preview_id}' contains no agent specs to probe", error=True)
            resolved_agents = extracted
        elif run_id in (None, ""):
            return _text("agents_probe requires 'agents', 'preview_id', or 'run_id'", error=True)

        result = self.client.probe_agents(
            agents=resolved_agents,
            run_id=(str(run_id) if resolved_agents is None and run_id not in (None, "") else None),
            working_dir=working_dir,
            live=live,
            timeout_s=timeout_s,
        )
        return _text(result, error=False)

    def _preview_run_create(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        aim = str(arguments["aim"]).strip()
        if not aim:
            return _text("'aim' must be non-empty", error=True)
        run_id = (
            str(arguments["run_id"]).strip()
            if arguments.get("run_id") not in (None, "")
            else f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
        )
        plan_params: dict[str, Any] = {"run_id": run_id, "aim": aim}
        for key in ("working_dir", "config_text", "intake_mode", "overrides"):
            if arguments.get(key) is not None:
                plan_params[key] = arguments[key]
        plan = self.client.plan_start(**plan_params)

        create_params: dict[str, Any] = {"aim": aim}
        if plan.get("working_dir"):
            create_params["working_dir"] = plan["working_dir"]
        elif plan.get("choices", {}).get("default_working_dir"):
            create_params["working_dir"] = plan["choices"]["default_working_dir"]
        if arguments.get("approval_mode"):
            create_params["approval_mode"] = str(arguments["approval_mode"])
        if str(arguments.get("intake_mode") or "fast") == "off":
            create_params["metadata"] = {"rsi": False}

        calls: list[ProposedCall] = [
            ProposedCall("run.create", create_params, "command", "Create run from Front Agent plan")
        ]
        if bool(arguments.get("include_start", True)):
            calls.append(
                ProposedCall(
                    "objective.propose",
                    {"statement": str(plan.get("statement") or aim)},
                    "command",
                    "Propose run objective",
                )
            )
            calls.append(
                ProposedCall(
                    "config.propose",
                    dict(plan["config"]),
                    "command",
                    "Propose planned swarm config",
                )
            )
        preview = self.agent.preview_calls(run_id, f"Create run {run_id}", calls)
        data = preview.to_dict()
        data["plan"] = {
            "intake_mode": plan.get("intake_mode"),
            "field_sources": plan.get("field_sources") or {},
            "warnings": plan.get("warnings") or [],
            "diagnostics": plan.get("diagnostics") or [],
        }
        return _text(data, error=not preview.executable)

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

    parser = argparse.ArgumentParser(
        prog="swarmh-front-mcp",
        description="Swarm Harness operator / Front Agent MCP stdio server",
    )
    parser.add_argument("--state-dir", default=os.environ.get("SWARMH_STATE_DIR", ".swarmh"))
    parser.add_argument(
        "--token",
        default="operator.token",
        help="operator token filename under <state-dir>/tokens (always operator-scoped)",
    )
    args = parser.parse_args(argv)
    root = Path(args.state_dir).resolve()
    token_path = Path(args.token)
    if not token_path.is_absolute():
        token_path = root / "tokens" / token_path
    token = token_path.read_text(encoding="utf-8").strip()
    client = SwarmClient.connect_unix(str(root / "swarmhd.sock"), token=token)
    try:
        OperatorMcpServer(client).serve(sys.stdin, sys.stdout)
    finally:
        client.close()
    return 0


__all__ = [
    "AGENTS_PROBE_TOOL",
    "APPROVALS_LIST_TOOL",
    "CONFIRM_TOOL",
    "LEDGER_ADVISE_TOOL",
    "LEDGER_QUERY_TOOL",
    "RUNS_LIST_TOOL",
    "RUN_CREATE_PREVIEW_TOOL",
    "RUN_EVENTS_TAIL_TOOL",
    "RUN_PLAN_TOOL",
    "RUN_SNAPSHOT_TOOL",
    "SCOREBOARD_STATUS_TOOL",
    "TRANSLATE_TOOL",
    "OperatorMcpServer",
    "main",
]
