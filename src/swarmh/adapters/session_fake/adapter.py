"""Scriptable, deterministic in-memory FakeSessionAdapter implementing SessionPort (M3-T2)."""

from __future__ import annotations

import os
import queue
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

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


def default_fake_capability_descriptor(harness: str = "fake") -> HarnessCapabilityDescriptor:
    """Default capability descriptor published by FakeSessionAdapter."""
    return HarnessCapabilityDescriptor(
        harness=harness,
        harness_version="fake-1.0.0",
        provider="fake",
        models=("fake-model-default", "fake-model-fast", "fake-model-strong"),
        default_model="fake-model-default",
        options={"effort": ("low", "medium", "high")},
        supports=CapabilitySupports(
            deliver_message_midrun=True,
            idle_detection="hc_status",
            token_usage="session_log",
            cost_reporting=True,
            permission_change_midrun=PermissionChangeSupport.LIVE,
            mcp_tools=True,
        ),
        health=HealthCapabilities(
            preflight_probe=True,
            probe_timeout_s=5,
            heartbeat="status_events",
            staleness_detection=("idle", "no_progress", "tool_loop"),
        ),
        limits=LimitCapabilities(
            detects=(
                LimitKind.RATE_LIMIT,
                LimitKind.QUOTA_EXHAUSTED,
                LimitKind.CONTEXT_WINDOW_EXCEEDED,
                LimitKind.MODEL_UNAVAILABLE,
                LimitKind.TRANSIENT_ERROR,
            ),
            fallbacks=("retry", "switch_model", "compact_context", "reduce_concurrency"),
            retry_hint=True,
        ),
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
    )


@dataclass(frozen=True, slots=True)
class FakeTurnStep:
    """One scripted response step executed when a message is delivered to a fake session."""

    response_lines: tuple[str, ...] = ()
    end_state: SessionState = SessionState.IDLE
    blocked_kind: str | None = None
    message: str | None = None
    exit_code: int | None = None
    reason: str | None = None
    limit: LimitKind | None = None
    retry_after_s: float | None = None
    emit_working_first: bool = True


@dataclass(frozen=True, slots=True)
class FakeSessionScript:
    """Deterministic script controlling a fake session's initial state and per-turn replies."""

    initial_state: SessionState = SessionState.IDLE
    initial_output: tuple[str, ...] = ()
    initial_blocked_kind: str | None = None
    initial_message: str | None = None
    steps: tuple[FakeTurnStep, ...] = ()
    echo_input: bool = True


@dataclass
class _FakeSessionRecord:
    session_id: str
    run_id: RunId
    agent_id: str
    harness: str
    argv: tuple[str, ...]
    cwd: str | None
    labels: dict[str, str]
    no_parent: bool
    outlive_parent: bool
    state: SessionState
    script: FakeSessionScript
    turn: int = 0
    exit_code: int | None = None
    reason: str | None = None
    blocked_kind: str | None = None
    message: str | None = None
    limit: LimitKind | None = None
    retry_after_s: float | None = None
    removed: bool = False
    step_index: int = 0
    output_lines: list[str] = field(default_factory=list)
    received_messages: list[str] = field(default_factory=list)
    received_keys: list[tuple[str, ...]] = field(default_factory=list)
    queued_messages: deque[str] = field(default_factory=deque)
    # cwd behaviour (M7-T4): a `respawn_with_handoff` harness resolves its cwd once at startup;
    # a `symlink_live` harness re-resolves the (symlinked) cwd on every turn.
    cached_cwd: str | None = None
    cwd_at_delivery: list[str | None] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    def effective_cwd(self) -> str | None:
        if self.cached_cwd is not None:
            return self.cached_cwd
        return os.path.realpath(self.cwd) if self.cwd is not None else None

    def to_status(self) -> SessionStatus:
        return SessionStatus(
            session_id=self.session_id,
            state=self.state,
            run_id=self.run_id,
            agent_id=self.agent_id,
            harness=self.harness,
            turn=self.turn,
            exit_code=self.exit_code,
            reason=self.reason,
            blocked_kind=self.blocked_kind,
            message=self.message,
            labels=dict(self.labels),
            cwd=self.cwd,
            no_parent=self.no_parent,
            outlive_parent=self.outlive_parent,
            limit=self.limit,
            retry_after_s=self.retry_after_s,
        )


