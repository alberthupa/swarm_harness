"""Shared SessionPort adapter conformance kit (M3-T1, M3-T2, M3-T3, arch §16.1).

Every SessionPort adapter (FakeSessionAdapter, HcSessionAdapter over loopback mock wire,
and HcSessionAdapter over a real local `hc` daemon in e2e tests) must satisfy these
exact behavioral contracts.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import pytest

from swarm_harness.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    HarnessCapabilityDescriptor,
    RunId,
    SessionBlockedError,
    SessionError,
    SessionEvent,
    SessionEventKind,
    SessionNotFoundError,
    SessionNotReadyError,
    SessionPort,
    SessionSpawnSpec,
    SessionState,
)


@dataclass(frozen=True, slots=True)
class SessionConformanceContext:
    """Adapter-specific spawn factories supplied to the shared SessionPort conformance kit."""

    port: SessionPort
    expected_harness: str
    make_echo_spec: Callable[[RunId, str], SessionSpawnSpec]
    make_working_spec: Callable[[RunId, str], SessionSpawnSpec]
    make_blocked_spec: Callable[[RunId, str], SessionSpawnSpec]
    release_working_session: Callable[[str], None]
    wait_for_state_timeout_s: float = 5.0


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 5.0,
    interval_s: float = 0.02,
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


def assert_protocol_compliance(ctx: SessionConformanceContext) -> None:
    assert isinstance(ctx.port, SessionPort)


def assert_spawn_labels_durability_and_listing(ctx: SessionConformanceContext) -> None:
    run_a = RunId("run_conf_a")
    run_b = RunId("run_conf_b")

    spec_a = ctx.make_echo_spec(run_a, "agent_a")
    spec_b = ctx.make_echo_spec(run_b, "agent_b")

    sid_a = ctx.port.spawn(spec_a)
    sid_b = ctx.port.spawn(spec_b)
    try:
        assert sid_a != sid_b
        st_a = ctx.port.status(sid_a)
        assert st_a.session_id == sid_a
        assert st_a.labels[LABEL_SWARM_RUN] == str(run_a)
        assert st_a.labels[LABEL_SWARM_AGENT] == "agent_a"
        assert st_a.labels[LABEL_SWARM_HARNESS] == spec_a.harness
        assert st_a.no_parent is True
        assert st_a.outlive_parent is True
        assert not st_a.state.is_terminal()

        run_a_sessions = ctx.port.list_sessions(run_id=run_a)
        assert [s.session_id for s in run_a_sessions] == [sid_a]

        run_b_sessions = ctx.port.list_sessions(run_id=run_b)
        assert [s.session_id for s in run_b_sessions] == [sid_b]

        by_agent = ctx.port.list_sessions(labels={LABEL_SWARM_AGENT: "agent_b"})
        assert [s.session_id for s in by_agent] == [sid_b]
    finally:
        ctx.port.stop(sid_a, remove=True)
        ctx.port.stop(sid_b, remove=True)


def assert_send_and_read_output(ctx: SessionConformanceContext) -> None:
    run_id = RunId("run_conf_send")
    sid = ctx.port.spawn(ctx.make_echo_spec(run_id, "echo_agent"))
    try:
        assert wait_until(
            lambda: (
                ctx.port.status(sid).state
                in {SessionState.IDLE, SessionState.DONE, SessionState.STARTING}
            ),
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        receipt = ctx.port.send(sid, "PING_SWARM_42")
        assert receipt.session_id == sid
        assert receipt.delivered is True
        assert receipt.queued is False

        assert wait_until(
            lambda: "PING_SWARM_42" in ctx.port.read(sid, tail_lines=50),
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        full_output = ctx.port.read(sid)
        assert "PING_SWARM_42" in full_output
        tailed = ctx.port.read(sid, tail_lines=5)
        assert isinstance(tailed, str)
    finally:
        ctx.port.stop(sid, remove=True)


def assert_interrupt_stop_and_unknown_errors(ctx: SessionConformanceContext) -> None:
    run_id = RunId("run_conf_life")
    sid = ctx.port.spawn(ctx.make_working_spec(run_id, "worker_agent"))
    try:
        assert wait_until(
            lambda: ctx.port.status(sid).state is SessionState.WORKING,
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        int_res = ctx.port.interrupt(sid, timeout_s=2.0)
        assert int_res.session_id == sid
        assert int_res.outcome in {"stopped", "exited", "unknown", "still_working"}
    finally:
        stopped = ctx.port.stop(sid, remove=True)

    assert stopped.state.is_terminal()
    assert ctx.port.list_sessions(run_id=run_id) == ()

    with pytest.raises(SessionNotFoundError):
        ctx.port.status("nonexistent_session_9999")
    with pytest.raises(SessionNotFoundError):
        ctx.port.read("nonexistent_session_9999")
    with pytest.raises(SessionNotFoundError):
        ctx.port.send("nonexistent_session_9999", "hello")
    with pytest.raises(SessionNotFoundError):
        ctx.port.interrupt("nonexistent_session_9999")


def assert_turn_gated_send_and_blocked_refusal(ctx: SessionConformanceContext) -> None:
    run_id = RunId("run_conf_gate")

    # 1. Blocked session MUST refuse unforced sends (arch §10.6: never blind-bypass permissions).
    blocked_sid = ctx.port.spawn(ctx.make_blocked_spec(run_id, "blocked_agent"))
    try:
        assert wait_until(
            lambda: ctx.port.status(blocked_sid).state is SessionState.BLOCKED,
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        with pytest.raises(SessionBlockedError):
            ctx.port.send(blocked_sid, "please proceed", force=False, timeout_s=0.1)
    finally:
        ctx.port.stop(blocked_sid, remove=True)

    # 2. Working session MUST gate send until idle/done (timeout raises SessionNotReadyError;
    #    releasing to idle allows turn-gated delivery).
    working_sid = ctx.port.spawn(ctx.make_working_spec(run_id, "gated_agent"))
    try:
        assert wait_until(
            lambda: ctx.port.status(working_sid).state is SessionState.WORKING,
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        with pytest.raises(SessionNotReadyError):
            ctx.port.send(working_sid, "too early", wait_until_idle=True, timeout_s=0.1)

        def _release_soon() -> None:
            time.sleep(0.08)
            ctx.release_working_session(working_sid)

        releaser = threading.Thread(target=_release_soon, daemon=True)
        releaser.start()
        receipt = ctx.port.send(
            working_sid,
            "TURN_GATED_DELIVERY",
            wait_until_idle=True,
            timeout_s=ctx.wait_for_state_timeout_s,
        )
        releaser.join(timeout=2.0)
        assert receipt.delivered is True
        assert receipt.queued is False
    finally:
        ctx.port.stop(working_sid, remove=True)

    # 3. Terminal session refuses send.
    echo_sid = ctx.port.spawn(ctx.make_echo_spec(run_id, "finished_agent"))
    ctx.port.stop(echo_sid, remove=False)
    try:
        with pytest.raises(SessionError):
            ctx.port.send(echo_sid, "after exit")
    finally:
        ctx.port.stop(echo_sid, remove=True)


def assert_subscribe_ordered_and_scoped_by_run(ctx: SessionConformanceContext) -> None:
    run_target = RunId("run_conf_sub_target")
    run_other = RunId("run_conf_sub_other")

    sub = ctx.port.subscribe(run_target)
    received: list[SessionEvent] = []
    done_collecting = threading.Event()

    def _consume() -> None:
        try:
            for ev in sub:
                received.append(ev)
                if ev.kind is SessionEventKind.REMOVED:
                    done_collecting.set()
                    break
        except Exception:
            done_collecting.set()

    consumer = threading.Thread(target=_consume, daemon=True)
    consumer.start()

    # Brief yield so subscription is active before spawns.
    time.sleep(0.05)
    sid_other = ctx.port.spawn(ctx.make_echo_spec(run_other, "other_agent"))
    sid_target = ctx.port.spawn(ctx.make_echo_spec(run_target, "target_agent"))
    try:
        ctx.port.stop(sid_other, remove=True)
        ctx.port.stop(sid_target, remove=True)
        assert done_collecting.wait(timeout=ctx.wait_for_state_timeout_s), (
            f"Timed out waiting for subscription events; received={received}"
        )
    finally:
        sub.close()
        consumer.join(timeout=2.0)

    non_snapshot = [ev for ev in received if ev.kind is not SessionEventKind.SNAPSHOT]
    assert len(non_snapshot) >= 2
    # Must contain events for target session only, never leak run_other.
    session_ids = {ev.session_id for ev in non_snapshot if ev.session_id}
    assert sid_target in session_ids
    assert sid_other not in session_ids
    # Sequence numbers must be strictly non-decreasing (increasing for live events).
    seqs = [ev.seq for ev in non_snapshot]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    kinds = {ev.kind for ev in non_snapshot}
    assert SessionEventKind.CREATED in kinds
    assert kinds & {SessionEventKind.FINISHED, SessionEventKind.REMOVED}


def assert_capability_descriptor_populated(ctx: SessionConformanceContext) -> None:
    desc = ctx.port.capability_descriptor(ctx.expected_harness)
    assert desc is not None
    assert isinstance(desc, HarnessCapabilityDescriptor)
    assert desc.harness == ctx.expected_harness
    assert len(desc.models) >= 1
    assert desc.health.probe_timeout_s > 0
    assert HarnessCapabilityDescriptor.from_dict(desc.to_dict()) == desc


__all__ = [
    "SessionConformanceContext",
    "assert_capability_descriptor_populated",
    "assert_interrupt_stop_and_unknown_errors",
    "assert_protocol_compliance",
    "assert_send_and_read_output",
    "assert_spawn_labels_durability_and_listing",
    "assert_subscribe_ordered_and_scoped_by_run",
    "assert_turn_gated_send_and_blocked_refusal",
    "wait_until",
]
