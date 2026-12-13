"""swarmhd control wire protocol: framed JSON-RPC 2.0 over a local socket (arch §14, ADR 0017).

Framing: every message is a 4-byte big-endian unsigned length followed by that many bytes of
UTF-8 JSON (one JSON-RPC 2.0 request, response, or notification). Requests carry an `id`;
server push (subscribed events) are notifications without one. The same message bodies travel
over the future loopback WebSocket endpoint, one message per WebSocket frame.

This module is pure (no sockets) so both the gateway and every client share one codec.
"""

from __future__ import annotations

import json
import struct
from typing import Any

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 16 * 1024 * 1024
_HEADER = struct.Struct(">I")

# JSON-RPC 2.0 standard error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
# swarmhd application error codes (-32000..-32099 is the server-defined range).
UNAUTHENTICATED = -32001
INVALID_ENVELOPE = -32002
UNKNOWN_SUBSCRIPTION = -32003
UNKNOWN_RUN = -32004

# Server -> client notification carrying one committed event of a subscription.
EVENT_NOTIFICATION = "events.event"


class WireError(Exception):
    """Malformed frame or JSON on the control socket."""


class RpcError(Exception):
    """A JSON-RPC error response, raised client-side."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


def encode_message(message: dict[str, Any]) -> bytes:
    body = json.dumps(message, separators=(",", ":"), sort_keys=True, default=str).encode()
    if len(body) > MAX_FRAME_BYTES:
        msg = f"frame of {len(body)} bytes exceeds {MAX_FRAME_BYTES}"
        raise WireError(msg)
    return _HEADER.pack(len(body)) + body


class FrameDecoder:
    """Incremental decoder: feed raw bytes, get complete JSON messages back."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        self._buf.extend(data)
        out: list[dict[str, Any]] = []
        while len(self._buf) >= _HEADER.size:
            (length,) = _HEADER.unpack_from(self._buf)
            if length > MAX_FRAME_BYTES:
                msg = f"frame of {length} bytes exceeds {MAX_FRAME_BYTES}"
                raise WireError(msg)
            end = _HEADER.size + length
            if len(self._buf) < end:
                break
            body = bytes(self._buf[_HEADER.size : end])
            del self._buf[:end]
            try:
                decoded = json.loads(body)
            except ValueError as exc:
                raise WireError(f"invalid JSON frame: {exc}") from exc
            if not isinstance(decoded, dict):
                raise WireError("a frame must hold one JSON object")
            out.append(decoded)
        return out


def request(msg_id: int | str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}


def notification(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": method, "params": params}


def result_response(msg_id: int | str | None, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def error_response(
    msg_id: int | str | None, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


__all__ = [
    "EVENT_NOTIFICATION",
    "INTERNAL_ERROR",
    "INVALID_ENVELOPE",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "MAX_FRAME_BYTES",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "UNAUTHENTICATED",
    "UNKNOWN_RUN",
    "UNKNOWN_SUBSCRIPTION",
    "FrameDecoder",
    "RpcError",
    "WireError",
    "encode_message",
    "error_response",
    "notification",
    "request",
    "result_response",
]
