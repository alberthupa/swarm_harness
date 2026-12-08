"""Loopback WebSocket transport adapter + static web cockpit server (M11-T1, ADR 0021)."""

from swarm_harness.adapters.control_websocket.server import (
    HttpRequest,
    LoopbackWebServer,
    parse_request_head,
)

__all__ = ["HttpRequest", "LoopbackWebServer", "parse_request_head"]
