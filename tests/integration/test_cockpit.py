"""Cockpit TUI against a real swarmhd: stateless client over the API + stream (M8-T3)."""

from __future__ import annotations

import io
import socket
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from swarmh.clients.cli.main import main as swarm_main
from swarmh.clients.tui import Cockpit
from swarmh.clients.tui import app as tui_app
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.sdk import SwarmClient

RUN = "run_cockpit_01"
AGENT_TOKEN = "agent-secret"
READ_METHODS = {"events.subscribe", "events.read", "run.snapshot"}


class _RecordingClient(SwarmClient):
    """A real client that records every JSON-RPC method the cockpit uses."""

    calls: list[str]

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append(method)
        return super().call(method, params, timeout=timeout)


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={AGENT_TOKEN: Actor(kind=ActorKind.SWARM_AGENT, id="bo")},
    ).start()
    yield server
    server.close()


def _connect(swarmhd: LocalSwarmd, token: str | None = None) -> _RecordingClient:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(swarmhd.paths.socket))
    client = _RecordingClient(sock, timeout=10)
    client.calls = []
    secret = token or (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
    client.hello(secret)
    return client


def _wait_poll(cockpit: Cockpit, until_seq: int) -> None:
    for _ in range(200):
        cockpit.poll()
        if cockpit.vm.last_seq >= until_seq:
            return
        time.sleep(0.01)
    raise AssertionError(f"cockpit stuck at seq {cockpit.vm.last_seq}, wanted {until_seq}")


def _post(client: SwarmClient, n: int) -> None:
    for i in range(n):
        client.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": f"s{i}"})


@pytest.mark.integration
def test_cockpit_attaches_and_follows_the_run(swarmhd: LocalSwarmd) -> None:
    writer = _connect(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "watch me"})
    cockpit = Cockpit(_connect(swarmhd), RUN)
    cockpit.start()
    assert cockpit.vm.run_state["aim"] == "watch me"
    assert [line.type for line in cockpit.vm.feed] == [
        "run.created",
        "rsi.advice.recorded",
    ]  # backfill

    _post(writer, 20)
    _wait_poll(cockpit, 22)
    assert [line.seq for line in cockpit.vm.feed] == list(range(1, 23))
    assert len(cockpit.vm.projections["shared_state"]["hypotheses"]) == 20
    frame = cockpit.frame(100, 30)
    assert "watch me" in frame[2]


@pytest.mark.integration
def test_a_burst_of_events_costs_one_snapshot_per_frame(swarmhd: LocalSwarmd) -> None:
    writer = _connect(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "burst"})
    client = _connect(swarmhd)
    cockpit = Cockpit(client, RUN)
    cockpit.start()
    _post(writer, 30)
    sub = cockpit.subscription
    assert sub is not None
    deadline = time.monotonic() + 5
    while sub.events.qsize() < 30 and time.monotonic() < deadline:
        time.sleep(0.01)
    client.calls.clear()
    assert cockpit.poll() == 30
    assert client.calls == ["run.snapshot"]


@pytest.mark.integration
def test_palette_actions_are_primitives_through_the_bus(swarmhd: LocalSwarmd) -> None:
    user = _connect(swarmhd)
    user.submit(RUN, "run.create", {"aim": "approve from cockpit"})
    agent = _connect(swarmhd, AGENT_TOKEN)
    pending = agent.submit(RUN, "topology.reconfigure", {"graph": "mesh"})
    assert pending["status"] == "pending_approval"

    cockpit = Cockpit(user, RUN)
    cockpit.start()
    assert [cid for cid, _ in cockpit.vm.pending_approvals()] == [pending["command_id"]]
    reply = cockpit.execute("approve")
    assert reply is not None and reply["status"] == "accepted"
    _wait_poll(cockpit, user.read_events(RUN)[-1]["seq"])
    assert cockpit.vm.pending_approvals() == []
    assert cockpit.vm.phase()["topology"] == "mesh"

    assert cockpit.execute("topology.reconfigure colour=red") is None
    assert "no param 'colour'" in cockpit.vm.message
    # Every write the cockpit made was a command.submit; everything else was a read.
    assert set(user.calls) - READ_METHODS <= {"command.submit", "session.hello"}


