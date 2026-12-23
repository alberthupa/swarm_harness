"""Local-socket JSON-RPC gateway end to end (M8-T1, arch §14, ADR 0017).

A real `swarmhd` (SQLite storage, fake sessions) on a Unix socket; real `SwarmClient`s.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.sdk import RpcError, SwarmClient
from swarmh.sdk.wire import UNAUTHENTICATED

RUN = "run_gw_01"


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake").start()
    yield server
    server.close()


def _token(swarmhd: LocalSwarmd, name: str) -> str:
    return (swarmhd.paths.tokens / name).read_text(encoding="utf-8").strip()


def _client(swarmhd: LocalSwarmd, token: str = "user.token") -> SwarmClient:
    return SwarmClient.connect_unix(
        str(swarmhd.paths.socket), token=_token(swarmhd, token), timeout=10
    )


def _post(client: SwarmClient, n: int) -> list[dict[str, Any]]:
    return [
        client.submit(
            RUN, "hypothesis.add", {"hypothesis_id": f"h{n}_{i}", "statement": f"idea {i}"}
        )
        for i in range(3)
    ]


@pytest.mark.integration
def test_every_method_but_hello_requires_a_token(swarmhd: LocalSwarmd) -> None:
    raw = SwarmClient.connect_unix(str(swarmhd.paths.socket), timeout=10)
    try:
        # The registry is public (it is the same data the CLI ships with).
        assert raw.describe_registry()["primitives"]
        with pytest.raises(RpcError) as exc:
            raw.submit(RUN, "run.create", {"aim": "x"})
        assert exc.value.code == UNAUTHENTICATED
        with pytest.raises(RpcError) as exc:
            raw.hello("not-a-token")
        assert exc.value.code == UNAUTHENTICATED
    finally:
        raw.close()


@pytest.mark.integration
def test_actor_comes_from_the_token_not_the_envelope(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd, "operator.token") as op:
        assert op.actor == {"kind": "operator", "id": "operator"}
        envelope = op.envelope(RUN, "run.create", {"aim": "spoof"})
        envelope["actor"] = {"kind": "user", "id": "root"}  # ignored by swarmhd
        reply = op.submit_envelope(envelope)
    assert reply["status"] == "accepted"
    assert reply["events"][0]["actor"] == {"kind": "operator", "id": "operator"}


@pytest.mark.integration
def test_validation_errors_are_typed_and_nothing_is_logged(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd) as user:
        user.submit(RUN, "run.create", {"aim": "validate"})
        bad = user.envelope(RUN, "topology.reconfigure", {"graph": 3})
        preview = user.validate(bad)
        assert preview["valid"] is False
        assert preview["error"] == "InvalidParamsError"
        with pytest.raises(RpcError) as exc:
            user.submit_envelope(bad)
        assert exc.value.data == {"error": "InvalidParamsError"}
        with pytest.raises(RpcError):
            user.submit(RUN, "no.such.primitive", {})
        assert [e["type"] for e in user.read_events(RUN)] == [
            "run.created",
            "rsi.advice.recorded",
        ]


@pytest.mark.integration
def test_fresh_attach_returns_snapshot_then_live_events(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd) as user:
        user.submit(RUN, "run.create", {"aim": "attach"})
        _post(user, 1)
        sub = user.subscribe(RUN)
        assert sub.snapshot is not None
        assert sub.snapshot_seq == 5
        assert sub.snapshot["run_state"]["aim"] == "attach"
        assert sub.snapshot == user.snapshot(RUN)["projections"]
        assert sub.drain() == []

        _post(user, 2)
        live = [sub.next() for _ in range(3)]
        assert [e["seq"] for e in live] == [6, 7, 8]


@pytest.mark.integration
def test_reconnect_streams_missed_events_then_resumes_live(swarmhd: LocalSwarmd) -> None:
    writer = _client(swarmhd)
    writer.submit(RUN, "run.create", {"aim": "reconnect"})

    viewer = _client(swarmhd)
    sub = viewer.subscribe(RUN)
    _post(writer, 1)
    seen = [viewer_event["seq"] for viewer_event in (sub.next() for _ in range(3))]
    assert seen == [3, 4, 5]
    viewer.close()  # connection drops

    _post(writer, 2)  # seq 6..8 committed while the viewer is away
    _post(writer, 3)  # seq 9..11

    viewer = _client(swarmhd)
    resumed = viewer.subscribe(RUN, after_seq=seen[-1])
    assert resumed.snapshot is None
    missed = [resumed.next() for _ in range(6)]
    assert [e["seq"] for e in missed] == [6, 7, 8, 9, 10, 11]
    assert [e["event_id"] for e in missed] == [
        e["event_id"] for e in writer.read_events(RUN, after_seq=5)
    ]

    _post(writer, 4)
    live = [resumed.next() for _ in range(3)]
    assert [e["seq"] for e in live] == [12, 13, 14]
    assert resumed.drain() == []  # no duplicates
    viewer.close()
    writer.close()


@pytest.mark.integration
def test_rejected_and_pending_commands_reach_subscribers(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd) as user, _client(swarmhd, "operator.token") as op:
        user.submit(RUN, "run.create", {"aim": "audit", "approval_mode": "supervised"})
        sub = user.subscribe(RUN)
        reply = op.submit(RUN, "approval.configure", {"auto_approve_after_seconds": 1})
        assert reply["status"] == "rejected"
        event = sub.next()
        assert event["type"] == "primitive.rejected"
        assert event["payload"]["error_code"] == "actor_not_permitted"


@pytest.mark.integration
def test_unsubscribe_stops_the_stream(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd) as user:
        user.submit(RUN, "run.create", {"aim": "unsubscribe"})
        sub = user.subscribe(RUN)
        user.unsubscribe(sub)
        _post(user, 1)
        user.runs()  # a round trip after the posts: any push would have arrived first
        assert sub.drain() == []


@pytest.mark.integration
def test_runs_and_event_paging_queries(swarmhd: LocalSwarmd) -> None:
    with _client(swarmhd) as user:
        user.submit(RUN, "run.create", {"aim": "query"})
        _post(user, 1)
        runs = user.runs()
        assert runs == [
            {
                "run_id": RUN,
                "status": "draft",
                "aim": "query",
                "working_dir": None,
                "approval_mode": "supervised",
                "last_seq": 5,
                "pending_approvals": 0,
            }
        ]
        page = user.call("events.read", {"run_id": RUN, "after_seq": 1, "limit": 2})
        assert [e["seq"] for e in page["events"]] == [2, 3]
        assert page["last_seq"] == 5


@pytest.mark.integration
def test_state_survives_a_daemon_restart(tmp_path: Path) -> None:
    state = tmp_path / "state"
    first = LocalSwarmd(state, session="fake").start()
    with _client(first) as user:
        user.submit(RUN, "run.create", {"aim": "durable"})
        _post(user, 1)
    first.close()

    second = LocalSwarmd(state, session="fake").start()
    try:
        with _client(second) as user:
            sub = user.subscribe(RUN, after_seq=2)
            assert [sub.next()["seq"] for _ in range(2)] == [3, 4]
            assert user.snapshot(RUN)["projections"]["run_state"]["aim"] == "durable"
    finally:
        second.close()
