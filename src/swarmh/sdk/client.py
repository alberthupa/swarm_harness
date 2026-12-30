"""Thin client for the swarmhd control socket (arch §14): commands, queries, subscriptions.

Every client (CLI, cockpit TUI, operator agent, agent tool) talks to swarmhd only through this
module. It holds no authoritative state: the daemon derives the actor from the token given to
`hello`, validates and authorizes every command on the bus, and owns the event log.
"""

from __future__ import annotations

import contextlib
import itertools
import queue
import socket
import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from swarmh.sdk.wire import (
    EVENT_NOTIFICATION,
    INTERNAL_ERROR,
    FrameDecoder,
    RpcError,
    WireError,
    encode_message,
    request,
)
from swarmh.sdk.ws_transport import WebSocketTransport


class ByteTransport(Protocol):
    """A connected, ordered byte stream (Unix socket, named pipe, in-process pair)."""

    def sendall(self, data: bytes) -> None: ...

    def recv(self, bufsize: int) -> bytes: ...

    def close(self) -> None: ...


class ConnectionClosedError(RpcError):
    def __init__(self, reason: str = "connection closed") -> None:
        super().__init__(INTERNAL_ERROR, reason)


@dataclass
class Subscription:
    """A live event stream for one run. `events` yields event dicts in strict `seq` order."""

    subscription_id: str
    run_id: str
    snapshot: Mapping[str, Any] | None
    snapshot_seq: int | None
    events: queue.Queue[dict[str, Any]] = field(default_factory=queue.Queue)

    def drain(self) -> list[dict[str, Any]]:
        """Return every event received so far without blocking."""
        out: list[dict[str, Any]] = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def next(self, timeout: float = 5.0) -> dict[str, Any]:
        return self.events.get(timeout=timeout)


def new_command_ids() -> tuple[str, str]:
    token = uuid.uuid4().hex[:20]
    return f"env_{token}", f"cmd_{token}"


