"""In-process framed JSON-RPC mock `hc` server for contract testing HcSessionAdapter (M3-T3).

Speaks the exact `hc connect` wire protocol (line-mode `hello` handshake with `framed: true`,
followed by 9-byte `<IBI` little-endian channel/kind/length frames on channel 0 for RPC
and channel N for `events.subscribe` notifications).
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, BinaryIO

from swarm_harness.adapters.session_hc.protocol import (
    CHANNEL_RPC,
    FRAME_HEADER,
    FRAME_KIND_DATA,
    decode_frame_header,
    encode_frame,
    read_exact,
)


class PipeHcTransport:
    """Bidirectional OS-pipe byte transport connecting HcFramedClient to MockHcFramedServer."""

    def __init__(self, read_stream: BinaryIO, write_stream: BinaryIO) -> None:
        self._r = read_stream
        self._w = write_stream
        self._closed = False

    def write_bytes(self, data: bytes) -> None:
        self._w.write(data)

    def flush(self) -> None:
        self._w.flush()

    def read_line(self) -> bytes:
        return self._r.readline()

    def read_exact(self, n: int) -> bytes:
        return read_exact(self._r, n)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for s in (self._w, self._r):
            with contextlib.suppress(OSError):
                s.close()


@dataclass
class _MockTerminal:
    address: str
    argv: list[str]
    cwd: str
    labels: dict[str, str]
    parent: str | None
    die_with_parent: bool
    notify: bool
    state: str = "live"
    status_word: str | None = None
    blocked_kind: str | None = None
    status_msg: str | None = None
    turn: int = 0
    exit_code: int | None = None
    reason: str | None = None
    removed: bool = False
    output_lines: list[str] = field(default_factory=list)

    def to_hc_dict(self) -> dict[str, Any]:
        status_obj: dict[str, Any] | None = None
        if self.state == "live" and self.status_word is not None:
            status_obj = {"state": self.status_word}
            if self.blocked_kind is not None:
                status_obj["kind"] = self.blocked_kind
            if self.status_msg is not None:
                status_obj["msg"] = self.status_msg
        return {
            "address": self.address,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "labels": dict(self.labels),
            "parent": self.parent,
            "die_with_parent": self.die_with_parent,
            "notify": self.notify,
            "state": self.state,
            "status": status_obj,
            "reported": status_obj is not None,
            "turn": self.turn,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "created_ms": 1,
            "screen": "exact",
            "cols": 200,
            "rows": 50,
        }


class MockHcFramedServer:
    """Thread-safe in-process wire-compatible `hc connect` server for contract testing."""

    def __init__(self) -> None:
        c2s_r_fd, c2s_w_fd = os.pipe()
        s2c_r_fd, s2c_w_fd = os.pipe()

        self._client_transport = PipeHcTransport(
            read_stream=os.fdopen(s2c_r_fd, "rb", buffering=0),
            write_stream=os.fdopen(c2s_w_fd, "wb", buffering=0),
        )
        self._server_in: BinaryIO = os.fdopen(c2s_r_fd, "rb", buffering=0)
        self._server_out: BinaryIO = os.fdopen(s2c_w_fd, "wb", buffering=0)

        self._write_lock = threading.Lock()
        self._cond = threading.Condition(threading.RLock())
        self._next_tid = 0
        self._next_channel = 0
        self._next_seq = 0
        self._terminals: dict[str, _MockTerminal] = {}
        self._subscriptions: dict[int, dict[str, str]] = {}
        self.recorded_run_params: list[dict[str, Any]] = []

        self._thread = threading.Thread(
            target=self._serve_loop,
            name="mock-hc-framed-server",
            daemon=True,
        )
        self._thread.start()

    @property
    def client_transport(self) -> PipeHcTransport:
        return self._client_transport

    def set_terminal_status(
        self,
        address: str,
        status_word: str,
        *,
        blocked_kind: str | None = None,
        msg: str | None = None,
    ) -> None:
        with self._cond:
            term = self._terminals[address]
            prev = term.status_word
            term.status_word = status_word
            term.blocked_kind = blocked_kind
            term.status_msg = msg
            if prev == "working" and status_word in {"idle", "done"}:
                term.turn += 1
                self._broadcast_locked(term, "turn", {"turn": term.turn})
            data: dict[str, Any] = {"state": status_word}
            if blocked_kind is not None:
                data["kind"] = blocked_kind
            if msg is not None:
                data["msg"] = msg
            self._broadcast_locked(term, "status", data)
            self._cond.notify_all()

    def _send_frame(self, channel: int, payload: bytes) -> None:
        frame = encode_frame(channel, FRAME_KIND_DATA, payload)
        with self._write_lock:
            try:
                self._server_out.write(frame)
                self._server_out.flush()
            except OSError:
                pass

    def _broadcast_locked(
        self,
        term: _MockTerminal,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        self._next_seq += 1
        seq = self._next_seq
        notif = {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "seq": seq,
                "terminal": term.address,
                "type": event_type,
                "data": data,
            },
        }
        line = (json.dumps(notif, separators=(",", ":")) + "\n").encode("utf-8")
        for ch, label_filter in list(self._subscriptions.items()):
            if all(term.labels.get(k) == v for k, v in label_filter.items()):
                self._send_frame(ch, line)

    def _serve_loop(self) -> None:
        try:
            hello_line = self._server_in.readline()
            if not hello_line:
                return
            hello_req = json.loads(hello_line.decode("utf-8"))
            hello_reply = {
                "jsonrpc": "2.0",
                "id": hello_req["id"],
                "result": {
                    "core": {"id": "mock-hc-core", "name": "mock"},
                    "features": ["framed", "events", "status"],
                    "framed": True,
                    "generation": 1,
                    "methods": [
                        "hello",
                        "terminal.run",
                        "terminal.send",
                        "terminal.interrupt",
                        "terminal.kill",
                        "terminal.rm",
                        "terminal.read",
                        "terminal.get",
                        "terminal.list",
                        "terminal.wait",
                        "events.subscribe",
                    ],
                    "version": "0.1.22-mock",
                },
            }
            with self._write_lock:
                self._server_out.write(
                    (json.dumps(hello_reply, separators=(",", ":")) + "\n").encode("utf-8")
                )
                self._server_out.flush()

            while True:
                hdr = read_exact(self._server_in, FRAME_HEADER.size)
                if len(hdr) < FRAME_HEADER.size:
                    break
                channel, _kind, length = decode_frame_header(hdr)
                body = read_exact(self._server_in, length)
                if len(body) < length:
                    break
                if channel != CHANNEL_RPC:
                    continue
                req = json.loads(body.decode("utf-8"))
                # Dispatch RPC on a worker thread so blocking calls like terminal.wait
                # do not stall concurrent RPCs (e.g., terminal.interrupt / terminal.get).
                threading.Thread(
                    target=self._handle_rpc,
                    args=(req,),
                    daemon=True,
                ).start()
        except OSError:
            pass
        finally:
            for s in (self._server_in, self._server_out):
                with contextlib.suppress(OSError):
                    s.close()

    def _reply_ok(self, req_id: int, result: dict[str, Any]) -> None:
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "result": result},
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_frame(CHANNEL_RPC, payload)

    def _reply_err(self, req_id: int, kind: str, message: str) -> None:
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": message, "data": {"kind": kind}},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_frame(CHANNEL_RPC, payload)

    def _handle_rpc(self, req: dict[str, Any]) -> None:
        req_id = int(req["id"])
        method = str(req["method"])
        params = dict(req.get("params") or {})

        if method == "terminal.wait":
            self._handle_wait(req_id, params)
            return

        with self._cond:
            if method == "terminal.run":
                self.recorded_run_params.append(dict(params))
                self._next_tid += 1
                addr = f"t{self._next_tid}"
                argv = [str(a) for a in params.get("argv", ())]
                labels = {str(k): str(v) for k, v in dict(params.get("labels", {})).items()}
                no_parent = bool(params.get("no_parent", False))
                outlive_parent = bool(params.get("outlive_parent", False))
                die_with_parent = bool(params.get("die_with_parent", not outlive_parent))
                if no_parent and outlive_parent:
                    die_with_parent = False

                initial_status: str | None = "idle"
                blocked_kind: str | None = None
                if "--working" in argv:
                    initial_status = "working"
                elif "--blocked" in argv:
                    initial_status = "blocked"
                    blocked_kind = "permission"

                term = _MockTerminal(
                    address=addr,
                    argv=argv,
                    cwd=str(params.get("cwd", "/tmp")),
                    labels=labels,
                    parent=None if no_parent else "t0",
                    die_with_parent=die_with_parent,
                    notify=not bool(params.get("no_notify", False)),
                    status_word=initial_status,
                    blocked_kind=blocked_kind,
                )
                self._terminals[addr] = term
                self._broadcast_locked(term, "created", term.to_hc_dict())
                self._reply_ok(req_id, term.to_hc_dict())
                return

            if method == "terminal.list":
                include_all = bool(params.get("all", False))
                label_filter = {str(k): str(v) for k, v in dict(params.get("labels", {})).items()}
                terms = [
                    t.to_hc_dict()
                    for t in self._terminals.values()
                    if not t.removed
                    and (include_all or t.state == "live")
                    and all(t.labels.get(k) == v for k, v in label_filter.items())
                ]
                self._reply_ok(req_id, {"terminals": terms, "hidden_finished": 0, "machines": []})
                return

            if method == "events.subscribe":
                self._next_channel += 1
                ch = self._next_channel
                label_filter = {str(k): str(v) for k, v in dict(params.get("labels", {})).items()}
                self._subscriptions[ch] = label_filter
                matching = [
                    t.to_hc_dict()
                    for t in self._terminals.values()
                    if not t.removed and all(t.labels.get(k) == v for k, v in label_filter.items())
                ]
                self._reply_ok(
                    req_id,
                    {"channel": ch, "seq": self._next_seq, "terminals": matching},
                )
                return

            tid = str(params.get("terminal", ""))
            term_opt = self._terminals.get(tid)
            if term_opt is None or term_opt.removed:
                self._reply_err(req_id, "not_found", f'no terminal "{tid}"')
                return

            if method == "terminal.get":
                self._reply_ok(req_id, term_opt.to_hc_dict())
            elif method == "terminal.read":
                lines = term_opt.output_lines
                if params.get("lines") is not None:
                    n = int(params["lines"])
                    lines = lines[-n:] if n > 0 else []
                self._reply_ok(
                    req_id,
                    {"text": "\n".join(lines), "complete": True, "how": "history", "why": None},
                )
            elif method == "terminal.send":
                if term_opt.state != "live":
                    self._reply_err(req_id, "finished", "terminal finished")
                    return
                if term_opt.status_word == "blocked" and not bool(params.get("force", False)):
                    self._reply_err(req_id, "blocked", "terminal is blocked")
                    return
                text = str(params["text"])
                term_opt.output_lines.append(text)
                prev_word = term_opt.status_word
                term_opt.turn += 1
                self._broadcast_locked(term_opt, "turn", {"turn": term_opt.turn})
                self._reply_ok(
                    req_id,
                    {"started": True, "status": prev_word, "turn": term_opt.turn},
                )
                self._cond.notify_all()
            elif method == "terminal.interrupt":
                if term_opt.state != "live":
                    self._reply_ok(req_id, {"key": "esc", "outcome": "exited"})
                    return
                if term_opt.status_word == "working":
                    term_opt.status_word = "idle"
                    term_opt.turn += 1
                    self._broadcast_locked(term_opt, "turn", {"turn": term_opt.turn})
                    self._broadcast_locked(term_opt, "status", {"state": "idle"})
                    self._cond.notify_all()
                self._reply_ok(req_id, {"key": "esc", "outcome": "stopped"})
            elif method == "terminal.kill":
                if term_opt.state == "live":
                    term_opt.state = "finished"
                    term_opt.status_word = None
                    term_opt.exit_code = 0
                    term_opt.reason = "killed"
                    self._broadcast_locked(
                        term_opt,
                        "finished",
                        {"exit_code": 0, "reason": "killed", "signal": None},
                    )
                    self._cond.notify_all()
                self._reply_ok(req_id, term_opt.to_hc_dict())
            elif method == "terminal.rm":
                term_opt.removed = True
                self._broadcast_locked(term_opt, "removed", {})
                self._cond.notify_all()
                self._reply_ok(req_id, {"removed": tid})
            else:
                self._reply_err(req_id, "invalid_params", f"unknown method {method}")

    def _handle_wait(self, req_id: int, params: dict[str, Any]) -> None:
        tid = str(params.get("terminal", ""))
        timeout = float(params.get("timeout", 5.0))
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                term = self._terminals.get(tid)
                if term is None or term.removed:
                    self._reply_err(req_id, "not_found", f'no terminal "{tid}"')
                    return
                if term.state != "live" or term.status_word != "working":
                    self._reply_ok(
                        req_id,
                        {"ended": True, "reason": "status", "status": term.status_word},
                    )
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._reply_ok(
                        req_id,
                        {"ended": False, "reason": "timeout", "status": term.status_word},
                    )
                    return
                self._cond.wait(timeout=remaining)

    def close(self) -> None:
        self._client_transport.close()
        for s in (self._server_in, self._server_out):
            with contextlib.suppress(OSError):
                s.close()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)


__all__ = ["MockHcFramedServer", "PipeHcTransport"]
