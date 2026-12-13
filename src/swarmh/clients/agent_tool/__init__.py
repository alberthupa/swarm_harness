"""Agent-side swarmh MCP stdio bridge (`swarmh-mcp`)."""

from swarmh.clients.agent_tool.mcp_server import (
    BRIEF_TOOL_NAME,
    MCP_PROTOCOL_VERSION,
    PARTICIPANT_CONTRACT,
    AgentMcpServer,
    main,
)

__all__ = [
    "BRIEF_TOOL_NAME",
    "MCP_PROTOCOL_VERSION",
    "PARTICIPANT_CONTRACT",
    "AgentMcpServer",
    "main",
]
