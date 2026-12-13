"""Web cockpit: a static SPA, the browser sibling of the cockpit TUI (M11-T2, ADR 0021).

Everything here is static files under `static/` (HTML, CSS, JS; no build step). swarmhd's
loopback web adapter serves them read-only and the page talks to the *same* control API as the
TUI — JSON-RPC 2.0 over a WebSocket instead of the Unix socket. There is no server-side code
for this client: no templating, no per-user rendering, no write path but `command.submit`.
"""

STATIC_DIR_NAME = "static"

__all__ = ["STATIC_DIR_NAME"]
