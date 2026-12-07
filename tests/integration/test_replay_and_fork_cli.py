"""M9-T5 client surfaces against a real swarmd: `swarm replay`, `swarm fork`, cockpit scrubbing."""

from __future__ import annotations

import io
import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from swarm_harness.clients.cli.main import main as swarm_main
from swarm_harness.clients.tui import Cockpit
from swarm_harness.core.daemon.serve import LocalSwarmd
from swarm_harness.sdk import RpcError, SwarmClient

RUN = "run_replay_cli"


@pytest.fixture
def swarmd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake").start()
    yield server
    server.close()


def _connect(swarmd: LocalSwarmd) -> SwarmClient:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(swarmd.paths.socket))
    client = SwarmClient(sock, timeout=10)
    client.hello((swarmd.paths.tokens / "user.token").read_text(encoding="utf-8").strip())
    return client


def _swarm(swarmd: LocalSwarmd, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    base = ["--state-dir", str(swarmd.paths.state_dir), "--no-autostart"]
    code = swarm_main([*base, *argv], out=out)
    return code, out.getvalue()


def _seed(client: SwarmClient) -> int:
    """A run with three hypotheses; returns the seq right after the second one."""
    client.submit(RUN, "run.create", {"aim": "replay me", "approval_mode": "autonomous"})
    for i in range(3):
        client.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": f"s{i}"})
    events = client.read_events(RUN)
    return int(next(e["seq"] for e in events if e["payload"].get("hypothesis_id") == "h1"))


@pytest.mark.integration
def test_swarm_replay_shows_the_run_as_of_any_seq(swarmd: LocalSwarmd) -> None:
    client = _connect(swarmd)
    at = _seed(client)

    code, text = _swarm(swarmd, "replay", RUN, "--at-seq", str(at))
    assert code == 0
    assert f"{RUN} @ seq {at}/" in text
    assert "hypothesis.added" in text
    assert "changed  " in text and "shared_state" in text

    code, text = _swarm(swarmd, "replay", RUN, "--at-seq", str(at), "--projection", "shared_state")
    assert code == 0
    assert sorted(json.loads(text)["hypotheses"]) == ["h0", "h1"]

    code, text = _swarm(swarmd, "--json", "replay", RUN, "--timeline")
    assert code == 0
    assert [m["type"] for m in json.loads(text)] == ["run.created"]

    code, _ = _swarm(swarmd, "replay", RUN, "--at-seq", "999")
    assert code == 2
    with pytest.raises(RpcError, match="at_seq must be in"):
        client.replay(RUN, at_seq=999)
    with pytest.raises(RpcError, match="no events"):
        client.replay("run_nope")
    client.close()


@pytest.mark.integration
def test_swarm_fork_applies_primitives_to_a_child_seeded_at_seq(swarmd: LocalSwarmd) -> None:
    client = _connect(swarmd)
    at = _seed(client)

    code, text = _swarm(
        swarmd,
        "fork",
        RUN,
        "--at-seq",
        str(at),
        "--child-run-id",
        "run_replay_cli_b",
        "--apply",
        "hypothesis.add hypothesis_id=alt statement='the other branch'",
        "--apply",
        "decision.switch protocol=majority",
    )
    assert code == 0, text
    assert text.splitlines()[0] == "run_replay_cli_b"

    child = client.snapshot("run_replay_cli_b")["projections"]
    deadline = time.monotonic() + 5
    while "alt" not in child["shared_state"]["hypotheses"] and time.monotonic() < deadline:
        time.sleep(0.02)
        child = client.snapshot("run_replay_cli_b")["projections"]
    # Reproduces the parent at `at` (h0, h1 but not h2) and diverges by the applied primitives.
    assert sorted(child["shared_state"]["hypotheses"]) == ["alt", "h0", "h1"]
    assert child["run_state"]["decision_protocol"] == "majority"
    lineage = child["run_state"]["lineage"]
    assert (lineage["parent_run_id"], lineage["forked_at_seq"]) == (RUN, at)
    parent = client.snapshot(RUN)["projections"]
    assert sorted(parent["shared_state"]["hypotheses"]) == ["h0", "h1", "h2"]
    assert [c["child_run_id"] for c in parent["run_state"]["lineage"]["children"]] == [
        "run_replay_cli_b"
    ]

    code, text = _swarm(swarmd, "replay", "run_replay_cli_b")
    assert f"lineage  parent={RUN}@{at}" in text

    code, _ = _swarm(swarmd, "fork", RUN, "--at-seq", "1", "--apply", "no.such thing=1")
    assert code == 2
    client.close()


@pytest.mark.integration
def test_cockpit_scrubs_back_and_returns_live(swarmd: LocalSwarmd) -> None:
    writer = _connect(swarmd)
    _seed(writer)
    cockpit = Cockpit(_connect(swarmd), RUN)
    cockpit.start()
    last = cockpit.vm.last_seq
    assert len(cockpit.vm.projections["shared_state"]["hypotheses"]) == 3

    cockpit.scrub_landmark(-1)  # back to run.created
    assert cockpit.vm.scrub_seq == 1
    assert cockpit.vm.projections["shared_state"]["hypotheses"] == {}
    cockpit.scrub_step(1)
    assert cockpit.vm.scrub_seq == 2
    assert f"REPLAY 2/{last}" in cockpit.frame(120, 30)[0]

    # The live run keeps going; scrubbing holds the panels but the feed follows.
    writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "h9", "statement": "late"})
    for _ in range(200):
        cockpit.poll()
        if cockpit.vm.last_seq > last:
            break
        time.sleep(0.01)
    assert cockpit.vm.last_seq > last
    assert cockpit.vm.scrub_seq == 2
    assert "h9" not in cockpit.vm.projections["shared_state"]["hypotheses"]

    cockpit.go_live()
    assert "h9" in cockpit.vm.projections["shared_state"]["hypotheses"]
    assert cockpit.vm.scrub_seq is None
