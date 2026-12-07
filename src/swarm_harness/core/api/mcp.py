"""MCP mapping of the primitive registry (M8-T2/T4, arch §14 "one registry feeds every surface").

Each non-internal registry primitive is one MCP tool. Tool names replace `.` with `_` (MCP
clients reject dots); the mapping is checked to be collision-free. A tool call becomes an
envelope submitted through `ControlGateway.submit`, so the MCP surface has exactly the same
validation, authority (the connection's token-bound actor), and audit trail as the CLI.

Internal service primitives (`observe_session`, `deadline.reached`, ...) are not tools: no
MCP client can ever hold a service principal, so listing them would only invite rejected calls.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from swarm_harness.core.domain import ParamSchema, ParamType, PrimitiveSpec
from swarm_harness.core.kernel import PrimitiveRegistry
from swarm_harness.sdk.client import new_command_ids
from swarm_harness.sdk.wire import INVALID_PARAMS, PROTOCOL_VERSION

if TYPE_CHECKING:
    from swarm_harness.core.api.gateway import ControlGateway, GatewayConnection

MCP_PROTOCOL_VERSION = "2025-06-18"

_JSON_TYPES: Mapping[ParamType, str] = {
    ParamType.STRING: "string",
    ParamType.INTEGER: "integer",
    ParamType.NUMBER: "number",
    ParamType.BOOLEAN: "boolean",
    ParamType.OBJECT: "object",
    ParamType.ARRAY: "array",
}


def tool_name(primitive: str) -> str:
    return primitive.replace(".", "_")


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


def primitive_tool(spec: PrimitiveSpec) -> dict[str, Any]:
    """MCP tool definition for one primitive (params nested under `params`)."""
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {p.name: param_json_schema(p) for p in spec.params},
        "additionalProperties": spec.allow_additional_params,
    }
    required = [p.name for p in spec.params if p.required]
    if required:
        params_schema["required"] = required
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "description": "Target run id."},
            "params": params_schema,
            "justification": {"type": "string", "description": "Why (kept in the log)."},
            "expected_revision": {
                "type": "object",
                "description": "Conditional apply: reject if these revisions moved.",
            },
            "mode": {"type": "string", "enum": ["command", "proposal"]},
        },
        "required": ["run_id", "params"] if required else ["run_id"],
        "additionalProperties": False,
    }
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

    def tools(self) -> list[dict[str, Any]]:
        return [primitive_tool(self._registry.require(p)) for p in sorted(self._by_tool.values())]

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
                "serverInfo": {"name": "swarmd", "version": str(PROTOCOL_VERSION)},
            }
        if method == "tools/list":
            return {"tools": self.tools()}
        return self._call_tool(gateway, conn, params)

    def _call_tool(
        self, gateway: ControlGateway, conn: GatewayConnection, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        from swarm_harness.core.api.gateway import MethodError

        name = str(params.get("name", ""))
        primitive = self._by_tool.get(name)
        if primitive is None:
            raise MethodError(INVALID_PARAMS, f"unknown tool '{name}'")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            raise MethodError(INVALID_PARAMS, "'arguments' must be an object")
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
        try:
            reply = gateway.submit(conn, envelope)
        except MethodError as exc:
            return {
                "content": [{"type": "text", "text": f"invalid call: {exc.message}"}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": json.dumps(reply, sort_keys=True)}],
            "structuredContent": reply,
            "isError": reply["status"] == "rejected",
        }


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "McpMapping",
    "param_json_schema",
    "primitive_tool",
    "tool_name",
]
