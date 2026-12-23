"""MCP mapping of the primitive registry (M8-T2/T4, BACKLOG-1, arch §14).

Each non-internal registry primitive is one MCP tool. Tool names replace `.` with `_` (MCP
clients reject dots); the mapping is checked to be collision-free. A tool call becomes an
envelope submitted through `ControlGateway.submit`, so the MCP surface has exactly the same
validation, authority (the connection's token-bound actor), and audit trail as the CLI.

Authority projection (`tools_for`): builds a synthetic Envelope and delegates to the bus's
`AuthorityGuard.authorize` (`CommandBus.authorize_spec`), never a parallel permission check.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from swarmh.core.domain import (
    Actor,
    ActorKind,
    AuthOutcome,
    ParamSchema,
    ParamType,
    PrimitiveSpec,
    RunId,
    tool_name,
)
from swarmh.core.kernel import PrimitiveRegistry
from swarmh.sdk.client import new_command_ids
from swarmh.sdk.wire import INVALID_PARAMS, PROTOCOL_VERSION

if TYPE_CHECKING:
    from swarmh.core.api.gateway import ControlGateway, GatewayConnection

MCP_PROTOCOL_VERSION = "2025-06-18"
SNAPSHOT_TOOL_NAME = "run_snapshot"

_JSON_TYPES: Mapping[ParamType, str] = {
    ParamType.STRING: "string",
    ParamType.INTEGER: "integer",
    ParamType.NUMBER: "number",
    ParamType.BOOLEAN: "boolean",
    ParamType.OBJECT: "object",
    ParamType.ARRAY: "array",
}


def param_json_schema(param: ParamSchema) -> dict[str, Any]:
    schema: dict[str, Any] = {}
    json_type = _JSON_TYPES.get(param.type)
    if json_type is not None:
        schema["type"] = [json_type, "null"] if param.nullable else json_type
    if param.type is ParamType.ARRAY and param.items_type is not None:
        item_type = _JSON_TYPES.get(param.items_type)
        schema["items"] = {"type": item_type} if item_type is not None else {}
    if param.enum:
        schema["enum"] = list(param.enum)
    if param.description:
        schema["description"] = param.description
    return schema


def primitive_tool(spec: PrimitiveSpec, *, prebind_run_id: bool = False) -> dict[str, Any]:
    """MCP tool definition for one primitive (params nested under `params`)."""
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {p.name: param_json_schema(p) for p in spec.params},
        "additionalProperties": spec.allow_additional_params,
    }
    required = [p.name for p in spec.params if p.required]
    if required:
        params_schema["required"] = required
    properties: dict[str, Any] = {
        "params": params_schema,
        "justification": {"type": "string", "description": "Why (kept in the log)."},
        "expected_revision": {
            "type": "object",
            "description": "Conditional apply: reject if these revisions moved.",
        },
        "mode": {"type": "string", "enum": ["command", "proposal"]},
    }
    req_top: list[str] = []
    if not prebind_run_id:
        properties = {
            "run_id": {"type": "string", "description": "Target run id."},
            **properties,
        }
        req_top.append("run_id")
    if required:
        req_top.append("params")
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if req_top:
        input_schema["required"] = req_top
    flags = [
        label
        for label, on in (("read-only", spec.read_only), ("structural", spec.structural))
        if on
    ]
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return {
        "name": tool_name(spec.name),
        "title": spec.name,
        "description": f"{spec.description}{suffix} (primitive `{spec.name}`)",
        "inputSchema": input_schema,
    }


def snapshot_tool(*, prebind_run_id: bool = False) -> dict[str, Any]:
    """Read-only MCP tool definition for inspecting the run's current projection snapshot."""
    properties: dict[str, Any] = {}
    req: list[str] = []
    if not prebind_run_id:
        properties["run_id"] = {"type": "string", "description": "Target run id."}
        req.append("run_id")
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if req:
        schema["required"] = req
    return {
        "name": SNAPSHOT_TOOL_NAME,
        "title": "run.snapshot",
        "description": (
            "Read current run projections (phase, candidates, hypotheses, blackboard, roster) "
            "[read-only]"
        ),
        "inputSchema": schema,
    }


