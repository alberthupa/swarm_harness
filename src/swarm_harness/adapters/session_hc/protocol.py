"""Framed JSON-RPC 2.0 wire client for `hc connect` (M3-T3, arch §10.6).

Wire protocol (verified against herdr-core / hc 0.1.22):
1. Initial handshake over stdin/stdout is line-delimited JSON-RPC 2.0:
   -> {"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {"framed": true}}\n
   <- {"jsonrpc": "2.0", "id": 1, "result": {"framed": true, ...}}\n
2. Once `framed: true` is negotiated, every frame uses a 9-byte little-endian header:
   struct.pack("<IBI", channel, kind, length) + payload_bytes
   - channel 0, kind 0: JSON-RPC 2.0 request/response payload (UTF-8 JSON)
   - channel N (>0), kind 0: subscription event stream (newline-delimited JSON notifications)
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import struct
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import IO, Any, Protocol

from swarm_harness.core.domain import (
    SessionBlockedError,
    SessionError,
    SessionNotFoundError,
    SessionNotReadyError,
    SessionTransportError,
)

FRAME_HEADER = struct.Struct("<IBI")
CHANNEL_RPC = 0
FRAME_KIND_DATA = 0

_CHANNEL_CLOSED = object()


def encode_frame(channel: int, kind: int, payload: bytes) -> bytes:
    """Encode a single `hc` binary frame with its 9-byte little-endian header."""
    return FRAME_HEADER.pack(channel, kind, len(payload)) + payload


def decode_frame_header(header: bytes) -> tuple[int, int, int]:
    """Decode a 9-byte `hc` frame header into `(channel, kind, length)`."""
    if len(header) != FRAME_HEADER.size:
        msg = f"Expected {FRAME_HEADER.size}-byte frame header, got {len(header)} bytes"
        raise SessionTransportError(msg)
    channel, kind, length = FRAME_HEADER.unpack(header)
    return int(channel), int(kind), int(length)


def read_exact(stream: IO[bytes], n: int) -> bytes:
    """Read exactly `n` bytes from `stream`, returning fewer only on EOF."""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class HcRpcError(SessionTransportError):
    """Structured JSON-RPC 2.0 error returned by `hc`."""

    def __init__(
        self,
        *,
        method: str,
        code: int,
        message: str,
        kind: str | None = None,
        hint: str | None = None,
    ) -> None:
        detail = f" (kind={kind})" if kind else ""
        super().__init__(f"hc RPC '{method}' failed [{code}]{detail}: {message}")
        self.method = method
        self.code = code
        self.rpc_message = message
        self.kind = kind
        self.hint = hint


def translate_hc_error(
    error: HcRpcError,
    *,
    session_id: str | None = None,
) -> SessionError:
    """Map an HcRpcError `data.kind` to the corresponding domain SessionError subclass."""
    sid = session_id or "<unknown>"
    if error.kind in {"not_found", "terminal_not_found", "unknown_terminal"}:
        return SessionNotFoundError(sid)
    if error.kind == "blocked":
        return SessionBlockedError(sid)
    if error.kind in {"status_mismatch", "unavailable"}:
        return SessionNotReadyError(sid, error.kind)
    if error.kind == "finished":
        return SessionError(f"Session '{sid}' has already finished: {error.rpc_message}")
    return error


class HcByteTransport(Protocol):
    """Low-level byte-stream transport beneath HcFramedClient (subprocess or loopback pipe)."""

    def write_bytes(self, data: bytes) -> None: ...

    def flush(self) -> None: ...

    def read_line(self) -> bytes: ...

    def read_exact(self, n: int) -> bytes: ...

    def close(self) -> None: ...


class SubprocessHcTransport:
    """Transport spawning a long-lived `hc connect` child process."""

    def __init__(
        self,
        *,
        hc_binary: str = "hc",
        session: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> None:
        cmd = [hc_binary, "connect"]
        if session is not None:
            cmd.extend(["--session", session])
        merged_env = os.environ.copy()
        if env is not None:
            merged_env.update({str(k): str(v) for k, v in env.items()})
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=merged_env,
                cwd=cwd,
            )
        except OSError as exc:
            msg = f"Failed to launch '{' '.join(cmd)}': {exc}"
            raise SessionTransportError(msg) from exc

        if self._proc.stdin is None or self._proc.stdout is None:
            self.close()
            msg = "hc connect subprocess failed to attach stdin/stdout pipes"
            raise SessionTransportError(msg)

        self._stdin: IO[bytes] = self._proc.stdin
        self._stdout: IO[bytes] = self._proc.stdout
        self._closed = False

    def write_bytes(self, data: bytes) -> None:
        try:
            self._stdin.write(data)
        except OSError as exc:
            msg = f"Failed writing to hc connect stdin: {exc}"
            raise SessionTransportError(msg) from exc

    def flush(self) -> None:
        try:
            self._stdin.flush()
        except OSError as exc:
            msg = f"Failed flushing hc connect stdin: {exc}"
            raise SessionTransportError(msg) from exc

    def read_line(self) -> bytes:
        try:
            return self._stdout.readline()
        except OSError as exc:
            msg = f"Failed reading line from hc connect stdout: {exc}"
            raise SessionTransportError(msg) from exc

    def read_exact(self, n: int) -> bytes:
        try:
            return read_exact(self._stdout, n)
        except OSError as exc:
            msg = f"Failed reading frame bytes from hc connect stdout: {exc}"
            raise SessionTransportError(msg) from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2.0)


@dataclass
class _PendingCall:
    event: threading.Event
    response: dict[str, Any] | None = None
    error: Exception | None = None


class HcFramedClient:
    """Thread-safe framed JSON-RPC 2.0 client multiplexing RPC calls and event channels."""

    def __init__(self, transport: HcByteTransport) -> None:
        self._transport = transport
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._closed = False
        self._pending: dict[int, _PendingCall] = {}
        self._channels: dict[int, queue.Queue[dict[str, Any] | object]] = {}
        self._early_channel_msgs: dict[int, list[dict[str, Any]]] = {}

        hello_result = self._handshake()
        self._server_version = str(hello_result.get("version", "unknown"))
        self._features = tuple(str(f) for f in hello_result.get("features", ()))
        self._methods = tuple(str(m) for m in hello_result.get("methods", ()))

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="hc-framed-reader",
            daemon=True,
        )
        self._reader_thread.start()

    @property
    def server_version(self) -> str:
        return self._server_version

    @property
    def features(self) -> tuple[str, ...]:
        return self._features

    @property
    def methods(self) -> tuple[str, ...]:
        return self._methods

    def _handshake(self) -> dict[str, Any]:
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "hello",
            "params": {"framed": True},
        }
        raw = (json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8")
        self._transport.write_bytes(raw)
        self._transport.flush()

        line = self._transport.read_line()
        if not line:
            msg = "hc connect closed before completing hello handshake"
            raise SessionTransportError(msg)
        try:
            reply = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"Invalid JSON in hc hello reply: {line!r}"
            raise SessionTransportError(msg) from exc

        if "error" in reply:
            err = reply["error"]
            data = err.get("data") if isinstance(err.get("data"), dict) else {}
            raise HcRpcError(
                method="hello",
                code=int(err.get("code", -32000)),
                message=str(err.get("message", "hello failed")),
                kind=str(data["kind"]) if "kind" in data else None,
                hint=str(data["hint"]) if "hint" in data else None,
            )

        result = reply.get("result")
        if not isinstance(result, dict) or not result.get("framed"):
            msg = f"hc server did not negotiate framed mode: {reply!r}"
            raise SessionTransportError(msg)
        return result

    def _reader_loop(self) -> None:
        try:
            while True:
                hdr = self._transport.read_exact(FRAME_HEADER.size)
                if len(hdr) < FRAME_HEADER.size:
                    break
                channel, kind, length = decode_frame_header(hdr)
                body = self._transport.read_exact(length)
                if len(body) < length:
                    break
                if kind != FRAME_KIND_DATA:
                    continue
                if channel == CHANNEL_RPC:
                    self._handle_rpc_frame(body)
                else:
                    self._handle_channel_frame(channel, body)
        except Exception as exc:
            self._fail_all_pending(SessionTransportError(f"hc reader loop terminated: {exc}"))
        finally:
            self._fail_all_pending(SessionTransportError("hc connection closed"))

    def _handle_rpc_frame(self, body: bytes) -> None:
        try:
            msg = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        req_id = msg.get("id")
        if not isinstance(req_id, int):
            return
        with self._state_lock:
            pending = self._pending.pop(req_id, None)
        if pending is not None:
            pending.response = msg
            pending.event.set()

    def _handle_channel_frame(self, channel: int, body: bytes) -> None:
        text = body.decode("utf-8", errors="replace")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            with self._state_lock:
                q = self._channels.get(channel)
                if q is not None:
                    q.put(msg)
                else:
                    self._early_channel_msgs.setdefault(channel, []).append(msg)

    def _fail_all_pending(self, error: Exception) -> None:
        with self._state_lock:
            pending_items = list(self._pending.values())
            self._pending.clear()
            channel_queues = list(self._channels.values())
        for pending in pending_items:
            pending.error = error
            pending.event.set()
        for q in channel_queues:
            q.put(_CHANNEL_CLOSED)

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = 30.0,
    ) -> dict[str, Any]:
        """Send one framed JSON-RPC 2.0 request on channel 0 and return its `result`."""
        with self._state_lock:
            if self._closed:
                msg = f"Cannot call '{method}': hc client is closed"
                raise SessionTransportError(msg)
            self._next_id += 1
            req_id = self._next_id
            pending = _PendingCall(event=threading.Event())
            self._pending[req_id] = pending

        req: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        payload = json.dumps(req, separators=(",", ":")).encode("utf-8")
        frame = encode_frame(CHANNEL_RPC, FRAME_KIND_DATA, payload)
        try:
            with self._write_lock:
                self._transport.write_bytes(frame)
                self._transport.flush()
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise

        signaled = pending.event.wait(timeout=timeout_s)
        if not signaled:
            with self._state_lock:
                self._pending.pop(req_id, None)
            msg = f"hc RPC '{method}' timed out after {timeout_s}s"
            raise SessionTransportError(msg)

        if pending.error is not None:
            raise pending.error
        assert pending.response is not None
        if "error" in pending.response:
            err = pending.response["error"]
            data = err.get("data") if isinstance(err.get("data"), dict) else {}
            raise HcRpcError(
                method=method,
                code=int(err.get("code", -32000)),
                message=str(err.get("message", "RPC error")),
                kind=str(data["kind"]) if "kind" in data else None,
                hint=str(data["hint"]) if "hint" in data else None,
            )
        result = pending.response.get("result")
        if not isinstance(result, dict):
            return {"value": result}
        return result

    def open_subscription(
        self,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None = 30.0,
    ) -> tuple[int, dict[str, Any], queue.Queue[dict[str, Any] | object]]:
        """Invoke `events.subscribe` and attach a zero-race queue for its stream channel."""
        result = self.call("events.subscribe", params, timeout_s=timeout_s)
        raw_channel = result.get("channel")
        if not isinstance(raw_channel, int) or raw_channel <= 0:
            msg = f"hc events.subscribe did not return a valid framed channel: {result!r}"
            raise SessionTransportError(msg)
        q: queue.Queue[dict[str, Any] | object] = queue.Queue()
        with self._state_lock:
            early = self._early_channel_msgs.pop(raw_channel, [])
            for msg_item in early:
                q.put(msg_item)
            self._channels[raw_channel] = q
        return raw_channel, result, q

    def close_subscription(self, channel: int) -> None:
        with self._state_lock:
            q = self._channels.pop(channel, None)
            self._early_channel_msgs.pop(channel, None)
        if q is not None:
            q.put(_CHANNEL_CLOSED)

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._transport.close()
        self._fail_all_pending(SessionTransportError("hc client closed"))
        if self._reader_thread.is_alive():
            self._reader_thread.join(timeout=2.0)


__all__ = [
    "CHANNEL_RPC",
    "FRAME_HEADER",
    "FRAME_KIND_DATA",
    "_CHANNEL_CLOSED",
    "HcByteTransport",
    "HcFramedClient",
    "HcRpcError",
    "SubprocessHcTransport",
    "decode_frame_header",
    "encode_frame",
    "read_exact",
    "translate_hc_error",
]
