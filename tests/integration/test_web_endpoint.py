"""Loopback web endpoint + web cockpit sibling against a real swarmhd (M11-T1/T2, ADR 0021).

The web client is a *sibling* of the TUI: both talk to the same gateway with the same
JSON-RPC messages. These tests pin that down from three sides: the same conversation gives
the same answers over the Unix socket and the WebSocket; the cockpit TUI's own controller runs
unchanged over the WebSocket; and the browser's static page only calls methods the gateway
serves (see `tests/arch/test_web_client.py`).
"""

from __future__ import annotations

import io
import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.control_websocket import LoopbackWebServer
from swarmh.clients.cli.main import main as swarm_main
from swarmh.clients.cli.main import web_endpoint
from swarmh.clients.tui import Cockpit
from swarmh.core.daemon.serve import LocalSwarmd, web_static_dir
from swarmh.sdk import RpcError, SwarmClient
from swarmh.sdk.wire import UNAUTHENTICATED

RUN = "run_web_01"


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake", web_port=0).start()
    yield server
    server.close()


def _token(swarmhd: LocalSwarmd) -> str:
    return (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()


def _web(swarmhd: LocalSwarmd, **kwargs: Any) -> SwarmClient:
    assert swarmhd.web is not None
    return SwarmClient.connect_websocket(swarmhd.web.ws_url, timeout=10, **kwargs)


def _unix(swarmhd: LocalSwarmd) -> SwarmClient:
    return SwarmClient.connect_unix(str(swarmhd.paths.socket), token=_token(swarmhd), timeout=10)


def _http(port: int, head: str) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(head.encode("latin-1"))
        data = bytearray()
        while chunk := sock.recv(65536):
            data += chunk
    raw_head, _, body = bytes(data).partition(b"\r\n\r\n")
    status, *lines = raw_head.decode("latin-1").split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines)}
    return int(status.split(" ")[1]), headers, body


def _get(
    swarmhd: LocalSwarmd, path: str, *, host: str | None = None
) -> tuple[int, dict[str, str], bytes]:
    assert swarmhd.web is not None
    port = swarmhd.web.port
    return _http(port, f"GET {path} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\n\r\n")


def _strip_ids(value: Any) -> Any:
    """Normalize per-connection ids so two transports' answers compare equal."""
    if isinstance(value, dict):
        return {
            k: _strip_ids(v)
            for k, v in value.items()
            if k not in {"subscription_id", "envelope_id", "command_id", "event_ids"}
        }
    if isinstance(value, list):
        return [_strip_ids(v) for v in value]
    return value


# -- T1: same messages, same answers --------------------------------------------------------


@pytest.mark.integration
def test_same_conversation_gives_same_answers_on_both_transports(swarmhd: LocalSwarmd) -> None:
    with _unix(swarmhd) as unix:
        unix.submit(RUN, "run.create", {"aim": "sibling transports"})
        unix.submit(RUN, "hypothesis.add", {"hypothesis_id": "h1", "statement": "s"})
    probe_env = {"run_id": RUN, "primitive": "run.pause", "params": {}}
    conversation: list[tuple[str, dict[str, Any]]] = [
        ("session.hello", {"token": _token(swarmhd)}),
        ("registry.describe", {}),
        ("runs.list", {}),
        ("run.snapshot", {"run_id": RUN}),
        ("events.read", {"run_id": RUN, "after_seq": 0}),
        ("run.timeline", {"run_id": RUN, "landmarks_only": False}),
        ("run.replay", {"run_id": RUN, "at_seq": 1}),
        ("command.validate", {"envelope": probe_env}),
        ("events.subscribe", {"run_id": RUN}),
        ("tools/list", {}),
    ]
    answers: dict[str, list[Any]] = {}
    for label, client in (("unix", _unix(swarmhd)), ("web", _web(swarmhd))):
        with client:
            answers[label] = [_strip_ids(client.call(m, p)) for m, p in conversation]
    assert answers["unix"] == answers["web"]


