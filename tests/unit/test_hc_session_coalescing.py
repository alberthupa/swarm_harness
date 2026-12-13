"""Unit tests for HcSessionAdapter turn-gated send coalescing."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

import pytest

from swarmh.adapters.session_hc.adapter import HcSessionAdapter
from swarmh.core.domain import SessionNotReadyError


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
