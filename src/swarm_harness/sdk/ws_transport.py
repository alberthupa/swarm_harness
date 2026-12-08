"""`SwarmClient` over the loopback WebSocket endpoint (M11-T1, ADR 0021).

`WebSocketTransport` is a `ByteTransport`: it turns the client's length-prefixed frames into
WebSocket text frames and back, byte for byte. The JSON-RPC bodies are therefore identical on
both transports, which is what makes the web client a *sibling* of the TUI: every client — the
CLI, the cockpit, the browser SPA — exchanges the same messages with the same gateway.
"""

from __future__ import annotations

import contextlib
import socket
import struct
import threading
from urllib.parse import urlsplit

from swarm_harness.sdk.websocket import (
    OP_CLOSE,
    OP_PING,
    OP_PONG,
    OP_TEXT,
    WebSocketError,
    WsDecoder,
    accept_key,
    encode_close,
    encode_frame,
    new_client_key,
)

_HEADER = struct.Struct(">I")


class WebSocketTransport:
    """A connected client WebSocket presented as an ordered byte stream of wire frames."""

    def __init__(self, sock: socket.socket, leftover: bytes = b"") -> None:
        self._sock = sock
        self._decoder = WsDecoder(expect_masked=False)
        self._send_lock = threading.Lock()
        self._inbox = bytearray()
        self._leftover = leftover
        self._closed = False

    @classmethod
    def connect(
        cls, url: str, *, origin: str | None = None, timeout: float = 10.0
    ) -> WebSocketTransport:
        """Open `ws://host:port/path` (loopback endpoint) and complete the RFC 6455 handshake."""
        parts = urlsplit(url)
        if parts.scheme != "ws" or parts.hostname is None or parts.port is None:
            msg = f"expected ws://host:port/path, got {url!r}"
            raise ValueError(msg)
        sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
        key = new_client_key()
        lines = [
            f"GET {parts.path or '/'} HTTP/1.1",
            f"Host: {parts.netloc}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        try:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("server closed during the WebSocket handshake")
                buf.extend(chunk)
            head, _, rest = bytes(buf).partition(b"\r\n\r\n")
            status, *header_lines = head.decode("latin-1").split("\r\n")
            if " 101 " not in f"{status} ":
                raise ConnectionError(f"WebSocket upgrade refused: {status}")
            headers = {
                n.strip().lower(): v.strip() for n, _, v in (h.partition(":") for h in header_lines)
            }
            if headers.get("sec-websocket-accept") != accept_key(key):
                raise ConnectionError("bad Sec-WebSocket-Accept in the handshake reply")
        except BaseException:
            sock.close()
            raise
        sock.settimeout(None)
        return cls(sock, rest)

    # -- ByteTransport ---------------------------------------------------------------------

    def sendall(self, data: bytes) -> None:
        # SwarmClient writes whole frames; each body becomes one text frame, unchanged.
        out = bytearray()
        view = memoryview(data)
        while view:
            (length,) = _HEADER.unpack_from(view)
            body = bytes(view[_HEADER.size : _HEADER.size + length])
            out += encode_frame(OP_TEXT, body, mask=True)
            view = view[_HEADER.size + length :]
        with self._send_lock:
            self._sock.sendall(bytes(out))

    def recv(self, bufsize: int) -> bytes:
        while not self._inbox:
            if self._closed:
                return b""
            chunk, self._leftover = (self._leftover, b"") if self._leftover else (b"", b"")
            if not chunk:
                chunk = self._sock.recv(65536)
            if not chunk:
                self._closed = True
                return b""
            try:
                messages = self._decoder.feed(chunk)
            except WebSocketError as exc:
                raise OSError(str(exc)) from exc
            for message in messages:
                if message.opcode == OP_TEXT:
                    self._inbox += _HEADER.pack(len(message.payload)) + message.payload
                elif message.opcode == OP_PING:
                    with self._send_lock:
                        self._sock.sendall(encode_frame(OP_PONG, message.payload, mask=True))
                elif message.opcode == OP_CLOSE:
                    self._closed = True
                    break
        out = bytes(self._inbox[:bufsize])
        del self._inbox[:bufsize]
        return out

    def close(self) -> None:
        with self._send_lock, contextlib.suppress(OSError):
            self._sock.sendall(encode_close(mask=True))
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()


__all__ = ["WebSocketTransport"]