@pytest.mark.integration
def test_websocket_requires_hello_like_the_socket(swarmhd: LocalSwarmd) -> None:
    with _web(swarmhd) as client:
        with pytest.raises(RpcError) as exc:
            client.submit(RUN, "run.create", {"aim": "no token"})
        assert exc.value.code == UNAUTHENTICATED
        with pytest.raises(RpcError) as exc:
            client.hello("wrong-token")
        assert exc.value.code == UNAUTHENTICATED
        client.hello(_token(swarmhd))
        assert client.submit(RUN, "run.create", {"aim": "now ok"})["status"] == "accepted"
    assert [r["run_id"] for r in _unix(swarmhd).runs()] == [RUN]


@pytest.mark.integration
def test_stream_attach_and_exact_reconnect_over_websocket(swarmhd: LocalSwarmd) -> None:
    with _unix(swarmhd) as writer:
        writer.submit(RUN, "run.create", {"aim": "stream"})
        web = _web(swarmhd, token=_token(swarmhd))
        sub = web.subscribe(RUN)
        assert sub.snapshot_seq == 2
        assert sub.snapshot is not None and sub.snapshot["run_state"]["aim"] == "stream"
        for i in range(3):
            writer.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": "s"})
        seen = [sub.next()["seq"] for _ in range(3)]
        assert seen == [3, 4, 5]
        web.close()  # drop the browser

        for i in range(3, 6):  # events committed while it is away
            writer.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": "s"})
        again = _web(swarmhd, token=_token(swarmhd))
        resumed = again.subscribe(RUN, after_seq=seen[-1])
        assert resumed.snapshot is None
        missed = [resumed.next()["seq"] for _ in range(3)]
        assert missed == [6, 7, 8]
        writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "live", "statement": "s"})
        assert resumed.next()["seq"] == 9
        again.close()


@pytest.mark.integration
def test_cockpit_tui_controller_runs_unchanged_over_websocket(swarmhd: LocalSwarmd) -> None:
    """The strongest sibling check: the TUI's own controller, fed by a WebSocket client."""
    with _unix(swarmhd) as writer:
        writer.submit(RUN, "run.create", {"aim": "tui over ws", "approval_mode": "manual"})
        cockpit = Cockpit(_web(swarmhd, token=_token(swarmhd)), RUN)
        cockpit.start()
        assert cockpit.vm.run_state["aim"] == "tui over ws"
        writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "h1", "statement": "s"})
        for _ in range(200):
            cockpit.poll()
            if cockpit.vm.last_seq >= 3:
                break
            time.sleep(0.01)
        assert cockpit.vm.last_seq >= 3
        assert [line.type for line in cockpit.vm.feed][:3] == [
            "run.created",
            "rsi.advice.recorded",
            "hypothesis.added",
        ]
        cockpit.client.close()


@pytest.mark.integration
def test_shutdown_over_websocket_is_user_only_and_replies_first(tmp_path: Path) -> None:
    server = LocalSwarmd(tmp_path / "s", session="fake", web_port=0).start()
    try:
        operator = (server.paths.tokens / "operator.token").read_text(encoding="utf-8").strip()
        with _web(server, token=operator) as op, pytest.raises(RpcError) as exc:
            op.call("daemon.shutdown")
        assert exc.value.code == UNAUTHENTICATED
        with _web(server, token=_token(server)) as user:
            assert user.call("daemon.shutdown") == {"stopping": True}
    finally:
        server.close()


# -- T1: browser hardening ---------------------------------------------------------------------


@pytest.mark.integration
def test_cross_site_origins_and_foreign_hosts_are_refused(swarmhd: LocalSwarmd) -> None:
    assert swarmhd.web is not None
    port = swarmhd.web.port
    for origin in ("https://evil.example", "http://127.0.0.1:1", "null", f"http://evil:{port}"):
        with pytest.raises(ConnectionError, match="403"):
            SwarmClient.connect_websocket(swarmhd.web.ws_url, origin=origin, timeout=5)
    for own in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
        with SwarmClient.connect_websocket(swarmhd.web.ws_url, origin=own, timeout=5) as ok:
            assert ok.hello(_token(swarmhd))["actor"]["kind"] == "user"
    # DNS rebinding: a page served under another name never gets an answer.
    assert _get(swarmhd, "/", host=f"attacker.example:{port}")[0] == 403
    assert _get(swarmhd, "/", host="127.0.0.1:1")[0] == 403


