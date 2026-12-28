"""`hc` (herdr-core) adapter implementing SessionPort & ReconciliationProbe (M3-T3, arch §10.6)."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from swarmh.adapters.session_hc.protocol import (
    _CHANNEL_CLOSED,
    HcByteTransport,
    HcFramedClient,
    HcRpcError,
    SubprocessHcTransport,
    translate_hc_error,
)
from swarmh.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    CapabilitySupports,
    CwdRebindStrategy,
    ExternalTargetState,
    HarnessCapabilityDescriptor,
    HealthCapabilities,
    InterruptResult,
    LimitCapabilities,
    LimitKind,
    PendingEffect,
    PermissionChangeSupport,
    RunId,
    SendReceipt,
    SessionBlockedError,
    SessionError,
    SessionEvent,
    SessionEventKind,
    SessionNotFoundError,
    SessionNotReadyError,
    SessionSpawnSpec,
    SessionState,
    SessionStatus,
)

_HC_STATUS_TO_STATE: Mapping[str, SessionState] = {
    "idle": SessionState.IDLE,
    "working": SessionState.WORKING,
    # In `hc`, a live terminal reports status="done" when an interactive agent (e.g. `agy`)
    # finishes a turn and is waiting for the next message — NOT when the process exited.
    # Mapping it to IDLE keeps the agent active in the roster for subsequent turns/phases.
    "done": SessionState.IDLE,
    "blocked": SessionState.BLOCKED,
    "error": SessionState.ERROR,
}

_HC_EVENT_TO_KIND: Mapping[str, SessionEventKind] = {
    "created": SessionEventKind.CREATED,
    "status": SessionEventKind.STATUS,
    "turn": SessionEventKind.TURN,
    "lost": SessionEventKind.LOST,
    "restarted": SessionEventKind.RESTARTED,
    "finished": SessionEventKind.FINISHED,
    "removed": SessionEventKind.REMOVED,
}


def default_codex_capability_descriptor(
    *,
    harness_version: str = "0.174.0",
) -> HarnessCapabilityDescriptor:
    """Default capability descriptor for Codex over `hc` (arch_summary.md §10.7)."""
    return HarnessCapabilityDescriptor(
        harness="codex",
        harness_version=harness_version,
        provider="openai",
        models=("gpt-6.2-sol", "o3", "o4-mini"),
        default_model="gpt-6.2-sol",
        options={"effort": ("low", "medium", "high", "xhigh")},
        supports=CapabilitySupports(
            deliver_message_midrun=True,
            idle_detection="hc_status",
            token_usage="session_log",
            cost_reporting=False,
            permission_change_midrun=PermissionChangeSupport.REQUIRES_RESTART,
            mcp_tools=True,
        ),
        health=HealthCapabilities(
            preflight_probe=True,
            probe_timeout_s=90,
            heartbeat="status_events",
            staleness_detection=("idle", "no_progress", "tool_loop"),
        ),
        limits=LimitCapabilities(
            detects=(
                LimitKind.RATE_LIMIT,
                LimitKind.QUOTA_EXHAUSTED,
                LimitKind.CONTEXT_WINDOW_EXCEEDED,
                LimitKind.MODEL_UNAVAILABLE,
            ),
            fallbacks=("retry", "switch_model", "compact_context", "reduce_concurrency"),
            retry_hint=True,
        ),
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
    )


def _terminal_dict_to_status(raw: Mapping[str, Any]) -> SessionStatus:
    address = str(raw["address"])
    raw_labels = raw.get("labels")
    labels: dict[str, str] = (
        {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, Mapping) else {}
    )
    hc_state = str(raw.get("state", "live"))
    reason = str(raw["reason"]) if raw.get("reason") is not None else None
    raw_status = raw.get("status")
    blocked_kind: str | None = None
    message: str | None = None

    if hc_state == "finished":
        state = SessionState.LOST if reason in {"holder_lost", "signaled"} else SessionState.EXITED
    elif isinstance(raw_status, Mapping) and raw_status.get("state") is not None:
        word = str(raw_status["state"]).lower()
        state = _HC_STATUS_TO_STATE.get(word, SessionState.IDLE)
        if raw_status.get("kind") is not None:
            blocked_kind = str(raw_status["kind"])
        if raw_status.get("msg") is not None:
            message = str(raw_status["msg"])
    else:
        # Live terminal without OSC 7501 status yet is treated as idle/ready for input.
        state = SessionState.IDLE

    raw_run = labels.get(LABEL_SWARM_RUN)
    return SessionStatus(
        session_id=address,
        state=state,
        run_id=RunId(raw_run) if raw_run else None,
        agent_id=labels.get(LABEL_SWARM_AGENT),
        harness=labels.get(LABEL_SWARM_HARNESS),
        turn=int(raw.get("turn", 0)),
        exit_code=int(raw["exit_code"]) if raw.get("exit_code") is not None else None,
        reason=reason,
        blocked_kind=blocked_kind,
        message=message,
        labels=labels,
        cwd=str(raw["cwd"]) if raw.get("cwd") is not None else None,
        no_parent=raw.get("parent") is None,
        outlive_parent=not bool(raw.get("die_with_parent", False)),
    )


def _translate_hc_notification(run_id: RunId, raw: Mapping[str, Any]) -> SessionEvent | None:
    method = str(raw.get("method", ""))
    params = raw.get("params")
    if not isinstance(params, Mapping):
        return None

    if method == "heartbeat":
        return SessionEvent(
            seq=int(params.get("seq", 0)),
            session_id="",
            kind=SessionEventKind.HEARTBEAT,
            run_id=run_id,
            data=dict(params),
        )

    if method != "event":
        return None

    ev_type = str(params.get("type", ""))
    kind = _HC_EVENT_TO_KIND.get(ev_type)
    if kind is None:
        return None

    seq = int(params.get("seq", 0))
    session_id = str(params.get("terminal", ""))
    data = params.get("data")
    data_map: dict[str, Any] = dict(data) if isinstance(data, Mapping) else {}

    state: SessionState | None = None
    turn: int | None = None
    exit_code: int | None = None
    reason: str | None = None
    blocked_kind: str | None = None

    if kind is SessionEventKind.CREATED:
        st = _terminal_dict_to_status(data_map) if "address" in data_map else None
        state = st.state if st is not None else SessionState.STARTING
        turn = st.turn if st is not None else 0
    elif kind is SessionEventKind.STATUS:
        raw_status = data_map.get("status")
        status_obj = raw_status if isinstance(raw_status, Mapping) else data_map
        raw_state = status_obj.get("state")
        if raw_state is not None:
            state = _HC_STATUS_TO_STATE.get(str(raw_state).lower(), SessionState.IDLE)
        if status_obj.get("kind") is not None:
            blocked_kind = str(status_obj["kind"])
        if status_obj.get("msg") is not None and "message" not in data_map:
            data_map["message"] = str(status_obj["msg"])
    elif kind is SessionEventKind.TURN:
        if data_map.get("turn") is not None:
            turn = int(data_map["turn"])
        elif params.get("turn") is not None:
            turn = int(params["turn"])
    elif kind is SessionEventKind.FINISHED:
        state = SessionState.EXITED
        if data_map.get("exit_code") is not None:
            exit_code = int(data_map["exit_code"])
        if data_map.get("reason") is not None:
            reason = str(data_map["reason"])
    elif kind is SessionEventKind.LOST:
        state = SessionState.LOST
        if data_map.get("reason") is not None:
            reason = str(data_map["reason"])
    elif kind is SessionEventKind.REMOVED:
        state = SessionState.REMOVED

    return SessionEvent(
        seq=seq,
        session_id=session_id,
        kind=kind,
        run_id=run_id,
        state=state,
        turn=turn,
        exit_code=exit_code,
        reason=reason,
        blocked_kind=blocked_kind,
        data=data_map,
    )


class _HcSessionSubscription:
    """Closeable iterator translating `hc` framed subscription notifications to SessionEvents."""

    def __init__(
        self,
        *,
        client: HcFramedClient,
        channel: int,
        run_id: RunId,
        initial_result: Mapping[str, Any],
        raw_queue: queue.Queue[dict[str, Any] | object],
    ) -> None:
        self._client = client
        self._channel = channel
        self._run_id = run_id
        self._raw_queue = raw_queue
        self._closing = False
        self._exhausted = False
        self._snapshot_emitted = False
        self._snapshot_event = SessionEvent(
            seq=int(initial_result.get("seq", 0)),
            session_id="",
            kind=SessionEventKind.SNAPSHOT,
            run_id=run_id,
            data={"terminals": list(initial_result.get("terminals", ()))},
        )

    def __iter__(self) -> Iterator[SessionEvent]:
        return self

    def __next__(self) -> SessionEvent:
        if self._exhausted:
            raise StopIteration
        if not self._snapshot_emitted:
            self._snapshot_emitted = True
            return self._snapshot_event
        while True:
            item = self._raw_queue.get()
            if item is _CHANNEL_CLOSED:
                self._exhausted = True
                raise StopIteration
            assert isinstance(item, dict)
            translated = _translate_hc_notification(self._run_id, item)
            if translated is not None:
                return translated

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._client.close_subscription(self._channel)


class HcSessionAdapter:
    """Driven adapter wrapping `hc connect` behind SessionPort & ReconciliationProbe (M3-T3)."""

    def __init__(
        self,
        *,
        client: HcFramedClient | None = None,
        transport: HcByteTransport | None = None,
        hc_binary: str = "hc",
        session: str | None = None,
        env: Mapping[str, str] | None = None,
        descriptors: Mapping[str, HarnessCapabilityDescriptor] | None = None,
        rpc_timeout_s: float = 30.0,
    ) -> None:
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            effective_transport = (
                transport
                if transport is not None
                else SubprocessHcTransport(hc_binary=hc_binary, session=session, env=env)
            )
            self._client = HcFramedClient(effective_transport)
            self._owns_client = True

        self._rpc_timeout_s = rpc_timeout_s
        self._descriptors: dict[str, HarnessCapabilityDescriptor] = {
            "codex": default_codex_capability_descriptor(),
        }
        if descriptors is not None:
            self._descriptors.update(descriptors)

        self._queue_lock = threading.Lock()
        self._queued_sends: dict[str, deque[tuple[str, bool]]] = {}
        self._drain_threads: dict[str, threading.Thread] = {}

    @property
    def client(self) -> HcFramedClient:
        return self._client

    def register_descriptor(self, descriptor: HarnessCapabilityDescriptor) -> None:
        self._descriptors[descriptor.harness] = descriptor

    def capability_descriptor(self, harness: str) -> HarnessCapabilityDescriptor | None:
        return self._descriptors.get(harness)

    def _call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        try:
            return self._client.call(
                method,
                params,
                timeout_s=self._rpc_timeout_s if timeout_s is None else timeout_s,
            )
        except HcRpcError as exc:
            raise translate_hc_error(exc, session_id=session_id) from exc

    def spawn(self, spec: SessionSpawnSpec) -> str:
        params: dict[str, Any] = {
            "argv": list(spec.argv),
            "labels": spec.effective_labels(),
            "no_parent": spec.no_parent,
            "outlive_parent": spec.outlive_parent,
            "no_notify": spec.no_notify,
        }
        if spec.cwd is not None:
            params["cwd"] = spec.cwd
        if spec.env:
            params["env"] = dict(spec.env)
        if spec.name is not None:
            params["name"] = spec.name
        if spec.capability_descriptor is not None:
            self._descriptors.setdefault(spec.harness, spec.capability_descriptor)

        result = self._call("terminal.run", params)
        address = result.get("address")
        if not isinstance(address, str) or not address:
            msg = f"hc terminal.run returned no address: {result!r}"
            raise SessionError(msg)
        return address

    def status(self, session_id: str) -> SessionStatus:
        result = self._call("terminal.get", {"terminal": session_id}, session_id=session_id)
        return _terminal_dict_to_status(result)

    def list_sessions(
        self,
        *,
        run_id: RunId | None = None,
        labels: Mapping[str, str] | None = None,
        include_finished: bool = False,
    ) -> Sequence[SessionStatus]:
        merged_labels: dict[str, str] = dict(labels) if labels is not None else {}
        if run_id is not None:
            merged_labels[LABEL_SWARM_RUN] = str(run_id)
        params: dict[str, Any] = {"all": include_finished}
        if merged_labels:
            params["labels"] = merged_labels
        result = self._call("terminal.list", params)
        raw_terms = result.get("terminals", ())
        return tuple(_terminal_dict_to_status(t) for t in raw_terms if isinstance(t, Mapping))

    def read(self, session_id: str, *, tail_lines: int | None = None) -> str:
        params: dict[str, Any] = {"terminal": session_id}
        if tail_lines is not None:
            params["lines"] = max(0, int(tail_lines))
        result = self._call("terminal.read", params, session_id=session_id)
        return str(result.get("text", ""))

    def _enqueue_turn_gated_send(self, session_id: str, message: str, force: bool) -> None:
        with self._queue_lock:
            q = self._queued_sends.setdefault(session_id, deque())
            q.append((message, force))
            existing = self._drain_threads.get(session_id)
            if existing is None or not existing.is_alive():
                t = threading.Thread(
                    target=self._drain_queued_sends,
                    args=(session_id,),
                    name=f"hc-turn-drain-{session_id}",
                    daemon=True,
                )
                self._drain_threads[session_id] = t
                t.start()

    def _drain_queued_sends(self, session_id: str) -> None:
        while True:
            with self._queue_lock:
                q = self._queued_sends.get(session_id)
                if not q:
                    self._queued_sends.pop(session_id, None)
                    return
                batch = list(q)
            combined_force = any(f for _, f in batch)
            try:
                st = self.status(session_id)
            except SessionError:
                with self._queue_lock:
                    self._queued_sends.pop(session_id, None)
                return
            if st.state.is_terminal():
                with self._queue_lock:
                    self._queued_sends.pop(session_id, None)
                return
            if st.state is SessionState.WORKING:
                try:
                    self._call(
                        "terminal.wait",
                        {"terminal": session_id, "timeout": 1.0},
                        session_id=session_id,
                        timeout_s=5.0,
                    )
                except SessionError:
                    return
                continue
            if st.state is SessionState.BLOCKED and not combined_force:
                time.sleep(0.05)
                continue
            # Re-snapshot right before sending so messages queued while waiting coalesce too.
            with self._queue_lock:
                q = self._queued_sends.get(session_id)
                if not q:
                    self._queued_sends.pop(session_id, None)
                    return
                batch = list(q)
            combined_message = "\n\n---\n\n".join(msg for msg, _ in batch)
            combined_force = any(f for _, f in batch)
            try:
                self._send_raw(session_id, combined_message, force=combined_force)
            except SessionNotReadyError:
                time.sleep(0.25)
                continue
            except SessionError:
                with self._queue_lock:
                    q = self._queued_sends.get(session_id)
                    if q:
                        for _ in range(min(len(batch), len(q))):
                            q.popleft()
                return
            with self._queue_lock:
                q = self._queued_sends.get(session_id)
                if q:
                    for _ in range(min(len(batch), len(q))):
                        q.popleft()

    def _send_raw(self, session_id: str, message: str, *, force: bool) -> dict[str, Any]:
        params: dict[str, Any] = {"terminal": session_id, "text": message}
        if force:
            params["force"] = True
        return self._call("terminal.send", params, session_id=session_id)

    def send(
        self,
        session_id: str,
        message: str,
        *,
        wait_until_idle: bool = True,
        force: bool = False,
        timeout_s: float | None = None,
    ) -> SendReceipt:
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, timeout_s)
        while True:
            current = self.status(session_id)
            if current.state.is_terminal():
                msg = (
                    f"Cannot send to terminal session '{session_id}' (state={current.state.value})"
                )
                raise SessionError(msg)
            if current.state is SessionState.BLOCKED and not force:
                raise SessionBlockedError(session_id, current.blocked_kind)
            if current.state is SessionState.WORKING:
                if not wait_until_idle:
                    self._enqueue_turn_gated_send(session_id, message, force)
                    return SendReceipt(
                        session_id=session_id,
                        delivered=False,
                        queued=True,
                        turn=current.turn,
                        status_at_send=current.state,
                        started=None,
                    )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise SessionNotReadyError(session_id, current.state.value)
                    wait_slice = min(remaining, 1.0)
                else:
                    wait_slice = 5.0
                self._call(
                    "terminal.wait",
                    {"terminal": session_id, "timeout": wait_slice},
                    session_id=session_id,
                    timeout_s=max(wait_slice + 5.0, self._rpc_timeout_s),
                )
                continue

            try:
                res = self._send_raw(session_id, message, force=force)
            except SessionNotReadyError:
                if not wait_until_idle:
                    self._enqueue_turn_gated_send(session_id, message, force)
                    return SendReceipt(
                        session_id=session_id,
                        delivered=False,
                        queued=True,
                        turn=current.turn,
                        status_at_send=current.state,
                        started=None,
                    )
                if deadline is not None and time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
                continue
            raw_status = res.get("status")
            status_at_send = (
                _HC_STATUS_TO_STATE.get(str(raw_status).lower(), current.state)
                if raw_status is not None
                else current.state
            )
            started_raw = res.get("started")
            return SendReceipt(
                session_id=session_id,
                delivered=True,
                queued=False,
                turn=int(res.get("turn", current.turn)),
                status_at_send=status_at_send,
                started=bool(started_raw) if started_raw is not None else None,
            )

    def interrupt(
        self,
        session_id: str,
        *,
        timeout_s: float | None = None,
    ) -> InterruptResult:
        params: dict[str, Any] = {"terminal": session_id}
        if timeout_s is not None:
            params["timeout"] = float(timeout_s)
        res = self._call(
            "terminal.interrupt",
            params,
            session_id=session_id,
            timeout_s=(float(timeout_s) + 5.0) if timeout_s is not None else None,
        )
        return InterruptResult(
            session_id=session_id,
            outcome=str(res.get("outcome", "unknown")),
            key=str(res["key"]) if res.get("key") is not None else None,
        )

    def send_keys(
        self,
        session_id: str,
        keys: Sequence[str],
    ) -> dict[str, Any]:
        key_list = [str(k) for k in keys if str(k)]
        if not key_list:
            raise ValueError("send_keys requires at least one key")
        return self._call(
            "terminal.keys",
            {"terminal": session_id, "keys": key_list},
            session_id=session_id,
        )

    def stop(self, session_id: str, *, remove: bool = True) -> SessionStatus:
        with self._queue_lock:
            self._queued_sends.pop(session_id, None)
        try:
            kill_res = self._call("terminal.kill", {"terminal": session_id}, session_id=session_id)
            final_status = _terminal_dict_to_status(kill_res)
        except SessionNotFoundError:
            raise
        except SessionError:
            final_status = self.status(session_id)

        if remove:
            with contextlib.suppress(SessionNotFoundError):
                self._call("terminal.rm", {"terminal": session_id}, session_id=session_id)
        return final_status

    def subscribe(self, run_id: RunId) -> _HcSessionSubscription:
        channel, initial_result, raw_q = self._client.open_subscription(
            {"labels": {LABEL_SWARM_RUN: str(run_id)}},
            timeout_s=self._rpc_timeout_s,
        )
        return _HcSessionSubscription(
            client=self._client,
            channel=channel,
            run_id=run_id,
            initial_result=initial_result,
            raw_queue=raw_q,
        )

    def inspect(self, effect: PendingEffect) -> ExternalTargetState:
        """ReconciliationProbe: check surviving `hc` terminals for `effect.run_id`."""
        sessions = self.list_sessions(run_id=effect.run_id, include_finished=True)
        for st in sessions:
            if st.session_id == effect.target_id or st.agent_id == effect.target_id:
                if st.state.is_terminal():
                    return ExternalTargetState.COMPLETED
                return ExternalTargetState.ACTIVE
        return ExternalTargetState.NOT_FOUND

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


__all__ = [
    "HcSessionAdapter",
    "default_codex_capability_descriptor",
]
