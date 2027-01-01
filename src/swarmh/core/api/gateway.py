"""Control API gateway: JSON-RPC methods over the command bus and the event log (M8-T1, arch §14).

Transport independent: a transport (Unix socket server, WebSocket later, in-process test pipe)
calls `ControlGateway.connect(send)` per client connection and feeds it decoded JSON-RPC
messages; the connection writes replies and pushed events through `send`.

Methods (all bodies are plain JSON; see `docs/architecture/control-api.md`):

| Method | Purpose |
| --- | --- |
| `session.hello {token}` | authenticate; binds the connection's actor (never sent by clients) |
| `registry.describe` | the primitive registry (one source for every surface) |
| `command.validate {envelope}` | dry-run parse + schema validation (operator preview) |
| `command.submit {envelope}` | dispatch through the command bus; returns the bus reply |
| `runs.list` / `run.snapshot {run_id}` | queries over projections |
| `events.read {run_id, after_seq, limit}` | page through the log (run browser / replay) |
| `events.subscribe {run_id, after_seq?}` | attach or reconnect to a run's event stream |
| `events.unsubscribe {subscription_id}` | detach |
| `initialize` / `tools/list` / `tools/call` | MCP mapping of the same registry (see `mcp.py`) |
| `daemon.shutdown` | user only: stop the local swarmhd |

Stream contract (arch §14 "Reconnect"): a fresh attach returns `snapshot` + `snapshot_seq` and
then pushes every event with `seq > snapshot_seq`; a reconnect with `after_seq = N` pushes the
exact missed events `seq > N` from the log and continues live. Delivery is per-subscription
cursor based (each push reads the log after the last sent seq), so it is gap-free and in
strict `seq` order even when bus notifications interleave.

The gateway has no write path of its own: commands go to `CommandBus.dispatch`, which is where
validation, authority, and the event log live.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import enum
import itertools
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from swarmh.core.api.mcp import McpMapping
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandReply,
    Envelope,
    EnvelopeValidationError,
    Event,
    PrimitiveMode,
    RunId,
    SwarmDomainError,
)
from swarmh.core.kernel import (
    CommandBus,
    ReplayScrubber,
    internal_command_ids,
    parse_and_validate_envelope,
)
from swarmh.sdk.wire import (
    EVENT_NOTIFICATION,
    INTERNAL_ERROR,
    INVALID_ENVELOPE,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PROTOCOL_VERSION,
    UNAUTHENTICATED,
    UNKNOWN_SUBSCRIPTION,
    error_response,
    notification,
    result_response,
)

Send = Callable[[dict[str, Any]], None]

_UNAUTHENTICATED_METHODS = frozenset({"session.hello", "registry.describe", "initialize"})


class ExtensionMethod:
    """A read/derived-data method the composition root adds to the wire (e.g. `ledger.*`).

    Extensions never reach the bus write path: they serve derived stores such as the run
    ledger (ADR 0020). `user_only` methods (exports, rebuilds) are refused for other actors.
    `non_blocking=True` methods execute outside `ControlGateway._runtime_lock` and on a
    bounded async worker pool so long read-only probes never stall concurrent RPCs on the
    same or other connections.
    A `ValueError`/`KeyError` from the handler becomes `INVALID_PARAMS`.
    """

    __slots__ = ("handler", "non_blocking", "pass_actor", "user_only")

    def __init__(
        self,
        handler: Callable[..., Any],
        *,
        user_only: bool = False,
        pass_actor: bool = False,
        non_blocking: bool = False,
    ) -> None:
        self.handler = handler
        self.user_only = user_only
        self.pass_actor = pass_actor
        self.non_blocking = non_blocking


_DEFAULT_READ_LIMIT = 1000
_MAX_SCRUBBERS = 8  # runs whose folded replay checkpoints stay cached


class _MethodError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def to_jsonable(value: Any) -> Any:
    """Deep-convert domain values (mapping proxies, tuples, enums, records) to plain JSON."""
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [to_jsonable(v) for v in value]
        return sorted(items, key=str) if isinstance(value, (set, frozenset)) else items
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_jsonable(to_dict())
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def reply_to_dict(reply: CommandReply) -> dict[str, Any]:
    return {
        "command_id": str(reply.command_id),
        "envelope_id": str(reply.envelope_id),
        "run_id": str(reply.run_id),
        "status": reply.status.value,
        "event_ids": [str(e) for e in reply.event_ids],
        "events": [ev.to_dict() for ev in reply.events],
        "reason": reply.reason,
        "error_code": reply.error_code,
        "replayed": reply.replayed,
        "result": to_jsonable(reply.result),
    }


class _Subscription:
    def __init__(self, sub_id: str, run_id: RunId, conn: GatewayConnection, after: int) -> None:
        self.sub_id = sub_id
        self.run_id = run_id
        self.conn = conn
        self.last_sent = after
        self.active = False
        self.lock = threading.Lock()

    def pump(self, bus: CommandBus) -> None:
        with self.lock:
            if not self.active:
                return
            for ev in bus.event_log.events(self.run_id, after_seq=self.last_sent):
                self.conn.push(
                    notification(
                        EVENT_NOTIFICATION,
                        {"subscription_id": self.sub_id, "event": ev.to_dict()},
                    )
                )
                self.last_sent = ev.seq


class GatewayConnection:
    """One client connection: its authenticated actor and its subscriptions."""

    def __init__(self, gateway: ControlGateway, send: Send) -> None:
        self._gateway = gateway
        self._send = send
        self._send_lock = threading.Lock()
        self.actor: Actor | None = None
        self.subscriptions: dict[str, _Subscription] = {}
        self.closed = False

    def push(self, message: dict[str, Any]) -> None:
        if self.closed:
            return
        with self._send_lock:
            self._send(message)

    def handle(self, message: Mapping[str, Any]) -> None:
        """Handle one decoded JSON-RPC message; replies (if any) go out through `send`."""
        msg_id = message.get("id")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            self.push(error_response(msg_id, INVALID_REQUEST, "not a JSON-RPC 2.0 request"))
            return
        params = message.get("params") or {}
        if not isinstance(params, Mapping):
            self.push(error_response(msg_id, INVALID_PARAMS, "params must be an object"))
            return
        async_ext = self._gateway.non_blocking_extension(method)
        if async_ext is not None:
            self._handle_non_blocking(msg_id, method, async_ext, dict(params))
            return
        try:
            result, after = self._gateway.call(self, method, params)
        except _MethodError as exc:
            if msg_id is not None:
                self.push(error_response(msg_id, exc.code, exc.message, exc.data))
            return
        except Exception as exc:  # a bug must not kill the connection
            if msg_id is not None:
                self.push(error_response(msg_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"))
            return
        if msg_id is not None:
            self.push(result_response(msg_id, result))
        if after is not None:
            after()

    def _handle_non_blocking(
        self,
        msg_id: Any,
        method: str,
        ext: ExtensionMethod,
        params: dict[str, Any],
    ) -> None:
        actor = self.actor
        if actor is None:
            if msg_id is not None:
                self.push(
                    error_response(msg_id, UNAUTHENTICATED, "call session.hello with a token first")
                )
            return
        if ext.user_only and actor.kind is not ActorKind.USER:
            if msg_id is not None:
                self.push(
                    error_response(msg_id, UNAUTHENTICATED, f"only the user may call '{method}'")
                )
            return

        def _worker() -> None:
            try:
                result = self._gateway.invoke_non_blocking_extension(
                    self, method, ext, params, actor=actor
                )
            except _MethodError as exc:
                if msg_id is not None:
                    self.push(error_response(msg_id, exc.code, exc.message, exc.data))
                return
            except Exception as exc:  # a bug must not kill the connection
                if msg_id is not None:
                    self.push(
                        error_response(msg_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
                    )
                return
            if msg_id is not None:
                self.push(result_response(msg_id, result))

        try:
            self._gateway.submit_non_blocking(_worker)
        except RuntimeError:
            if msg_id is not None:
                self.push(error_response(msg_id, INTERNAL_ERROR, "gateway is shutting down"))

    def close(self) -> None:
        self.closed = True
        self._gateway.drop_connection(self)


class ControlGateway:
    """Registry-driven JSON-RPC surface of one swarmhd: commands, queries, subscriptions."""

    def __init__(
        self,
        bus: CommandBus,
        *,
        principals: Mapping[str, Actor],
        runtime_lock: threading.RLock | None = None,
        on_shutdown: Callable[[], None] | None = None,
        on_activity: Callable[[], None] | None = None,
        extensions: Mapping[str, ExtensionMethod] | None = None,
    ) -> None:
        self._bus = bus
        self._extensions = dict(extensions or {})
        self._principals = dict(principals)
        # The in-process runtime (bus subscribers, scheduler) is single-writer: every method runs
        # under this lock, which the daemon's timer loop also holds while it ticks.
        self._runtime_lock = runtime_lock if runtime_lock is not None else threading.RLock()
        self._on_shutdown = on_shutdown
        self._on_activity = on_activity
        self._lock = threading.Lock()
        self._last_activity_monotonic = time.monotonic()
        self._sub_ids = itertools.count(1)
        self._tool_meter_seq = itertools.count(1)
        self._subs_by_run: dict[RunId, dict[str, _Subscription]] = {}
        self._connections: set[GatewayConnection] = set()
        self._unsubscribe_bus = bus.subscribe(self._on_event)
        self._mcp = McpMapping(bus.registry)
        self._scrubbers: dict[RunId, ReplayScrubber] = {}
        self._async_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="swarmhd-ext"
        )

    @property
    def bus(self) -> CommandBus:
        return self._bus

    @property
    def runtime_lock(self) -> threading.RLock:
        return self._runtime_lock

    def register_principal(self, token: str, actor: Actor) -> None:
        """Bind a new authentication token to an Actor (e.g. for spawned swarm agents)."""
        with self._lock:
            self._principals[token] = actor

    def close(self) -> None:
        self._unsubscribe_bus()
        self._async_pool.shutdown(wait=False, cancel_futures=True)

    def non_blocking_extension(self, method: str) -> ExtensionMethod | None:
        ext = self._extensions.get(method)
        return ext if ext is not None and ext.non_blocking else None

    def submit_non_blocking(self, fn: Callable[[], None]) -> None:
        self._async_pool.submit(fn)

    def invoke_non_blocking_extension(
        self,
        conn: GatewayConnection,
        method: str,
        ext: ExtensionMethod,
        params: Mapping[str, Any],
        *,
        actor: Actor | None = None,
    ) -> Any:
        self._touch_activity()
        effective_actor = actor if actor is not None else conn.actor
        if effective_actor is None:
            raise _MethodError(UNAUTHENTICATED, "call session.hello with a token first")
        if ext.user_only and effective_actor.kind is not ActorKind.USER:
            raise _MethodError(UNAUTHENTICATED, f"only the user may call '{method}'")
        try:
            raw = ext.handler(params, effective_actor) if ext.pass_actor else ext.handler(params)
            return to_jsonable(raw)
        except (ValueError, KeyError, TypeError) as exc:
            raise _MethodError(INVALID_PARAMS, str(exc), {"error": type(exc).__name__}) from exc

    def _touch_activity(self, *, notify: bool = False) -> None:
        with self._lock:
            self._last_activity_monotonic = time.monotonic()
        if notify and self._on_activity is not None:
            self._on_activity()

    def active_connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    def last_activity_monotonic(self) -> float:
        with self._lock:
            return self._last_activity_monotonic

    def connect(self, send: Send) -> GatewayConnection:
        conn = GatewayConnection(self, send)
        with self._lock:
            self._connections.add(conn)
            self._last_activity_monotonic = time.monotonic()
        return conn

    def drop_connection(self, conn: GatewayConnection) -> None:
        with self._lock:
            self._connections.discard(conn)
            self._last_activity_monotonic = time.monotonic()
            for sub in conn.subscriptions.values():
                self._subs_by_run.get(sub.run_id, {}).pop(sub.sub_id, None)
            conn.subscriptions.clear()
        if self._on_activity is not None:
            self._on_activity()

    def _on_event(self, event: Event) -> None:
        with self._lock:
            subs = tuple(self._subs_by_run.get(event.run_id, {}).values())
        for sub in subs:
            sub.pump(self._bus)

    # -- dispatch ----------------------------------------------------------------------------

    def call(
        self, conn: GatewayConnection, method: str, params: Mapping[str, Any]
    ) -> tuple[Any, Callable[[], None] | None]:
        """Run one method; returns (result, optional post-reply action)."""
        self._touch_activity()
        ext = self.non_blocking_extension(method)
        if ext is not None:
            return self.invoke_non_blocking_extension(conn, method, ext, params), None
        with self._runtime_lock:
            return self._call_locked(conn, method, params)

    def _call_locked(
        self, conn: GatewayConnection, method: str, params: Mapping[str, Any]
    ) -> tuple[Any, Callable[[], None] | None]:
        if conn.actor is None and method not in _UNAUTHENTICATED_METHODS:
            raise _MethodError(UNAUTHENTICATED, "call session.hello with a token first")
        if method == "session.hello":
            return self._hello(conn, params), None
        if method == "registry.describe":
            return self._bus.registry.export_schema(), None
        if method == "command.validate":
            return self._validate(conn, params), None
        if method == "command.submit":
            return self.submit(conn, _require_mapping(params, "envelope")), None
        if method == "runs.list":
            return {"runs": self._runs(actor=conn.actor)}, None
        if method == "run.snapshot":
            rid = _run_id(params)
            self._guard_quarantined(rid, conn.actor)
            return self._snapshot(rid), None
        if method == "events.read":
            rid = _run_id(params)
            self._guard_quarantined(rid, conn.actor)
            return self._read(params), None
        if method == "run.replay":
            rid = _run_id(params)
            self._guard_quarantined(rid, conn.actor)
            return self._replay(params), None
        if method == "run.timeline":
            rid = _run_id(params)
            self._guard_quarantined(rid, conn.actor)
            return self._timeline(params), None
        if method == "events.subscribe":
            rid = _run_id(params)
            self._guard_quarantined(rid, conn.actor)
            return self._subscribe(conn, params)
        if method == "events.unsubscribe":
            return self._unsubscribe(conn, params), None
        if method == "daemon.shutdown":
            # Stop only after the reply is queued, so the caller learns it was accepted.
            return self._shutdown(conn), self._on_shutdown
        if method in {"initialize", "tools/list", "tools/call"}:
            return self._mcp.call(self, conn, method, params), None
        ext = self._extensions.get(method)
        if ext is not None:
            return self._extension(conn, method, ext, params), None
        raise _MethodError(METHOD_NOT_FOUND, f"unknown method '{method}'")

    def record_agent_tool_call(self, run_id: RunId, agent_id: str) -> None:
        """Record one MCP tool call for a swarm agent via the internal `agent.usage` signal.

        Best-effort: metering never fails or blocks the underlying tool call.
        """
        if not agent_id:
            return
        with contextlib.suppress(Exception):
            self._bus.ensure_hydrated(run_id)
            if self._bus.event_log.last_seq(run_id) == 0:
                return
            status = self._bus.state_store.projections(run_id).run_state.status
            if status in {"terminated", "completed"}:
                return
            seq = next(self._tool_meter_seq)
            env_id, cmd_id = internal_command_ids(self._bus, run_id, "mcp_tool", seq)
            self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=run_id,
                    actor=Actor(kind=ActorKind.SERVICE, id="usage_meter"),
                    mode=PrimitiveMode.COMMAND,
                    primitive="agent.usage",
                    params={
                        "agent_id": agent_id,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_usd": 0.0,
                        "tool_calls": 1,
                        "turns": 0,
                    },
                )
            )

    def _extension(
        self,
        conn: GatewayConnection,
        method: str,
        ext: ExtensionMethod,
        params: Mapping[str, Any],
    ) -> Any:
        if ext.user_only and (conn.actor is None or conn.actor.kind is not ActorKind.USER):
            raise _MethodError(UNAUTHENTICATED, f"only the user may call '{method}'")
        try:
            raw = ext.handler(params, conn.actor) if ext.pass_actor else ext.handler(params)
            result = to_jsonable(raw)
        except (ValueError, KeyError, TypeError) as exc:
            raise _MethodError(INVALID_PARAMS, str(exc), {"error": type(exc).__name__}) from exc
        if (
            method == "agent.brief"
            and bool(params.get("metered", False))
            and conn.actor is not None
            and conn.actor.kind is ActorKind.SWARM_AGENT
            and params.get("run_id")
        ):
            self.record_agent_tool_call(RunId(str(params["run_id"])), conn.actor.id)
        return result

    def _hello(self, conn: GatewayConnection, params: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            actor = self._principals.get(str(params.get("token", "")))
        if actor is None:
            raise _MethodError(UNAUTHENTICATED, "unknown token")
        conn.actor = actor
        return {
            "actor": actor.to_dict(),
            "protocol_version": PROTOCOL_VERSION,
            "registry_version": self._bus.registry.version,
        }

    def _bound_envelope(self, conn: GatewayConnection, raw: Mapping[str, Any]) -> dict[str, Any]:
        """The client's envelope with the actor set from the authenticated session (§8.1)."""
        if conn.actor is None:
            raise _MethodError(UNAUTHENTICATED, "not authenticated")
        body = {k: v for k, v in raw.items() if k != "actor"}
        body.setdefault("mode", "command")
        body["actor"] = conn.actor.to_dict()
        return body

    def _validate(self, conn: GatewayConnection, params: Mapping[str, Any]) -> dict[str, Any]:
        body = self._bound_envelope(conn, _require_mapping(params, "envelope"))
        try:
            envelope, spec = parse_and_validate_envelope(body, self._bus.registry)
        except (EnvelopeValidationError, KeyError, ValueError, TypeError) as exc:
            return {"valid": False, "error": type(exc).__name__, "message": str(exc)}
        return {
            "valid": True,
            "envelope": envelope.to_dict(),
            "primitive": spec.to_schema_dict(),
        }

    def submit(self, conn: GatewayConnection, raw: Mapping[str, Any]) -> dict[str, Any]:
        body = self._bound_envelope(conn, raw)
        try:
            reply = self._bus.dispatch(body)
        except (EnvelopeValidationError, KeyError, ValueError, TypeError) as exc:
            raise _MethodError(INVALID_ENVELOPE, str(exc), {"error": type(exc).__name__}) from exc
        except SwarmDomainError as exc:
            raise _MethodError(INTERNAL_ERROR, str(exc), {"error": type(exc).__name__}) from exc
        return reply_to_dict(reply)

    def _is_quarantined_run(self, run_id: RunId) -> bool:
        self._bus.ensure_hydrated(run_id)
        for ev in self._bus.event_log.events(run_id):
            if ev.type == "run.created":
                raw_meta = ev.payload.get("metadata")
                if isinstance(raw_meta, Mapping) and bool(raw_meta.get("quarantined", False)):
                    return True
                return str(run_id).startswith("holdout_")
        return str(run_id).startswith("holdout_")

    def _guard_quarantined(self, run_id: RunId, actor: Actor | None) -> None:
        if (
            actor is not None
            and actor.kind in {ActorKind.SWARM_AGENT, ActorKind.OPERATOR}
            and self._is_quarantined_run(run_id)
        ):
            raise _MethodError(
                UNAUTHENTICATED,
                "quarantined holdout run details are redacted for non-user actors",
            )

    def _runs(self, *, actor: Actor | None = None) -> list[dict[str, Any]]:
        hide_quarantined = actor is not None and actor.kind in {
            ActorKind.SWARM_AGENT,
            ActorKind.OPERATOR,
        }
        out: list[dict[str, Any]] = []
        for run_id in sorted(self._bus.event_log.run_ids()):
            if hide_quarantined and self._is_quarantined_run(run_id):
                continue
            rs = self._bus.state_store.projections(run_id).run_state
            out.append(
                {
                    "run_id": str(run_id),
                    "status": rs.status,
                    "aim": rs.aim,
                    "working_dir": rs.working_dir,
                    "approval_mode": rs.approval_mode.value,
                    "last_seq": self._bus.event_log.last_seq(run_id),
                    "pending_approvals": len(rs.pending_approvals),
                }
            )
        return out

    def _snapshot(self, run_id: RunId) -> dict[str, Any]:
        self._bus.ensure_hydrated(run_id)
        proj = self._bus.state_store.projections(run_id)
        return {
            "run_id": str(run_id),
            "snapshot_seq": proj.at_seq,
            "projections": to_jsonable(proj.as_projection_map()),
        }

    def _scrubber(self, run_id: RunId) -> ReplayScrubber:
        """A cached scrubber over the run's log, rebuilt once the log has grown."""
        self._bus.ensure_hydrated(run_id)
        last = self._bus.event_log.last_seq(run_id)
        if last == 0:
            raise _MethodError(INVALID_PARAMS, f"run '{run_id}' has no events")
        cached = self._scrubbers.get(run_id)
        if cached is None or cached.last_seq != last:
            cached = ReplayScrubber(run_id, self._bus.event_log.events(run_id))
            self._scrubbers.pop(run_id, None)
            self._scrubbers[run_id] = cached
            while len(self._scrubbers) > _MAX_SCRUBBERS:
                self._scrubbers.pop(next(iter(self._scrubbers)))
        return cached

    def _replay(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """The run as it stood at `at_seq` (arch §13.4 (1)): a pure fold of the log."""
        run_id = _run_id(params)
        scrubber = self._scrubber(run_id)
        at_seq = _int(params, "at_seq", scrubber.last_seq)
        try:
            frame = scrubber.frame(at_seq)
        except ValueError as exc:
            raise _MethodError(INVALID_PARAMS, str(exc)) from exc
        return {
            "run_id": str(run_id),
            "at_seq": frame.at_seq,
            "last_seq": frame.last_seq,
            "event": frame.event.to_dict() if frame.event is not None else None,
            "changed": list(frame.changed),
            "projections": to_jsonable(frame.projections.as_projection_map()),
        }

    def _timeline(self, params: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _run_id(params)
        scrubber = self._scrubber(run_id)
        landmarks = params.get("landmarks_only", True)
        if not isinstance(landmarks, bool):
            raise _MethodError(INVALID_PARAMS, "'landmarks_only' must be a boolean")
        return {
            "run_id": str(run_id),
            "last_seq": scrubber.last_seq,
            "markers": list(scrubber.timeline(landmarks_only=landmarks)),
        }

    def _read(self, params: Mapping[str, Any]) -> dict[str, Any]:
        run_id = _run_id(params)
        after = _int(params, "after_seq", 0)
        limit = max(1, min(_int(params, "limit", _DEFAULT_READ_LIMIT), _DEFAULT_READ_LIMIT))
        self._bus.ensure_hydrated(run_id)
        events = self._bus.event_log.events(run_id, after_seq=after)[:limit]
        return {
            "run_id": str(run_id),
            "events": [ev.to_dict() for ev in events],
            "last_seq": self._bus.event_log.last_seq(run_id),
        }

    def _subscribe(
        self, conn: GatewayConnection, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], Callable[[], None]]:
        run_id = _run_id(params)
        self._bus.ensure_hydrated(run_id)
        result: dict[str, Any]
        if params.get("after_seq") is None:
            snap = self._snapshot(run_id)
            after = int(snap["snapshot_seq"])
            result = {"snapshot": snap["projections"], "snapshot_seq": after}
        else:
            after = _int(params, "after_seq", 0)
            result = {"after_seq": after}
        sub = _Subscription(f"sub_{next(self._sub_ids)}", run_id, conn, after)
        with self._lock:
            # Registered before the reply is sent: no committed event can be missed; it is
            # only *pushed* once activated, so the reply always precedes the first event.
            self._subs_by_run.setdefault(run_id, {})[sub.sub_id] = sub
            conn.subscriptions[sub.sub_id] = sub
        result["subscription_id"] = sub.sub_id
        result["run_id"] = str(run_id)

        def _activate() -> None:
            with sub.lock:
                sub.active = True
            sub.pump(self._bus)

        return result, _activate

    def _shutdown(self, conn: GatewayConnection) -> dict[str, Any]:
        if conn.actor is None or conn.actor.kind is not ActorKind.USER:
            raise _MethodError(UNAUTHENTICATED, "only the user may stop swarmhd")
        if self._on_shutdown is None:
            raise _MethodError(METHOD_NOT_FOUND, "this swarmhd cannot be stopped remotely")
        return {"stopping": True}

    def _unsubscribe(self, conn: GatewayConnection, params: Mapping[str, Any]) -> dict[str, Any]:
        sub_id = str(params.get("subscription_id", ""))
        with self._lock:
            sub = conn.subscriptions.pop(sub_id, None)
            if sub is None:
                raise _MethodError(UNKNOWN_SUBSCRIPTION, f"unknown subscription '{sub_id}'")
            self._subs_by_run.get(sub.run_id, {}).pop(sub_id, None)
        with sub.lock:
            sub.active = False
        return {"subscription_id": sub_id, "unsubscribed": True}


def _require_mapping(params: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = params.get(key)
    if not isinstance(value, Mapping):
        raise _MethodError(INVALID_PARAMS, f"'{key}' must be an object")
    return value


def _run_id(params: Mapping[str, Any]) -> RunId:
    value = params.get("run_id")
    if not isinstance(value, str) or not value:
        raise _MethodError(INVALID_PARAMS, "'run_id' must be a non-empty string")
    return RunId(value)


def _int(params: Mapping[str, Any], key: str, default: int) -> int:
    value = params.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _MethodError(INVALID_PARAMS, f"'{key}' must be a non-negative integer")
    return value


def default_principals(user_token: str, operator_token: str | None = None) -> dict[str, Actor]:
    """Token table for a local swarmhd: one user token, optionally one operator-agent token."""
    table = {user_token: Actor(kind=ActorKind.USER, id="user")}
    if operator_token is not None:
        table[operator_token] = Actor(kind=ActorKind.OPERATOR, id="operator")
    return table


MethodError = _MethodError

__all__ = [
    "ControlGateway",
    "ExtensionMethod",
    "GatewayConnection",
    "MethodError",
    "Send",
    "default_principals",
    "reply_to_dict",
    "to_jsonable",
]
