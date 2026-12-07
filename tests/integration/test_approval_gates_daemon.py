"""Approval gates wired into swarmd: real timer loop and restart recovery (M8-T5)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from swarm_harness.core.daemon.serve import LocalSwarmd
from swarm_harness.core.domain import Actor, ActorKind
from swarm_harness.sdk import SwarmClient

RUN = "run_gates_01"
AGENT_TOKEN = "agent-secret"


def _start(state: Path) -> LocalSwarmd:
    return LocalSwarmd(
        state,
        session="fake",
        extra_principals={AGENT_TOKEN: Actor(kind=ActorKind.SWARM_AGENT, id="bo")},
    ).start()


def _client(swarmd: LocalSwarmd, token: str | None = None) -> SwarmClient:
    secret = token or (swarmd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
    return SwarmClient.connect_unix(str(swarmd.paths.socket), token=secret, timeout=10)


@pytest.mark.integration
def test_supervised_timeout_fires_from_the_daemon_timer_loop(tmp_path: Path) -> None:
    swarmd = _start(tmp_path / "state")
    loop = threading.Thread(target=swarmd.run_until_stopped, daemon=True)
    loop.start()
    try:
        with _client(swarmd) as user, _client(swarmd, AGENT_TOKEN) as agent:
            user.submit(RUN, "run.create", {"aim": "timeout", "approval_mode": "supervised"})
            user.submit(RUN, "approval.configure", {"auto_approve_after_seconds": 0.3})
            sub = user.subscribe(RUN)
            pending = agent.submit(RUN, "topology.reconfigure", {"graph": "mesh"})
            assert pending["status"] == "pending_approval"
            seen: list[str] = []
            deadline = time.monotonic() + 5
            while "approval.executed" not in seen and time.monotonic() < deadline:
                seen.append(sub.next(timeout=5)["type"])
            assert seen[-3:] == ["approval.granted", "topology.reconfigured", "approval.executed"]
    finally:
        swarmd.close()
        loop.join(timeout=5)


@pytest.mark.integration
def test_a_grant_lost_to_a_crash_is_executed_on_restart(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = _start(state)
    with _client(first) as user, _client(first, AGENT_TOKEN) as agent:
        user.submit(RUN, "run.create", {"aim": "crash", "approval_mode": "supervised"})
        pending = agent.submit(RUN, "topology.reconfigure", {"graph": "mesh"})
        # Crash between the grant's commit and the approved command's execution.
        first.daemon.bus.execute_approved = lambda *a, **k: None  # type: ignore[method-assign]
        user.submit(RUN, "approval.grant", {"command_id": pending["command_id"]})
        assert user.read_events(RUN)[-1]["type"] == "approval.granted"
    first.close()

    second = _start(state)
    try:
        report = second.daemon.last_startup_report
        assert report is not None
        assert f"approval:{pending['command_id']}" in report.recovered_runs[RUN].resumed  # type: ignore[index]
        with _client(second) as user:
            types = [e["type"] for e in user.read_events(RUN)]
            assert types.count("topology.reconfigured") == 1
            assert types[-1] == "approval.executed"
            snap = user.snapshot(RUN)["projections"]
            assert snap["run_state"]["approved_approvals"] == {}
            assert snap["topology"]["graph"] == "mesh"
    finally:
        second.close()
