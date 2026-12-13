"""Entrypoint for `python -m swarmh.clients.agent_tool`."""

from swarmh.clients.agent_tool.mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())