_SUB_SENTINEL = object()


class _FakeSessionSubscription:
    """Closeable thread-safe iterator over SessionEvent records for one run."""

    def __init__(
        self,
        run_id: RunId,
        q: queue.Queue[SessionEvent | object],
        on_close: object,
    ) -> None:
        self._run_id = run_id
        self._queue = q
        self._on_close = on_close
        self._closing = False
        self._exhausted = False

    def __iter__(self) -> Iterator[SessionEvent]:
        return self

    def __next__(self) -> SessionEvent:
        if self._exhausted:
            raise StopIteration
        item = self._queue.get()
        if item is _SUB_SENTINEL:
            self._exhausted = True
            raise StopIteration
        assert isinstance(item, SessionEvent)
        return item

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            if callable(self._on_close):
                self._on_close(self._run_id, self._queue)
            self._queue.put(_SUB_SENTINEL)


class FakeSessionAdapter:
    """Deterministic, scriptable in-memory SessionPort + ReconciliationProbe (M3-T2)."""

    def __init__(
        self,
        *,
        default_script: FakeSessionScript | None = None,
        scripts_by_agent: Mapping[str, FakeSessionScript] | None = None,
        descriptors: Mapping[str, HarnessCapabilityDescriptor] | None = None,
    ) -> None:
        self._cond = threading.Condition(threading.RLock())
        self._next_session_num = 0
        self._next_event_seq = 0
        self._sessions: dict[str, _FakeSessionRecord] = {}
        self._default_script = default_script or FakeSessionScript()
        self._scripts_by_agent: dict[str, FakeSessionScript] = (
            dict(scripts_by_agent) if scripts_by_agent is not None else {}
        )
        self._subscribers: dict[RunId, list[queue.Queue[SessionEvent | object]]] = {}
        self._descriptors: dict[str, HarnessCapabilityDescriptor] = {
            "fake": default_fake_capability_descriptor("fake"),
        }
        if descriptors is not None:
            self._descriptors.update(descriptors)

    def register_script(self, agent_id: str, script: FakeSessionScript) -> None:
        """Bind a deterministic FakeSessionScript to future spawns of `agent_id`."""
        with self._cond:
            self._scripts_by_agent[agent_id] = script

    def register_descriptor(self, descriptor: HarnessCapabilityDescriptor) -> None:
        """Register or override a capability descriptor for `descriptor.harness`."""
        with self._cond:
            self._descriptors[descriptor.harness] = descriptor

    def capability_descriptor(self, harness: str) -> HarnessCapabilityDescriptor | None:
        with self._cond:
            return self._descriptors.get(harness)

    def _emit_locked(
        self,
        *,
        run_id: RunId,
        session_id: str,
        kind: SessionEventKind,
        state: SessionState | None = None,
        turn: int | None = None,
        exit_code: int | None = None,
        reason: str | None = None,
        blocked_kind: str | None = None,
        limit: LimitKind | None = None,
        retry_after_s: float | None = None,
        data: Mapping[str, object] | None = None,
    ) -> SessionEvent:
        self._next_event_seq += 1
        event = SessionEvent(
            seq=self._next_event_seq,
            session_id=session_id,
            kind=kind,
            run_id=run_id,
            state=state,
            turn=turn,
            exit_code=exit_code,
            reason=reason,
            blocked_kind=blocked_kind,
            limit=limit,
            retry_after_s=retry_after_s,
            data=dict(data) if data is not None else {},
        )
        for q in list(self._subscribers.get(run_id, ())):
            q.put(event)
        return event

    def _require_session_locked(
        self,
        session_id: str,
        *,
        allow_removed: bool = False,
    ) -> _FakeSessionRecord:
        rec = self._sessions.get(session_id)
        if rec is None or (rec.removed and not allow_removed):
            raise SessionNotFoundError(session_id)
        return rec

    def spawn(self, spec: SessionSpawnSpec) -> str:
        with self._cond:
            self._next_session_num += 1
            session_id = f"fake_s{self._next_session_num}"
            script = self._scripts_by_agent.get(spec.agent_id, self._default_script)
            if spec.capability_descriptor is not None:
                self._descriptors.setdefault(spec.harness, spec.capability_descriptor)

            labels = spec.effective_labels()
            rec = _FakeSessionRecord(
                session_id=session_id,
                run_id=spec.run_id,
                agent_id=spec.agent_id,
                harness=spec.harness,
                argv=spec.argv,
                cwd=spec.cwd,
                labels=labels,
                env=dict(spec.env),
                no_parent=spec.no_parent,
                outlive_parent=spec.outlive_parent,
                state=script.initial_state,
                script=script,
                blocked_kind=script.initial_blocked_kind,
                message=script.initial_message,
                output_lines=list(script.initial_output),
            )
            strategy = (
                spec.resolved_settings.cwd_rebind_strategy
                if spec.resolved_settings is not None
                else (
                    spec.capability_descriptor.cwd_rebind_strategy
                    if spec.capability_descriptor is not None
                    else CwdRebindStrategy.SYMLINK_LIVE
                )
            )
            if strategy is CwdRebindStrategy.RESPAWN_WITH_HANDOFF and spec.cwd is not None:
                rec.cached_cwd = os.path.realpath(spec.cwd)
            self._sessions[session_id] = rec
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.CREATED,
                state=rec.state,
                turn=rec.turn,
                blocked_kind=rec.blocked_kind,
                data={"labels": dict(rec.labels)},
            )
            self._cond.notify_all()
            return session_id

    def _deliver_message_locked(self, rec: _FakeSessionRecord, message: str) -> SendReceipt:
        status_at_send = rec.state
        turn_at_send = rec.turn
        rec.received_messages.append(message)
        rec.cwd_at_delivery.append(rec.effective_cwd())
        if rec.script.echo_input:
            rec.output_lines.append(message)

        if rec.step_index < len(rec.script.steps):
            step = rec.script.steps[rec.step_index]
            rec.step_index += 1
        else:
            step = FakeTurnStep(
                response_lines=(f"ack:{message}",),
                end_state=SessionState.IDLE,
                emit_working_first=True,
            )

        started = False
        if step.emit_working_first:
            started = True
            rec.state = SessionState.WORKING
            rec.blocked_kind = None
            rec.limit = None
            rec.retry_after_s = None
            self._emit_locked(
                run_id=rec.run_id,
                session_id=rec.session_id,
                kind=SessionEventKind.STATUS,
                state=SessionState.WORKING,
                turn=rec.turn,
            )

        for line in step.response_lines:
            rec.output_lines.append(line)

        if step.limit is not None:
            rec.limit = step.limit
            rec.retry_after_s = step.retry_after_s
            self._emit_locked(
                run_id=rec.run_id,
                session_id=rec.session_id,
                kind=SessionEventKind.LIMIT,
                state=step.end_state,
                turn=rec.turn,
                limit=step.limit,
                retry_after_s=step.retry_after_s,
                reason=step.reason,
            )

        prev_state = rec.state
        rec.state = step.end_state
        rec.blocked_kind = step.blocked_kind
        rec.message = step.message
        rec.reason = step.reason

        if step.end_state is SessionState.EXITED:
            rec.exit_code = 0 if step.exit_code is None else step.exit_code
            rec.reason = step.reason or "exited"
            self._emit_locked(
                run_id=rec.run_id,
                session_id=rec.session_id,
                kind=SessionEventKind.FINISHED,
                state=SessionState.EXITED,
                turn=rec.turn,
                exit_code=rec.exit_code,
                reason=rec.reason,
            )
        elif step.end_state is SessionState.LOST:
            rec.reason = step.reason or "holder_lost"
            self._emit_locked(
                run_id=rec.run_id,
                session_id=rec.session_id,
                kind=SessionEventKind.LOST,
                state=SessionState.LOST,
                turn=rec.turn,
                reason=rec.reason,
            )
        elif step.end_state != prev_state:
            if prev_state is SessionState.WORKING and step.end_state.is_ready_for_turn_send():
                rec.turn += 1
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=rec.session_id,
                    kind=SessionEventKind.TURN,
                    state=rec.state,
                    turn=rec.turn,
                )
            self._emit_locked(
                run_id=rec.run_id,
                session_id=rec.session_id,
                kind=SessionEventKind.STATUS,
                state=rec.state,
                turn=rec.turn,
                blocked_kind=rec.blocked_kind,
                reason=rec.reason,
            )

        self._cond.notify_all()
        return SendReceipt(
            session_id=rec.session_id,
            delivered=True,
            queued=False,
            turn=turn_at_send,
            status_at_send=status_at_send,
            started=started,
        )

    def _flush_queue_locked(self, rec: _FakeSessionRecord) -> None:
        while rec.queued_messages and rec.state.is_ready_for_turn_send():
            next_msg = rec.queued_messages.popleft()
            self._deliver_message_locked(rec, next_msg)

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
        with self._cond:
            while True:
                rec = self._require_session_locked(session_id)
                if rec.state.is_terminal():
                    msg = (
                        f"Cannot send to terminal session '{session_id}' (state={rec.state.value})"
                    )
                    raise SessionError(msg)
                if rec.state is SessionState.BLOCKED and not force:
                    raise SessionBlockedError(session_id, rec.blocked_kind)
                if rec.state is SessionState.WORKING:
                    if not wait_until_idle:
                        rec.queued_messages.append(message)
                        return SendReceipt(
                            session_id=session_id,
                            delivered=False,
                            queued=True,
                            turn=rec.turn,
                            status_at_send=rec.state,
                            started=None,
                        )
                    if deadline is None:
                        self._cond.wait()
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise SessionNotReadyError(session_id, rec.state.value)
                        self._cond.wait(timeout=remaining)
                    continue
                return self._deliver_message_locked(rec, message)

    def interrupt(
        self,
        session_id: str,
        *,
        timeout_s: float | None = None,
    ) -> InterruptResult:
        _ = timeout_s
        with self._cond:
            rec = self._require_session_locked(session_id)
            if rec.state.is_terminal():
                return InterruptResult(session_id=session_id, outcome="exited", key="esc")
            was_working = rec.state is SessionState.WORKING
            if was_working:
                rec.turn += 1
            rec.state = SessionState.IDLE
            rec.blocked_kind = None
            rec.reason = "interrupted"
            if was_working:
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=session_id,
                    kind=SessionEventKind.TURN,
                    state=rec.state,
                    turn=rec.turn,
                    reason="interrupted",
                )
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.STATUS,
                state=rec.state,
                turn=rec.turn,
                reason="interrupted",
            )
            self._flush_queue_locked(rec)
            self._cond.notify_all()
            return InterruptResult(session_id=session_id, outcome="stopped", key="esc")

    def send_keys(
        self,
        session_id: str,
        keys: Sequence[str],
    ) -> dict[str, Any]:
        key_list = [str(k) for k in keys if str(k)]
        if not key_list:
            raise ValueError("send_keys requires at least one key")
        with self._cond:
            rec = self._require_session_locked(session_id)
            if rec.state.is_terminal():
                msg = (
                    f"Cannot send keys to terminal session '{session_id}' (state={rec.state.value})"
                )
                raise SessionError(msg)
            rec.received_keys.append(tuple(key_list))
            if rec.script.echo_input:
                rec.output_lines.append(f"[keys] {' '.join(key_list)}")
            unblock_keys = {"enter", "y", "n", "esc", "space", "1", "2", "3", "ctrl+c"}
            if rec.state is SessionState.BLOCKED and any(
                k.lower() in unblock_keys for k in key_list
            ):
                rec.state = SessionState.IDLE
                rec.blocked_kind = None
                rec.reason = None
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=session_id,
                    kind=SessionEventKind.STATUS,
                    state=rec.state,
                    turn=rec.turn,
                )
                self._flush_queue_locked(rec)
                self._cond.notify_all()
            return {"sent": True, "keys": key_list}

    def received_keys(self, session_id: str) -> tuple[tuple[str, ...], ...]:
        with self._cond:
            return tuple(self._require_session_locked(session_id).received_keys)

    def stop(self, session_id: str, *, remove: bool = True) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id, allow_removed=True)
            if not rec.state.is_terminal():
                rec.state = SessionState.EXITED
                rec.exit_code = 0 if rec.exit_code is None else rec.exit_code
                rec.reason = "killed"
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=session_id,
                    kind=SessionEventKind.FINISHED,
                    state=rec.state,
                    turn=rec.turn,
                    exit_code=rec.exit_code,
                    reason=rec.reason,
                )
            if remove and not rec.removed:
                rec.removed = True
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=session_id,
                    kind=SessionEventKind.REMOVED,
                    state=SessionState.REMOVED,
                    turn=rec.turn,
                )
            status = rec.to_status()
            self._cond.notify_all()
            return status

    def read(self, session_id: str, *, tail_lines: int | None = None) -> str:
        with self._cond:
            rec = self._require_session_locked(session_id)
            lines = rec.output_lines
            if tail_lines is not None:
                if tail_lines <= 0:
                    return ""
                lines = lines[-tail_lines:]
            return "\n".join(lines)

    def status(self, session_id: str) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            return rec.to_status()

    def list_sessions(
        self,
        *,
        run_id: RunId | None = None,
        labels: Mapping[str, str] | None = None,
        include_finished: bool = False,
    ) -> Sequence[SessionStatus]:
        with self._cond:
            required_labels: dict[str, str] = dict(labels) if labels is not None else {}
            if run_id is not None:
                required_labels[LABEL_SWARM_RUN] = str(run_id)
            results: list[SessionStatus] = []
            for rec in self._sessions.values():
                if rec.removed:
                    continue
                if not include_finished and rec.state.is_terminal():
                    continue
                if all(rec.labels.get(k) == v for k, v in required_labels.items()):
                    results.append(rec.to_status())
            return tuple(results)

    def subscribe(self, run_id: RunId) -> _FakeSessionSubscription:
        q: queue.Queue[SessionEvent | object] = queue.Queue()
        with self._cond:
            snapshot_sessions = [
                rec.to_status().to_dict()
                for rec in self._sessions.values()
                if not rec.removed and rec.run_id == run_id
            ]
            q.put(
                SessionEvent(
                    seq=self._next_event_seq,
                    session_id="",
                    kind=SessionEventKind.SNAPSHOT,
                    run_id=run_id,
                    data={"terminals": snapshot_sessions},
                )
            )
            self._subscribers.setdefault(run_id, []).append(q)
        return _FakeSessionSubscription(run_id=run_id, q=q, on_close=self._unsubscribe)

    def _unsubscribe(self, run_id: RunId, q: queue.Queue[SessionEvent | object]) -> None:
        with self._cond:
            subs = self._subscribers.get(run_id)
            if subs is not None and q in subs:
                subs.remove(q)

    # -------------------------------------------------------------------------
    # Deterministic simulation controls for tests
    # -------------------------------------------------------------------------

    def simulate_idle(self, session_id: str, *, output_line: str | None = None) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            if output_line is not None:
                rec.output_lines.append(output_line)
            was_working = rec.state is SessionState.WORKING
            rec.state = SessionState.IDLE
            rec.blocked_kind = None
            rec.reason = None
            if was_working:
                rec.turn += 1
                self._emit_locked(
                    run_id=rec.run_id,
                    session_id=session_id,
                    kind=SessionEventKind.TURN,
                    state=rec.state,
                    turn=rec.turn,
                )
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.STATUS,
                state=rec.state,
                turn=rec.turn,
            )
            self._flush_queue_locked(rec)
            self._cond.notify_all()
            return rec.to_status()

    def simulate_working(self, session_id: str) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            rec.state = SessionState.WORKING
            rec.blocked_kind = None
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.STATUS,
                state=rec.state,
                turn=rec.turn,
            )
            self._cond.notify_all()
            return rec.to_status()

    def simulate_blocked(
        self,
        session_id: str,
        *,
        kind: str = "permission",
        message: str | None = None,
    ) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            rec.state = SessionState.BLOCKED
            rec.blocked_kind = kind
            rec.message = message
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.STATUS,
                state=rec.state,
                turn=rec.turn,
                blocked_kind=kind,
                data={"message": message} if message is not None else {},
            )
            self._cond.notify_all()
            return rec.to_status()

    def simulate_exited(
        self,
        session_id: str,
        *,
        exit_code: int = 0,
        reason: str = "exited",
    ) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            rec.state = SessionState.EXITED
            rec.exit_code = exit_code
            rec.reason = reason
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.FINISHED,
                state=rec.state,
                turn=rec.turn,
                exit_code=exit_code,
                reason=reason,
            )
            self._cond.notify_all()
            return rec.to_status()

    def simulate_lost(self, session_id: str, *, reason: str = "holder_lost") -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            rec.state = SessionState.LOST
            rec.reason = reason
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.LOST,
                state=rec.state,
                turn=rec.turn,
                reason=reason,
            )
            self._cond.notify_all()
            return rec.to_status()

    def simulate_limit(
        self,
        session_id: str,
        limit: LimitKind,
        *,
        retry_after_s: float | None = None,
        end_state: SessionState = SessionState.ERROR,
        reason: str | None = None,
    ) -> SessionStatus:
        with self._cond:
            rec = self._require_session_locked(session_id)
            rec.limit = limit
            rec.retry_after_s = retry_after_s
            rec.state = end_state
            rec.reason = reason or limit.value
            self._emit_locked(
                run_id=rec.run_id,
                session_id=session_id,
                kind=SessionEventKind.LIMIT,
                state=rec.state,
                turn=rec.turn,
                limit=limit,
                retry_after_s=retry_after_s,
                reason=rec.reason,
            )
            self._cond.notify_all()
            return rec.to_status()

    def emit_heartbeat(self, run_id: RunId) -> SessionEvent:
        with self._cond:
            return self._emit_locked(
                run_id=run_id,
                session_id="",
                kind=SessionEventKind.HEARTBEAT,
            )

    def effective_cwd(self, session_id: str) -> str | None:
        """Directory the fake harness actually works in now (cached or live realpath, M7-T4)."""
        with self._cond:
            return self._require_session_locked(session_id, allow_removed=True).effective_cwd()

    def cwd_at_delivery(self, session_id: str) -> tuple[str | None, ...]:
        """Effective cwd at each delivered message, in delivery order."""
        with self._cond:
            rec = self._require_session_locked(session_id, allow_removed=True)
            return tuple(rec.cwd_at_delivery)

    def received_messages(self, session_id: str) -> tuple[str, ...]:
        with self._cond:
            rec = self._require_session_locked(session_id, allow_removed=True)
            return tuple(rec.received_messages)

    def spawn_env(self, session_id: str) -> dict[str, str]:
        with self._cond:
            rec = self._require_session_locked(session_id, allow_removed=True)
            return dict(rec.env)

    # -------------------------------------------------------------------------
    # ReconciliationProbe support (plugs directly into M2 RestartReconciler)
    # -------------------------------------------------------------------------

    def inspect(self, effect: PendingEffect) -> ExternalTargetState:
        with self._cond:
            for rec in self._sessions.values():
                if rec.removed or rec.run_id != effect.run_id:
                    continue
                if rec.session_id == effect.target_id or rec.agent_id == effect.target_id:
                    if rec.state.is_terminal():
                        return ExternalTargetState.COMPLETED
                    return ExternalTargetState.ACTIVE
            return ExternalTargetState.NOT_FOUND


__all__ = [
    "LABEL_SWARM_AGENT",
    "LABEL_SWARM_HARNESS",
    "LABEL_SWARM_RUN",
    "FakeSessionAdapter",
    "FakeSessionScript",
    "FakeTurnStep",
    "default_fake_capability_descriptor",
]