@pytest.mark.integration
def test_upgrade_requests_must_be_well_formed(swarmhd: LocalSwarmd) -> None:
    assert swarmhd.web is not None
    port = swarmhd.web.port
    host = f"Host: 127.0.0.1:{port}\r\n"
    assert _http(port, f"GET /rpc HTTP/1.1\r\n{host}\r\n")[0] == 426
    no_key = f"GET /rpc HTTP/1.1\r\n{host}Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n\r\n"
    assert _http(port, no_key)[0] == 400
    assert _http(port, f"POST /rpc HTTP/1.1\r\n{host}\r\n")[0] == 405
    assert _http(port, "NONSENSE\r\n\r\n")[0] == 400


@pytest.mark.integration
def test_web_endpoint_binds_ipv4_loopback_only(swarmhd: LocalSwarmd) -> None:
    for host in ("0.0.0.0", "192.168.1.10", "::1", "::"):
        with pytest.raises(ValueError, match="loopback"):
            LoopbackWebServer(swarmhd.gateway, host=host)


@pytest.mark.integration
def test_run_plan_resolves_a_launch_like_swarm_start_and_a_web_client_can_run_it(
    swarmhd: LocalSwarmd,
) -> None:
    """The browser launches a run with the plan swarmhd resolves: the CLI's primitives, in order."""
    yaml_doc = "count: 2\nharness: codex\ncontrol_policy: none\n"
    with _web(swarmhd, token=_token(swarmhd)) as web:
        plan = web.plan_start(
            run_id=RUN,
            aim="plan me",
            working_dir="/w",
            config_text=yaml_doc,
            overrides={"bypass_permissions": True},
        )
        assert all(
            a["options"]["permission_profile"] == "full_access" for a in plan["config"]["agents"]
        )
        assert plan["statement"] == "plan me"
        assert [a["agent_id"] for a in plan["config"]["agents"]] == ["codex-1", "codex-2"]
        choices = plan["choices"]
        assert {"codex", "opencode"} <= set(choices["harnesses"])
        assert "mesh" in choices["topologies"] and "majority" in choices["decisions"]
        assert "peer_review" in choices["interactions"]
        assert "rule_table" in choices["control_policies"]
        assert choices["default_working_dir"] == str(swarmhd.paths.state_dir.parent)
        assert web.runs() == [], "planning creates and changes nothing"
        with pytest.raises(RpcError) as exc:
            web.plan_start(run_id=RUN, overrides={"count": 0})
        assert exc.value.code == -32602

        mode = {"approval_mode": "autonomous"}
        assert web.submit(RUN, "run.create", {"aim": "plan me", **mode})["status"] == "accepted"
        statement = {"statement": plan["statement"]}
        assert web.submit(RUN, "objective.propose", statement)["status"] == "accepted"
        assert web.submit(RUN, "config.propose", plan["config"])["status"] == "accepted"
        control = web.snapshot(RUN)["projections"]["control"]
        if control["approved_objective_revision"] != 1:
            web.submit(RUN, "objective.approve", {"revision": 1})
        if control["approved_config_revision"] != 1:
            web.submit(RUN, "config.approve", {"revision": 1})
        snap = web.snapshot(RUN)["projections"]
        assert sorted(snap["roster"]["agents"]) == ["codex-1", "codex-2"]
        assert snap["control"]["control_policy"] is None
        assert web.runs()[0]["working_dir"] is None  # run.create named none


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["supervised", "autonomous"])
def test_restarted_swarmd_ends_runs_whose_agent_sessions_are_all_gone(
    tmp_path: Path, mode: str
) -> None:
    """Fake sessions die with the daemon: after a restart the run is aborted, not "running"."""
    state = tmp_path / "state"
    first = LocalSwarmd(state, session="fake").start()
    try:
        with SwarmClient.connect_unix(
            str(first.paths.socket), token=_token(first), timeout=10
        ) as user:
            plan = user.plan_start(run_id=RUN, aim="orphan me", overrides={"count": 2})
            # In either mode: an autonomous run must not get its whole roster re-spawned.
            user.submit(RUN, "run.create", {"aim": "orphan me", "approval_mode": mode})
            user.submit(RUN, "objective.propose", {"statement": plan["statement"]})
            user.submit(RUN, "config.propose", plan["config"])
            control = user.snapshot(RUN)["projections"]["control"]
            if control["approved_objective_revision"] != 1:
                user.submit(RUN, "objective.approve", {"revision": 1})
            if control["approved_config_revision"] != 1:
                user.submit(RUN, "config.approve", {"revision": 1})
            user.submit("run_draft", "run.create", {"aim": "never started"})
            assert user.snapshot(RUN)["projections"]["run_state"]["status"] == "running"
    finally:
        first.close()

    second = LocalSwarmd(state, session="fake").start()
    try:
        with SwarmClient.connect_unix(
            str(second.paths.socket), token=_token(second), timeout=10
        ) as user:
            state_now = user.snapshot(RUN)["projections"]["run_state"]
            assert (state_now["status"], state_now["outcome"]) == ("terminated", "aborted")
            assert "restart" in state_now["termination_reason"]
            events = [e["type"] for e in user.read_events(RUN)]
            assert "agent.restarted" not in events
            draft = user.snapshot("run_draft")["projections"]["run_state"]
            assert draft["status"] != "terminated", "a run with no agents yet is left alone"
    finally:
        second.close()


