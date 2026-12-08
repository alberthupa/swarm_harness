"""Loopback HTTP/WebSocket transport for the control API (M11-T1, arch §14 / §18.4, ADR 0021).

One TCP listener on `127.0.0.1` serves two things:

- `GET /rpc` with `Upgrade: websocket`: a WebSocket that carries **the same JSON-RPC messages**
  as the Unix socket, one message per text frame, to any `ControlEndpoint` (the API gateway).
  Authentication is unchanged: the first call is `session.hello {token}`.
- `GET /<file>`: the static web cockpit (`clients/web/static`). Only files that exist in that
  directory are served, read-only; there is no templating and no server-side user code.

Browser hardening, because any web page can try to reach a loopback port:

- the listener binds loopback only;
- `Host` must name this loopback port (blocks DNS rebinding);
- a WebSocket `Origin`, when sent (browsers always send one), must be this server's own origin
  (blocks cross-site WebSocket hijacking);
- static responses carry a strict CSP, `nosniff`, `no-store` and `frame-ancestors 'none'`.

Each WebSocket gets a reader thread and a writer thread draining an outbound queue, the same
shape as the Unix socket server, so a slow browser never blocks the command bus.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import mimetypes
import os
import queue
import socket
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import ControlEndpoint
from swarm_harness.sdk.websocket import (
    CLOSE_NORMAL,
    OP_CLOSE,
    OP_PING,
    OP_PONG,
    RPC_PATH,
    WebSocketError,
    WsDecoder,
    accept_key,
    encode_close,
    encode_frame,
    encode_text,
)

_STOP = object()
_FLUSH_SECONDS = 2.0
_MAX_HEAD_BYTES = 16 * 1024
_HEAD_TIMEOUT_SECONDS = 10.0
_STATIC_SUFFIXES = frozenset({".html", ".js", ".css", ".svg", ".ico", ".json"})
_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1"})


class HttpRequest:
    """A parsed request head (request line + headers; the cockpit never sends a body)."""

    __slots__ = ("headers", "method", "path", "version")

    def __init__(self, method: str, path: str, version: str, headers: Mapping[str, str]) -> None:
        self.method = method
        self.path = path
        self.version = version
        self.headers = dict(headers)

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")


def parse_request_head(raw: bytes) -> HttpRequest:
    """Parse `raw` (everything before the blank line). Raises `ValueError` if malformed."""
    try:
        text = raw.decode("latin-1")
    except UnicodeDecodeError as exc:  # pragma: no cover - latin-1 decodes every byte
        raise ValueError("undecodable request head") from exc
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise ValueError(f"bad request line: {lines[0][:80]!r}")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            raise ValueError(f"bad header line: {line[:80]!r}")
        headers[name.strip().lower()] = value.strip()
    return HttpRequest(parts[0], parts[1], parts[2], headers)


def _status_line(code: int) -> str:
    reasons = {
        101: "Switching Protocols",
        200: "OK",
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        426: "Upgrade Required",
    }
    return f"HTTP/1.1 {code} {reasons.get(code, 'Error')}\r\n"


class _WebSocketWorker:
    """One upgraded connection: frames <-> one `ControlConnection` of the gateway."""

    def __init__(self, gateway: ControlEndpoint, sock: socket.socket, leftover: bytes) -> None:
        self._sock = sock
        self._leftover = leftover
        self._outbox: queue.Queue[Any] = queue.Queue()
        self._conn = gateway.connect(self._queue_message)
        self._writer = threading.Thread(target=self._write_loop, daemon=True, name="swarmd-ws-tx")
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="swarmd-ws-rx")
        self._stopped = threading.Event()

    def _queue_message(self, message: dict[str, Any]) -> None:
        self._outbox.put(encode_text(message))

    def start(self) -> None:
        self._writer.start()
        self._reader.start()

    def _write_loop(self) -> None:
        while True:
            item = self._outbox.get()
            if item is _STOP:
                return
            try:
                self._sock.sendall(item)
            except OSError:
                self._conn.close()
                return

    def _read_loop(self) -> None:
        decoder = WsDecoder(expect_masked=True)
        close_code = CLOSE_NORMAL
        try:
            chunk = self._leftover
            while True:
                for message in decoder.feed(chunk) if chunk else ():
                    if message.opcode == OP_CLOSE:
                        close_code = message.close_code or CLOSE_NORMAL
                        return
                    if message.opcode == OP_PING:
                        self._outbox.put(encode_frame(OP_PONG, message.payload))
                    elif message.opcode == OP_PONG:
                        continue
                    else:
                        self._conn.handle(message.json())
                chunk = self._sock.recv(65536)
                if not chunk:
                    return
        except WebSocketError as exc:
            close_code = exc.close_code
        except OSError:
            pass
        finally:
            self.stop(close_code)

    def stop(self, close_code: int = CLOSE_NORMAL) -> None:
        """Close gracefully: frames already queued (e.g. a shutdown reply) are sent first."""
        if self._stopped.is_set():
            return
        self._stopped.set()
        self._conn.close()
        self._outbox.put(encode_close(close_code))
        self._outbox.put(_STOP)
        if self._writer.is_alive() and threading.current_thread() is not self._writer:
            self._writer.join(timeout=_FLUSH_SECONDS)
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()


class LoopbackWebServer:
    """Serve one `ControlEndpoint` over WebSocket (+ a static web client) on loopback."""

    def __init__(
        self,
        gateway: ControlEndpoint,
        *,
        port: int = 0,
        host: str = "127.0.0.1",
        static_dir: str | Path | None = None,
        info_path: str | Path | None = None,
    ) -> None:
        addr = ipaddress.ip_address(host)
        if addr.version != 4 or not addr.is_loopback:
            msg = f"the web endpoint binds IPv4 loopback only, not {host!r} (ADR 0021)"
            raise ValueError(msg)
        self._gateway = gateway
        self._host = host
        self._requested_port = port
        self._port = 0
        self._static = Path(static_dir).resolve() if static_dir is not None else None
        self._info_path = Path(info_path) if info_path is not None else None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._workers: list[_WebSocketWorker] = []
        self._lock = threading.Lock()
        self._closing = False

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self._port}/"

    @property
    def ws_url(self) -> str:
        return f"ws://{self._host}:{self._port}{RPC_PATH}"

    def start(self) -> LoopbackWebServer:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._host, self._requested_port))
        sock.listen(16)
        self._port = int(sock.getsockname()[1])
        self._sock = sock
        self._thread = threading.Thread(target=self._accept_loop, daemon=True, name="swarmd-web")
        self._thread.start()
        self._write_info()
        return self

    def _write_info(self) -> None:
        """Publish `{url, ws_url, port, pid}` for `swarm web`. No secret: tokens stay in tokens/."""
        if self._info_path is None:
            return
        info = {"url": self.url, "ws_url": self.ws_url, "port": self._port, "pid": os.getpid()}
        tmp = self._info_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self._info_path)

    # -- accept + dispatch ---------------------------------------------------------------------

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while True:
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            with self._lock:
                if self._closing:
                    with contextlib.suppress(OSError):
                        client.close()
                    return
            threading.Thread(
                target=self._serve_client, args=(client,), daemon=True, name="swarmd-web-http"
            ).start()

    def _serve_client(self, client: socket.socket) -> None:
        try:
            client.settimeout(_HEAD_TIMEOUT_SECONDS)
            head, leftover = _read_head(client)
            request = parse_request_head(head)
        except (OSError, ValueError):
            _respond(client, 400, b"bad request\n")
            return
        if request.method != "GET":
            _respond(client, 405, b"method not allowed\n", {"Allow": "GET"})
            return
        if not self._host_allowed(request.header("host")):
            _respond(client, 403, b"forbidden host\n")
            return
        path = request.path.split("?", 1)[0].split("#", 1)[0]
        if path == RPC_PATH:
            self._upgrade(client, request, leftover)
            return
        self._serve_static(client, path)

    def _own_authorities(self) -> frozenset[str]:
        return frozenset(f"{name}:{self._port}" for name in _LOOPBACK_NAMES | {self._host})

    def _host_allowed(self, host: str) -> bool:
        return host.lower() in self._own_authorities()

    def _origin_allowed(self, origin: str) -> bool:
        """No Origin = a non-browser client (the SDK); a browser's must be our own page."""
        if not origin:
            return True
        scheme, sep, authority = origin.lower().partition("://")
        return bool(sep) and scheme == "http" and authority in self._own_authorities()

    def _upgrade(self, client: socket.socket, request: HttpRequest, leftover: bytes) -> None:
        if "websocket" not in request.header("upgrade").lower():
            _respond(client, 426, b"websocket upgrade required\n", {"Upgrade": "websocket"})
            return
        if not self._origin_allowed(request.header("origin")):
            _respond(client, 403, b"forbidden origin\n")
            return
        key = request.header("sec-websocket-key")
        if request.header("sec-websocket-version") != "13" or not key:
            _respond(client, 400, b"websocket version 13 with a key required\n")
            return
        handshake = (
            _status_line(101)
            + "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            + f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n"
        )
        try:
            client.settimeout(None)
            client.sendall(handshake.encode("ascii"))
        except OSError:
            with contextlib.suppress(OSError):
                client.close()
            return
        worker = _WebSocketWorker(self._gateway, client, leftover)
        with self._lock:
            if self._closing:
                worker.stop()
                return
            self._workers.append(worker)
        worker.start()

    def _serve_static(self, client: socket.socket, path: str) -> None:
        target = self._static_file(path)
        if target is None:
            _respond(client, 404, b"not found\n")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
            ctype += "; charset=utf-8"
        connect = " ".join(f"ws://{a}" for a in sorted(self._own_authorities()))
        headers = {
            "Content-Type": ctype,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                f"connect-src {connect}; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"
            ),
        }
        _respond(client, 200, target.read_bytes(), headers)

    def _static_file(self, path: str) -> Path | None:
        if self._static is None:
            return None
        rel = "index.html" if path in {"", "/"} else path.lstrip("/")
        if not rel or "\\" in rel or any(part in {"", ".", ".."} for part in rel.split("/")):
            return None
        target = (self._static / rel).resolve()
        if not target.is_relative_to(self._static) or target.suffix not in _STATIC_SUFFIXES:
            return None
        return target if target.is_file() else None

    # -- lifecycle -----------------------------------------------------------------------------

    def serve_forever(self) -> None:
        if self._thread is None:
            self.start()
        assert self._thread is not None
        self._thread.join()

    def close(self) -> None:
        with self._lock:
            self._closing = True
            workers = list(self._workers)
            self._workers.clear()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                self._sock.close()
        for worker in workers:
            worker.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._info_path is not None:
            with contextlib.suppress(OSError):
                self._info_path.unlink()

    def __enter__(self) -> LoopbackWebServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()


def _read_head(client: socket.socket) -> tuple[bytes, bytes]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        if len(buf) > _MAX_HEAD_BYTES:
            raise ValueError("request head too large")
        chunk = client.recv(4096)
        if not chunk:
            raise ValueError("connection closed before the request head ended")
        buf.extend(chunk)
    head, _, rest = bytes(buf).partition(b"\r\n\r\n")
    return head, rest


def _respond(
    client: socket.socket,
    code: int,
    body: bytes,
    headers: Mapping[str, str] | None = None,
) -> None:
    lines = [_status_line(code).rstrip("\r\n")]
    merged = {"Content-Type": "text/plain; charset=utf-8", **dict(headers or {})}
    merged["Content-Length"] = str(len(body))
    merged["Connection"] = "close"
    lines += [f"{k}: {v}" for k, v in merged.items()]
    with contextlib.suppress(OSError):
        client.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
    with contextlib.suppress(OSError):
        client.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        client.close()


__all__ = ["HttpRequest", "LoopbackWebServer", "parse_request_head"]
