"""RFC 6455 WebSocket codec for the loopback web endpoint (M11-T1, arch §14 / §18.4, ADR 0021).

The web endpoint speaks *the same JSON-RPC messages* as the local socket: one JSON-RPC message
per WebSocket text frame instead of one per length-prefixed frame. This module is pure (no
sockets, no threads) so the server adapter, the Python client transport and the tests share
one codec. Only what the control API needs is implemented: text/close/ping/pong frames,
fragmented messages, client masking, a size cap; no extensions or subprotocols.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass
from typing import Any

from swarm_harness.sdk.wire import MAX_FRAME_BYTES, WireError

#: The JSON-RPC endpoint path on the loopback web server.
RPC_PATH = "/rpc"

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
_CONTROL_OPS = frozenset({OP_CLOSE, OP_PING, OP_PONG})
_DATA_OPS = frozenset({OP_TEXT, OP_BINARY})

CLOSE_NORMAL = 1000
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_UNSUPPORTED = 1003
CLOSE_INVALID_PAYLOAD = 1007
CLOSE_TOO_BIG = 1009


class WebSocketError(WireError):
    """A protocol violation on the WebSocket; `close_code` is what to send the peer."""

    def __init__(self, message: str, close_code: int = CLOSE_PROTOCOL_ERROR) -> None:
        super().__init__(message)
        self.close_code = close_code


def accept_key(client_key: str) -> str:
    """The `Sec-WebSocket-Accept` value for a client's `Sec-WebSocket-Key` (RFC 6455 §4.2.2)."""
    digest = hashlib.sha1((client_key.strip() + _GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def new_client_key() -> str:
    return base64.b64encode(os.urandom(16)).decode("ascii")


def _apply_mask(payload: bytes, mask: bytes) -> bytes:
    if not payload:
        return payload
    # XOR via big ints: fast enough for control-API messages, no per-byte Python loop.
    repeated = (mask * (len(payload) // 4 + 1))[: len(payload)]
    value = int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")
    return value.to_bytes(len(payload), "big")


def encode_frame(opcode: int, payload: bytes = b"", *, mask: bool = False) -> bytes:
    """One final frame. Clients must mask (`mask=True`); servers must not (RFC 6455 §5.1)."""
    if opcode in _CONTROL_OPS and len(payload) > 125:
        raise WebSocketError("control frame payload exceeds 125 bytes")
    if len(payload) > MAX_FRAME_BYTES:
        raise WebSocketError(f"frame of {len(payload)} bytes exceeds {MAX_FRAME_BYTES}")
    head = bytearray([0x80 | opcode])
    mask_bit = 0x80 if mask else 0
    length = len(payload)
    if length < 126:
        head.append(mask_bit | length)
    elif length < 1 << 16:
        head.append(mask_bit | 126)
        head += struct.pack(">H", length)
    else:
        head.append(mask_bit | 127)
        head += struct.pack(">Q", length)
    if mask:
        key = os.urandom(4)
        return bytes(head) + key + _apply_mask(payload, key)
    return bytes(head) + payload


def encode_text(message: dict[str, Any], *, mask: bool = False) -> bytes:
    """One JSON-RPC message as one text frame (the same body the socket transport frames)."""
    body = json.dumps(message, separators=(",", ":"), sort_keys=True, default=str).encode()
    return encode_frame(OP_TEXT, body, mask=mask)


def encode_close(code: int = CLOSE_NORMAL, reason: str = "", *, mask: bool = False) -> bytes:
    payload = struct.pack(">H", code) + reason.encode()[:120]
    return encode_frame(OP_CLOSE, payload, mask=mask)


@dataclass(frozen=True, slots=True)
class WsMessage:
    """A complete message (data, possibly reassembled) or one control frame."""

    opcode: int
    payload: bytes

    def json(self) -> dict[str, Any]:
        """Decode a text message as one JSON-RPC object."""
        if self.opcode != OP_TEXT:
            raise WebSocketError("only text frames carry JSON-RPC", CLOSE_UNSUPPORTED)
        try:
            decoded = json.loads(self.payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise WebSocketError(f"invalid JSON message: {exc}", CLOSE_INVALID_PAYLOAD) from exc
        if not isinstance(decoded, dict):
            raise WebSocketError("a message must hold one JSON object", CLOSE_INVALID_PAYLOAD)
        return decoded

    @property
    def close_code(self) -> int | None:
        if self.opcode != OP_CLOSE or len(self.payload) < 2:
            return None
        return int(struct.unpack(">H", self.payload[:2])[0])


class WsDecoder:
    """Incremental frame decoder. Feed raw bytes; get complete messages and control frames.

    `expect_masked=True` on the server (client frames must be masked), `False` on the client.
    Fragmented data messages are reassembled; control frames may interleave them.
    """

    def __init__(self, *, expect_masked: bool, max_message: int = MAX_FRAME_BYTES) -> None:
        self._expect_masked = expect_masked
        self._max = max_message
        self._buf = bytearray()
        self._frag_op: int | None = None
        self._frag = bytearray()

    def feed(self, data: bytes) -> list[WsMessage]:
        self._buf.extend(data)
        out: list[WsMessage] = []
        while True:
            frame = self._next_frame()
            if frame is None:
                return out
            fin, opcode, payload = frame
            message = self._assemble(fin, opcode, payload)
            if message is not None:
                out.append(message)

    def _next_frame(self) -> tuple[bool, int, bytes] | None:
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        if b0 & 0x70:
            raise WebSocketError("reserved bits set (no extension was negotiated)")
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        if masked != self._expect_masked:
            raise WebSocketError("client frames must be masked; server frames must not be")
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < 4:
                return None
            (length,) = struct.unpack_from(">H", buf, 2)
            offset = 4
        elif length == 127:
            if len(buf) < 10:
                return None
            (length,) = struct.unpack_from(">Q", buf, 2)
            offset = 10
        if opcode in _CONTROL_OPS and (length > 125 or not fin):
            raise WebSocketError("control frames must be final and at most 125 bytes")
        if length > self._max:
            raise WebSocketError(f"frame of {length} bytes exceeds {self._max}", CLOSE_TOO_BIG)
        key = b""
        if masked:
            if len(buf) < offset + 4:
                return None
            key = bytes(buf[offset : offset + 4])
            offset += 4
        end = offset + length
        if len(buf) < end:
            return None
        payload = bytes(buf[offset:end])
        del buf[:end]
        if masked:
            payload = _apply_mask(payload, key)
        return fin, opcode, payload

    def _assemble(self, fin: bool, opcode: int, payload: bytes) -> WsMessage | None:
        if opcode in _CONTROL_OPS:
            return WsMessage(opcode, payload)
        if opcode == OP_CONTINUATION:
            if self._frag_op is None:
                raise WebSocketError("continuation frame without a message to continue")
            self._frag.extend(payload)
            if len(self._frag) > self._max:
                raise WebSocketError("fragmented message too large", CLOSE_TOO_BIG)
            if not fin:
                return None
            message = WsMessage(self._frag_op, bytes(self._frag))
            self._frag_op = None
            self._frag.clear()
            return message
        if opcode not in _DATA_OPS:
            raise WebSocketError(f"unknown opcode {opcode:#x}")
        if self._frag_op is not None:
            raise WebSocketError("new data frame inside a fragmented message")
        if fin:
            return WsMessage(opcode, payload)
        self._frag_op = opcode
        self._frag = bytearray(payload)
        return None


__all__ = [
    "CLOSE_INVALID_PAYLOAD",
    "CLOSE_NORMAL",
    "CLOSE_PROTOCOL_ERROR",
    "CLOSE_TOO_BIG",
    "CLOSE_UNSUPPORTED",
    "OP_BINARY",
    "OP_CLOSE",
    "OP_CONTINUATION",
    "OP_PING",
    "OP_PONG",
    "OP_TEXT",
    "RPC_PATH",
    "WebSocketError",
    "WsDecoder",
    "WsMessage",
    "accept_key",
    "encode_close",
    "encode_frame",
    "encode_text",
    "new_client_key",
]