@pytest.mark.integration
def test_reconnect_replays_missed_events_and_rebuilds_from_a_snapshot(
    swarmhd: LocalSwarmd,
) -> None:
    writer = _connect(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "flaky link"})
    cockpit = Cockpit(_connect(swarmhd), RUN, reconnect=lambda: _connect(swarmhd))
    cockpit.start()
    _post(writer, 3)
    _wait_poll(cockpit, 5)

    cockpit.client.close()  # the link drops
    writer.submit(RUN, "hypothesis.dismiss", {"hypothesis_id": "h0", "reason": "disproved"})
    cockpit.poll()  # notices, reconnects with after_seq=5
    assert cockpit.vm.connected
    _wait_poll(cockpit, 6)
    assert [line.seq for line in cockpit.vm.feed] == [1, 2, 3, 4, 5, 6]

    fresh = Cockpit(_connect(swarmhd), RUN)
    fresh.start()
    assert fresh.vm.projections == cockpit.vm.projections  # nothing lived only in the client


@pytest.mark.integration
def test_jump_in_hands_the_terminal_to_hc_attach_and_back(swarmhd: LocalSwarmd) -> None:
    writer = _connect(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "jump in"})
    seen: list[Sequence[str]] = []

    def runner(argv: Sequence[str]) -> int:
        seen.append(list(argv))
        _post(writer, 2)  # the run keeps going while the user is attached
        return 0

    cockpit = Cockpit(_connect(swarmhd), RUN, attach_runner=runner)
    cockpit.start()
    assert cockpit.jump_in() is None  # no agents yet
    snap = dict(cockpit.vm.projections)
    snap["roster"] = {
        "agents": {"bo": {"agent_id": "bo", "status": "working", "session_id": "hc_sess_9"}}
    }
    cockpit.vm.load_snapshot(snap, cockpit.vm.snapshot_seq)
    assert cockpit.jump_in() == 0
    assert seen == [["hc", "attach", "hc_sess_9"]]
    _wait_poll(cockpit, 4)  # detached: the view catches up, nothing lost
    assert [line.seq for line in cockpit.vm.feed] == [1, 2, 3, 4]


@pytest.mark.integration
def test_swarm_tui_entrypoint_wires_reconnect(
    swarmhd: LocalSwarmd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`swarmh tui RUN` (shipped path, minus curses) recovers from a dropped link (M8-check N1)."""
    writer = _connect(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "real entrypoint"})
    seen: dict[str, Any] = {}

    def drive(cockpit: Cockpit) -> int:  # stands in for the curses loop
        _wait_poll(cockpit, 2)
        cockpit.client.close()  # the link drops
        writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "h", "statement": "s"})
        cockpit.poll()
        seen["connected"] = cockpit.vm.connected
        _wait_poll(cockpit, 3)
        seen["feed"] = [line.seq for line in cockpit.vm.feed]
        return 0

    monkeypatch.setattr(tui_app, "_curses_loop", drive)
    argv = ["--state-dir", str(swarmhd.paths.state_dir), "--no-autostart", "tui", RUN]
    assert swarm_main(argv, out=io.StringIO()) == 0
    assert seen == {"connected": True, "feed": [1, 2, 3]}


@pytest.mark.integration
def test_draft_palette_starts_every_agent_with_bypass(swarmhd: LocalSwarmd) -> None:
    with _connect(swarmhd) as client:
        client.submit(RUN, "run.create", {"aim": "test the launch"})
        cockpit = Cockpit(client, RUN)
        cockpit.start()
        cockpit.execute("start --unknown")
        assert "unknown" in cockpit.vm.message
        cockpit.execute("start --bypass-permissions --agent alice:codex --agent bob:opencode")
        snap = client.snapshot(RUN)["projections"]
        agents = snap["control"]["configs"][-1]["agents"]
        assert [a["agent_id"] for a in agents] == ["alice", "bob"]
        assert all(a["options"]["permission_profile"] == "full_access" for a in agents)
        assert set(snap["roster"]["agents"]) == {"alice", "bob"}
