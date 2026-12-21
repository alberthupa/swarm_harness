"""Unit tests for HcSessionAdapter turn-gated send coalescing."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

import pytest

from swarmh.adapters.session_hc.adapter import HcSessionAdapter, _translate_hc_notification
from swarmh.core.domain import (
    RunId,
    SessionEventKind,
    SessionNotReadyError,
    SessionState,
)


class _FakeHcClient:
    """Minimal scripted stand-in for HcFramedClient."""

    def __init__(self) -> None:
        self.state = "working"
        self.sent: list[dict[str, Any]] = []
        self.fail_next_send = 0
        self.wait_entered = threading.Event()
        self.allow_idle = threading.Event()
        self.send_done = threading.Event()
        self.on_send_hook: Any = None

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        del timeout_s
        p = dict(params or {})
        if method == "terminal.get":
            return {"address": p["terminal"], "state": "live", "status": {"state": self.state}}
        if method == "terminal.wait":
            self.wait_entered.set()
            self.allow_idle.wait(timeout=3.0)
            return {"waited": True}
        if method == "terminal.send":
            if self.fail_next_send > 0:
                self.fail_next_send -= 1
                raise SessionNotReadyError(str(p["terminal"]), "working")
            self.sent.append(p)
            if self.on_send_hook is not None:
                self.on_send_hook(p)
            self.send_done.set()
            return {"status": "working", "turn": len(self.sent), "started": True}
        raise AssertionError(f"unexpected rpc: {method}")

    def close(self) -> None:
        pass


@pytest.mark.unit
def test_queued_sends_coalesce_into_single_delivery_on_idle() -> None:
    fake = _FakeHcClient()
    adapter = HcSessionAdapter(client=fake)  # type: ignore[arg-type]

    r1 = adapter.send("t1", "msg-1", wait_until_idle=False)
    r2 = adapter.send("t1", "msg-2", wait_until_idle=False)
    r3 = adapter.send("t1", "msg-3", wait_until_idle=False, force=True)
    assert (r1.queued, r2.queued, r3.queued) == (True, True, True)
    assert fake.wait_entered.wait(timeout=2.0)

    # Transition to idle; all three queued messages must flush as one combined turn.
    fake.state = "idle"
    fake.allow_idle.set()
    assert fake.send_done.wait(timeout=2.0)
    time.sleep(0.05)

    assert len(fake.sent) == 1
    assert fake.sent[0]["text"] == "msg-1\n\n---\n\nmsg-2\n\n---\n\nmsg-3"
    assert fake.sent[0].get("force") is True


@pytest.mark.unit
def test_coalesced_send_retries_on_not_ready_and_preserves_concurrent_enqueues() -> None:
    fake = _FakeHcClient()
    fake.fail_next_send = 1
    adapter = HcSessionAdapter(client=fake)  # type: ignore[arg-type]

    second_sent = threading.Event()

    def _hook(p: dict[str, Any]) -> None:
        if len(fake.sent) == 1:
            # Enqueue a follow-up while the first coalesced send is in flight.
            adapter._enqueue_turn_gated_send("t2", "msg-concurrent", False)
        elif len(fake.sent) == 2:
            second_sent.set()

    fake.on_send_hook = _hook

    adapter.send("t2", "msg-a", wait_until_idle=False)
    adapter.send("t2", "msg-b", wait_until_idle=False)
    assert fake.wait_entered.wait(timeout=2.0)

    fake.state = "idle"
    fake.allow_idle.set()
    assert second_sent.wait(timeout=3.0)

    assert len(fake.sent) == 2
    assert fake.sent[0]["text"] == "msg-a\n\n---\n\nmsg-b"
    assert fake.sent[1]["text"] == "msg-concurrent"


@pytest.mark.unit
def test_translate_hc_status_notification_supports_nested_and_flat_payloads() -> None:
    run_id = RunId("run_hc_status")
    nested_working = _translate_hc_notification(
        run_id,
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "seq": 2,
                "terminal": "t1",
                "type": "status",
                "data": {"records": {}, "reported": True, "status": {"state": "working"}},
            },
        },
    )
    assert nested_working is not None
    assert nested_working.kind is SessionEventKind.STATUS
    assert nested_working.state is SessionState.WORKING

    nested_blocked = _translate_hc_notification(
        run_id,
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "seq": 3,
                "terminal": "t1",
                "type": "status",
                "data": {
                    "records": {},
                    "reported": True,
                    "status": {"state": "blocked", "kind": "permission", "msg": "approve edit"},
                },
            },
        },
    )
    assert nested_blocked is not None
    assert nested_blocked.state is SessionState.BLOCKED
    assert nested_blocked.blocked_kind == "permission"
    assert nested_blocked.data["message"] == "approve edit"

    nested_cleared = _translate_hc_notification(
        run_id,
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "seq": 4,
                "terminal": "t1",
                "type": "status",
                "data": {"records": {}, "reported": True, "status": None},
            },
        },
    )
    assert nested_cleared is not None
    assert nested_cleared.state is None

    flat_idle = _translate_hc_notification(
        run_id,
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {
                "seq": 5,
                "terminal": "t1",
                "type": "status",
                "data": {"state": "idle"},
            },
        },
    )
    assert flat_idle is not None
    assert flat_idle.state is SessionState.IDLE


@pytest.mark.unit
def test_agent_nudge_is_non_blocking_when_session_is_working() -> None:
    from swarmh.adapters.harness_fake import FakeHarnessDriver
    from swarmh.core.daemon import SwarmDaemon
    from swarmh.core.domain import (
        Actor,
        ActorKind,
        CommandId,
        Envelope,
        EnvelopeId,
        PrimitiveMode,
    )

    fake = _FakeHcClient()
    adapter = HcSessionAdapter(client=fake)  # type: ignore[arg-type]
    daemon = SwarmDaemon(
        storage=None,
        session_port=adapter,
        drivers={"fake": FakeHarnessDriver("fake")},
        monitor_staleness=False,
    )
    run_id = RunId("run_nonblocking_nudge")
    try:
        user = Actor(kind=ActorKind.USER, id="u1")
        daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId("e1"),
                command_id=CommandId("c1"),
                run_id=run_id,
                actor=user,
                mode=PrimitiveMode.COMMAND,
                primitive="run.create",
                params={"aim": "non-blocking nudge", "approval_mode": "autonomous"},
            )
        )
        # Bind a pre-existing working terminal so spawn doesn't need terminal.run.
        daemon.agent_manager.rebind_session(run_id, "neon", "t1")
        # Register neon in roster via state/spawn using a stubbed terminal.run.
        orig_call = fake.call

        def _call_with_run(method: str, params: Mapping[str, Any] | None = None, **kw: Any) -> Any:
            if method == "terminal.run":
                return {"address": "t1"}
            return orig_call(method, params, **kw)

        fake.call = _call_with_run  # type: ignore[method-assign]
        daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId("e2"),
                command_id=CommandId("c2"),
                run_id=run_id,
                actor=user,
                mode=PrimitiveMode.COMMAND,
                primitive="agent.spawn",
                params={"agent_id": "neon", "harness": "fake", "model": "default"},
            )
        )
        # Session is WORKING and allow_idle is NOT set: agent.nudge MUST return immediately!
        t0 = time.monotonic()
        reply = daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId("e3"),
                command_id=CommandId("c3"),
                run_id=run_id,
                actor=user,
                mode=PrimitiveMode.COMMAND,
                primitive="agent.nudge",
                params={"agent_id": "neon"},
            )
        )
        elapsed = time.monotonic() - t0
        assert reply.status.value == "accepted"
        assert elapsed < 1.0, f"agent.nudge blocked for {elapsed:.2f}s while session was working"
        assert fake.wait_entered.wait(timeout=2.0)

        # Once the turn finishes, the queued nudge is delivered cleanly.
        fake.state = "idle"
        fake.allow_idle.set()
        assert fake.send_done.wait(timeout=2.0)
        assert len(fake.sent) == 1
    finally:
        fake.allow_idle.set()
        daemon.close()