class SwarmClient:
    """JSON-RPC client over one connection; a reader thread demultiplexes replies and pushes."""

    def __init__(self, transport: ByteTransport, *, timeout: float = 30.0) -> None:
        self._transport = transport
        self._timeout = timeout
        self._ids = itertools.count(1)
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._sub_queues: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._closed: str | None = None
        self.actor: dict[str, Any] | None = None
        self._reader = threading.Thread(target=self._read_loop, name="swarm-client", daemon=True)
        self._reader.start()

    # -- connection -------------------------------------------------------------------------

    @classmethod
    def connect_unix(
        cls, path: str, *, token: str | None = None, timeout: float = 30.0
    ) -> SwarmClient:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(path)
        client = cls(sock, timeout=timeout)
        if token is not None:
            client.hello(token)
        return client

    @classmethod
    def connect_websocket(
        cls,
        url: str,
        *,
        token: str | None = None,
        origin: str | None = None,
        timeout: float = 30.0,
    ) -> SwarmClient:
        """Connect over the loopback web endpoint (M11-T1): same messages, other transport."""
        client = cls(WebSocketTransport.connect(url, origin=origin), timeout=timeout)
        if token is not None:
            client.hello(token)
        return client

    @property
    def closed(self) -> str | None:
        """Why the connection is gone, or `None` while it is up."""
        with self._lock:
            return self._closed

    def close(self) -> None:
        self._fail_all("client closed")
        with contextlib.suppress(OSError):
            self._transport.close()

    def __enter__(self) -> SwarmClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _read_loop(self) -> None:
        decoder = FrameDecoder()
        try:
            while True:
                chunk = self._transport.recv(65536)
                if not chunk:
                    break
                for message in decoder.feed(chunk):
                    self._route(message)
        except (OSError, WireError) as exc:
            self._fail_all(f"connection lost: {exc}")
            return
        self._fail_all("connection closed by swarmhd")

    def _route(self, message: dict[str, Any]) -> None:
        if "id" in message and message.get("id") is not None and "method" not in message:
            with self._lock:
                waiter = self._pending.pop(int(message["id"]), None)
            if waiter is not None:
                waiter.put(message)
            return
        if message.get("method") == EVENT_NOTIFICATION:
            params = message.get("params", {})
            self._sub_queue(str(params.get("subscription_id"))).put(dict(params["event"]))

    def _sub_queue(self, sub_id: str) -> queue.Queue[dict[str, Any]]:
        with self._lock:
            q = self._sub_queues.get(sub_id)
            if q is None:
                q = queue.Queue()
                self._sub_queues[sub_id] = q
            return q

    def _fail_all(self, reason: str) -> None:
        with self._lock:
            if self._closed is None:
                self._closed = reason
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            waiter.put({"error": {"code": INTERNAL_ERROR, "message": reason}})

    # -- raw calls ----------------------------------------------------------------------------

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        msg_id = next(self._ids)
        waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._lock:
            if self._closed is not None:
                raise ConnectionClosedError(self._closed)
            self._pending[msg_id] = waiter
        frame = encode_message(request(msg_id, method, dict(params or {})))
        try:
            with self._write_lock:
                self._transport.sendall(frame)
        except OSError as exc:
            with self._lock:
                self._pending.pop(msg_id, None)
            raise ConnectionClosedError(str(exc)) from exc
        effective_timeout = self._timeout if timeout is None else float(timeout)
        try:
            reply = waiter.get(timeout=effective_timeout)
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(msg_id, None)
            raise RpcError(INTERNAL_ERROR, f"timeout waiting for '{method}'") from exc
        if "error" in reply:
            err = reply["error"]
            raise RpcError(int(err["code"]), str(err["message"]), err.get("data"))
        return reply.get("result")

    # -- protocol helpers ----------------------------------------------------------------------

    def hello(self, token: str) -> dict[str, Any]:
        result = dict(self.call("session.hello", {"token": token}))
        self.actor = dict(result["actor"])
        return result

    def describe_registry(self) -> dict[str, Any]:
        return dict(self.call("registry.describe"))

    def envelope(
        self,
        run_id: str,
        primitive: str,
        params: Mapping[str, Any] | None = None,
        *,
        mode: str = "command",
        command_id: str | None = None,
        expected_revision: Mapping[str, int] | None = None,
        cause: str | None = None,
        idempotency_key: str | None = None,
        justification: str | None = None,
    ) -> dict[str, Any]:
        """Build an envelope body. The actor is never sent: swarmhd derives it from the token."""
        env_id, cmd_id = new_command_ids()
        body: dict[str, Any] = {
            "envelope_id": env_id,
            "command_id": command_id or cmd_id,
            "run_id": run_id,
            "mode": mode,
            "primitive": primitive,
            "params": dict(params or {}),
        }
        if expected_revision is not None:
            body["expected_revision"] = dict(expected_revision)
        if cause is not None:
            body["cause"] = cause
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        if justification is not None:
            body["justification"] = justification
        return body

    def submit(
        self,
        run_id: str,
        primitive: str,
        params: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Send one primitive through the command bus; returns the bus reply."""
        return self.submit_envelope(self.envelope(run_id, primitive, params, **kwargs))

    def submit_envelope(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self.call("command.submit", {"envelope": dict(envelope)}))

    def validate(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Dry-run parse + schema validation against the registry (no authorization, no state)."""
        return dict(self.call("command.validate", {"envelope": dict(envelope)}))

    def runs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.call("runs.list")["runs"]]

    def plan_start(self, **params: Any) -> dict[str, Any]:
        """The launch `swarmh start` would submit for these settings (resolved by swarmhd)."""
        return dict(self.call("run.plan", params))

    def probe_agents(
        self,
        *,
        agents: Sequence[Mapping[str, Any]] | None = None,
        run_id: str | None = None,
        working_dir: str | None = None,
        live: bool = True,
        timeout_s: float = 30.0,
        degraded_latency_ms: int | None = None,
    ) -> dict[str, Any]:
        """Non-blocking pre-run responsiveness & quota probe for agent pairings."""
        params: dict[str, Any] = {"live": bool(live), "timeout_s": float(timeout_s)}
        if agents is not None:
            params["agents"] = [dict(a) for a in agents]
        if run_id is not None:
            params["run_id"] = run_id
        if working_dir is not None:
            params["working_dir"] = working_dir
        if degraded_latency_ms is not None:
            params["degraded_latency_ms"] = int(degraded_latency_ms)
        call_timeout = max(self._timeout, float(timeout_s) + 15.0)
        return dict(self.call("agents.probe", params, timeout=call_timeout))

    def telemetry_status(self) -> dict[str, Any]:
        """Current Neon telemetry sync status (read-only, secrets never returned)."""
        return dict(self.call("telemetry.status"))

    def telemetry_configure(self, **params: Any) -> dict[str, Any]:
        """Update Neon telemetry sync settings (user-only)."""
        return dict(self.call("telemetry.configure", params))

    def telemetry_flush(self) -> dict[str, Any]:
        """Synchronously flush pending traces and ledger summaries to Neon (user-only)."""
        return dict(self.call("telemetry.flush"))

    def intake_advise(self, **params: Any) -> dict[str, Any]:
        """Read-only RSI intake advice for a run or aim."""
        return dict(self.call("intake.advise", params))

    def rsi_portfolio(self) -> dict[str, Any]:
        """Read-only 3-tier Meta-Verifier portfolio (holdouts redacted for non-user actors)."""
        return dict(self.call("rsi.portfolio"))

    def rsi_failure_clusters(self, **params: Any) -> dict[str, Any]:
        """Aggregated failure/stall/high-cost clusters with phase marginals (holdouts redacted)."""
        return dict(self.call("rsi.failure_clusters", params))

    def rsi_memory_lookup(self, **params: Any) -> dict[str, Any]:
        """Promoted winners + rejected/rolled-back negative memory (holdouts redacted)."""
        return dict(self.call("rsi.memory_lookup", params))

    def rsi_validate_genome(self, **params: Any) -> dict[str, Any]:
        """Dry-run schema, compatibility, AST purity, and hash deduplication on a genome."""
        return dict(self.call("rsi.validate_genome", params))

    def rsi_status(self, **params: Any) -> dict[str, Any]:
        """High-level RSI lifecycle status and active genomes per category."""
        return dict(self.call("rsi.status", params))

    def rsi_genomes(self, **params: Any) -> dict[str, Any]:
        """List registered RSI genomes (optionally filtered by category or stage)."""
        return dict(self.call("rsi.genomes", params))

    def rsi_verdicts(self, **params: Any) -> dict[str, Any]:
        """List RSI meta-verifier verdicts (holdouts redacted for non-user actors)."""
        return dict(self.call("rsi.verdicts", params))

    def rsi_frontier(self, **params: Any) -> dict[str, Any]:
        """5D Pareto frontier, active defaults/canaries, and negative memory view."""
        return dict(self.call("rsi.frontier", params))

    def rsi_rollback(self, genome_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """Roll back a promoted default genome and restore the previous clean default."""
        params: dict[str, Any] = {"genome_id": genome_id}
        if reason is not None:
            params["reason"] = reason
        return dict(self.call("rsi.rollback", params))

    def front_ensure(self, **params: Any) -> dict[str, Any]:
        """Ensure the hc-hosted Front Agent session is running (user-only)."""
        return dict(self.call("front.ensure", params))

    def front_status(self) -> dict[str, Any]:
        """Current Front Agent session status and transcript (read-only)."""
        return dict(self.call("front.status"))

    def front_send(
        self,
        text: str,
        *,
        run_id: str | None = None,
        force: bool = False,
        wait_until_idle: bool = False,
    ) -> dict[str, Any]:
        """Send a user message to the Front Agent session (user-only)."""
        params: dict[str, Any] = {"text": text}
        if run_id is not None:
            params["run_id"] = run_id
        if force:
            params["force"] = True
        if wait_until_idle:
            params["wait_until_idle"] = True
        return dict(self.call("front.send", params))

    def front_keys(self, keys: Sequence[str]) -> dict[str, Any]:
        """Send raw terminal keys (e.g. 'enter', 'esc', 'up', 'ctrl+c') to Front Agent."""
        return dict(self.call("front.keys", {"keys": list(keys)}))

    def front_interrupt(self) -> dict[str, Any]:
        """Send an interrupt signal to the Front Agent terminal session (user-only)."""
        return dict(self.call("front.interrupt"))

    def front_read(self, *, lines: int = 120) -> dict[str, Any]:
        """Read recent terminal output and messages from the Front Agent (read-only)."""
        return dict(self.call("front.read", {"lines": lines}))

    def front_stop(self) -> dict[str, Any]:
        """Stop the Front Agent session and clean up its isolated surface (user-only)."""
        return dict(self.call("front.stop"))

    def snapshot(self, run_id: str) -> dict[str, Any]:
        return dict(self.call("run.snapshot", {"run_id": run_id}))

    def replay(self, run_id: str, *, at_seq: int | None = None) -> dict[str, Any]:
        """The run's projections as of `at_seq` (default latest), folded from the log."""
        params: dict[str, Any] = {"run_id": run_id}
        if at_seq is not None:
            params["at_seq"] = at_seq
        return dict(self.call("run.replay", params))

    def timeline(self, run_id: str, *, landmarks_only: bool = True) -> list[dict[str, Any]]:
        result = self.call("run.timeline", {"run_id": run_id, "landmarks_only": landmarks_only})
        return [dict(m) for m in result["markers"]]

    def read_events(self, run_id: str, *, after_seq: int = 0, limit: int = 1000) -> list[Any]:
        result = self.call(
            "events.read", {"run_id": run_id, "after_seq": after_seq, "limit": limit}
        )
        return list(result["events"])

    def subscribe(self, run_id: str, *, after_seq: int | None = None) -> Subscription:
        """Attach to a run's event stream.

        Fresh attach (`after_seq=None`): returns a snapshot and `snapshot_seq`; the stream then
        carries every event with `seq > snapshot_seq`. Reconnect (`after_seq=N`): no snapshot;
        the stream replays the exact missed events `seq > N` from the log, then continues live.
        """
        params: dict[str, Any] = {"run_id": run_id}
        if after_seq is not None:
            params["after_seq"] = after_seq
        result = dict(self.call("events.subscribe", params))
        sub_id = str(result["subscription_id"])
        return Subscription(
            subscription_id=sub_id,
            run_id=run_id,
            snapshot=result.get("snapshot"),
            snapshot_seq=result.get("snapshot_seq"),
            events=self._sub_queue(sub_id),
        )

    def unsubscribe(self, subscription: Subscription | str) -> None:
        sub_id = (
            subscription.subscription_id if isinstance(subscription, Subscription) else subscription
        )
        self.call("events.unsubscribe", {"subscription_id": sub_id})


__all__ = [
    "ByteTransport",
    "ConnectionClosedError",
    "Subscription",
    "SwarmClient",
    "new_command_ids",
]