# -- T2: static web cockpit --------------------------------------------------------------------


@pytest.mark.integration
def test_static_cockpit_is_served_read_only_with_a_strict_csp(swarmhd: LocalSwarmd) -> None:
    status, headers, body = _get(swarmhd, "/")
    assert status == 200
    assert body == (web_static_dir() / "index.html").read_bytes()
    assert headers["content-type"].startswith("text/html")
    csp = headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert f"ws://127.0.0.1:{swarmhd.web.port if swarmhd.web else 0}" in csp
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"

    status, headers, body = _get(swarmhd, "/app.js")
    assert status == 200 and "javascript" in headers["content-type"]
    assert body == (web_static_dir() / "app.js").read_bytes()
    assert _get(swarmhd, "/style.css")[0] == 200


@pytest.mark.integration
@pytest.mark.parametrize(
    "path",
    [
        "/../serve.py",
        "/%2e%2e/web/__init__.py",
        "/./index.html",
        "//etc/passwd",
        "/__init__.py",
        "/missing.js",
        "/static/../../../pyproject.toml",
        "/..\\..\\index.html",
    ],
)
def test_static_server_refuses_anything_but_shipped_assets(swarmhd: LocalSwarmd, path: str) -> None:
    assert _get(swarmhd, path)[0] == 404


@pytest.mark.integration
def test_web_info_file_is_published_and_removed(tmp_path: Path) -> None:
    server = LocalSwarmd(tmp_path / "s", session="fake", web_port=0).start()
    info_path = server.paths.web_info
    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert server.web is not None
    assert info["url"] == server.web.url and info["ws_url"] == server.web.ws_url
    assert "token" not in json.dumps(info)  # no secret outside tokens/
    assert web_endpoint(str(server.paths.state_dir)) == info
    server.close()
    assert not info_path.exists()


@pytest.mark.integration
def test_swarm_web_prints_a_tokened_url_for_a_running_swarmd(swarmhd: LocalSwarmd) -> None:
    out = io.StringIO()
    code = swarm_main(
        [
            "--state-dir",
            str(swarmhd.paths.state_dir),
            "--no-autostart",
            "web",
            "--no-open",
            "--run",
            RUN,
        ],
        out=out,
    )
    assert code == 0
    assert swarmhd.web is not None
    url = out.getvalue().strip()
    assert url.startswith(swarmhd.web.url + "#token=")
    assert url.endswith(f"&run={RUN}")
    assert _token(swarmhd) in url


@pytest.mark.integration
def test_swarm_web_explains_a_swarmd_without_web(tmp_path: Path, capsys: Any) -> None:
    server = LocalSwarmd(tmp_path / "s", session="fake").start()
    try:
        code = swarm_main(
            ["--state-dir", str(server.paths.state_dir), "--no-autostart", "web", "--no-open"],
            out=io.StringIO(),
        )
        assert code == 2
        assert "without its web endpoint" in capsys.readouterr().err
    finally:
        server.close()
