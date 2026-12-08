"""Control API gateway: registry export, JSON-RPC over a local socket, MCP mapping (M8)."""

from swarm_harness.core.api.gateway import (
    ControlGateway,
    ExtensionMethod,
    GatewayConnection,
    MethodError,
    default_principals,
    reply_to_dict,
    to_jsonable,
)
from swarm_harness.core.api.mcp import McpMapping, primitive_tool, tool_name

__all__ = [
    "ControlGateway",
    "ExtensionMethod",
    "GatewayConnection",
    "McpMapping",
    "MethodError",
    "default_principals",
    "primitive_tool",
    "reply_to_dict",
    "to_jsonable",
    "tool_name",
]