class McpMapping:
    """`initialize` / `tools/list` / `tools/call` over the registry."""

    def __init__(self, registry: PrimitiveRegistry) -> None:
        self._registry = registry
        self._by_tool: dict[str, str] = {}
        for spec in registry.all_specs():
            if spec.internal_only:
                continue
            name = tool_name(spec.name)
            if name in self._by_tool:
                msg = f"MCP tool name collision: {spec.name} vs {self._by_tool[name]}"
                raise ValueError(msg)
            self._by_tool[name] = spec.name

    def primitive_for_tool(self, name: str) -> str | None:
        return self._by_tool.get(name)

    def tools(self, *, prebind_run_id: bool = False) -> list[dict[str, Any]]:
        return [
            primitive_tool(self._registry.require(p), prebind_run_id=prebind_run_id)
            for p in sorted(self._by_tool.values())
        ]

    def tools_for(
        self,
        gateway: ControlGateway,
        actor: Actor,
        *,
        run_id: RunId | None = None,
        prebind_run_id: bool = False,
        include_snapshot: bool = True,
        tool_denylist: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Authority-projected tool menu for `actor` (BACKLOG-1 §0, §G.1; M14 Layer 4).

        Delegates strictly to `CommandBus.authorize_spec` -> `AuthorityGuard.authorize`.
        Layer 4 `tool_denylist` is purely subtractive (`permitted_tools - denylist`): it can
        never elevate permissions above `AuthorityGuard`.
        When scoped to a specific run with no initialized git-forest workspace, `tree.*` and
        workspace-mutating `workspace.*` tools are omitted for swarm agents so they don't hit
        `workspace_not_initialized` rejections.
        """
        hide_workspace_tools = False
        denied: set[str] = {str(t).strip() for t in (tool_denylist or ()) if str(t).strip()}
        if run_id is not None and actor.kind is ActorKind.SWARM_AGENT:
            gateway.bus.ensure_hydrated(run_id)
            proj = gateway.bus.state_store.projections(run_id)
            ws = proj.workspace
            hide_workspace_tools = ws.base_sha is None and not ws.trees
            pol_cfg = proj.control.control_policy_config
            surf_cfg = pol_cfg.get("surface_config") if isinstance(pol_cfg, Mapping) else None
            raw_deny = surf_cfg.get("tool_denylist") if isinstance(surf_cfg, Mapping) else None
            if isinstance(raw_deny, (list, tuple)):
                denied.update(str(t).strip() for t in raw_deny if str(t).strip())

        out: list[dict[str, Any]] = []
        for prim_name in sorted(self._by_tool.values()):
            if (
                hide_workspace_tools
                and prim_name.startswith(("tree.", "workspace."))
                and prim_name != "workspace.init"
            ):
                continue
            mcp_name = tool_name(prim_name)
            if prim_name in denied or mcp_name in denied:
                continue
            spec = self._registry.require(prim_name)
            decision = gateway.bus.authorize_spec(run_id, actor, spec)
            if decision.outcome is AuthOutcome.ALLOW:
                out.append(primitive_tool(spec, prebind_run_id=prebind_run_id))
        if include_snapshot and SNAPSHOT_TOOL_NAME not in denied and "run.snapshot" not in denied:
            out.append(snapshot_tool(prebind_run_id=prebind_run_id))
        return out

    def call(
        self,
        gateway: ControlGateway,
        conn: GatewayConnection,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "swarmhd", "version": str(PROTOCOL_VERSION)},
            }
        if method == "tools/list":
            raw_run = params.get("run_id")
            run_id = RunId(str(raw_run)) if raw_run else None
            prebind = bool(params.get("prebind_run_id", False))
            authority_filter = bool(params.get("authority_filter", False))
            if conn.actor is not None and (
                conn.actor.kind is ActorKind.SWARM_AGENT or authority_filter or run_id is not None
            ):
                return {
                    "tools": self.tools_for(
                        gateway,
                        conn.actor,
                        run_id=run_id,
                        prebind_run_id=prebind,
                    )
                }
            return {"tools": self.tools(prebind_run_id=prebind)}
        return self._call_tool(gateway, conn, params)

    def _call_tool(
        self, gateway: ControlGateway, conn: GatewayConnection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        from swarmh.core.api.gateway import MethodError

        name = str(params.get("name", ""))
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            raise MethodError(INVALID_PARAMS, "'arguments' must be an object")

        if name == SNAPSHOT_TOOL_NAME:
            raw_run = arguments.get("run_id")
            if not raw_run:
                return {
                    "content": [{"type": "text", "text": "invalid call: missing 'run_id'"}],
                    "isError": True,
                }
            run_id = RunId(str(raw_run))
            snap = gateway._snapshot(run_id)
            if conn.actor is not None and conn.actor.kind is ActorKind.SWARM_AGENT:
                gateway.record_agent_tool_call(run_id, conn.actor.id)
            return {
                "content": [{"type": "text", "text": json.dumps(snap, sort_keys=True)}],
                "structuredContent": snap,
                "isError": False,
            }

        primitive = self._by_tool.get(name)
        if primitive is None:
            raise MethodError(INVALID_PARAMS, f"unknown tool '{name}'")
        env_id, cmd_id = new_command_ids()
        envelope: dict[str, Any] = {
            "envelope_id": env_id,
            "command_id": cmd_id,
            "run_id": arguments.get("run_id"),
            "mode": arguments.get("mode", "command"),
            "primitive": primitive,
            "params": dict(arguments.get("params") or {}),
        }
        for key in ("justification", "expected_revision"):
            if arguments.get(key) is not None:
                envelope[key] = arguments[key]
        raw_idem = params.get("idempotency_key")
        if raw_idem is None:
            raw_idem = arguments.get("idempotency_key")
        if raw_idem is not None and str(raw_idem).strip():
            envelope["idempotency_key"] = str(raw_idem).strip()
        try:
            reply = gateway.submit(conn, envelope)
        except MethodError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid call: {exc.message}"}],
                "isError": True,
            }
        if (
            conn.actor is not None
            and conn.actor.kind is ActorKind.SWARM_AGENT
            and not reply.get("replayed", False)
            and arguments.get("run_id")
        ):
            gateway.record_agent_tool_call(RunId(str(arguments["run_id"])), conn.actor.id)
        return {
            "content": [{"type": "text", "text": json.dumps(reply, sort_keys=True)}],
            "structuredContent": reply,
            "isError": reply["status"] == "rejected",
        }


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "SNAPSHOT_TOOL_NAME",
    "McpMapping",
    "param_json_schema",
    "primitive_tool",
    "snapshot_tool",
    "tool_name",
]
