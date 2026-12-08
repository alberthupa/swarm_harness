"""Loopback web endpoint + web cockpit sibling against a real swarmd (M11-T1/T2, ADR 0021).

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

from swarm_harness.adapters.control_websocket import LoopbackWebServer
from swarm_harness.clients.cli.main import main as swarm_main
from swarm_harness.clients.cli.main import web_endpoint
from swarm_harness.clients.tui import Cockpit
from swarm_harness.core.daemon.serve import LocalSwarmd, web_static_dir
from swarm_harness.sdk import RpcError, SwarmClient
from swarm_harness.sdk.wire import UNAUTHENTICATED

RUN = "run_web_01"


@pytest.fixture
def swarmd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake", web_port=0).start()
    yield server
    server.close()


def _token(swarmd: LocalSwarmd) -> str:
    return (swarmd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()


def _web(swarmd: LocalSwarmd, **kwargs: Any) -> SwarmClient:
    assert swarmd.web is not None
    return SwarmClient.connect_websocket(swarmd.web.ws_url, timeout=10, **kwargs)


def _unix(swarmd: LocalSwarmd) -> SwarmClient:
    return SwarmClient.connect_unix(str(swarmd.paths.socket), token=_token(swarmd), timeout=10)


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
    swarmd: LocalSwarmd, path: str, *, host: str | None = None
) -> tuple[int, dict[str, str], bytes]:
    assert swarmd.web is not None
    port = swarmd.web.port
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
def test_same_conversation_gives_same_answers_on_both_transports(swarmd: LocalSwarmd) -> None:
    with _unix(swarmd) as unix:
        unix.submit(RUN, "run.create", {"aim": "sibling transports"})
        unix.submit(RUN, "hypothesis.add", {"hypothesis_id": "h1", "statement": "s"})
    probe_env = {"run_id": RUN, "primitive": "run.pause", "params": {}}
    conversation: list[tuple[str, dict[str, Any]]] = [
        ("session.hello", {"token": _token(swarmd)}),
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
    for label, client in (("unix", _unix(swarmd)), ("web", _web(swarmd))):
        with client:
            answers[label] = [_strip_ids(client.call(m, p)) for m, p in conversation]
    assert answers["unix"] == answers["web"]


@pytest.mark.integration
def test_websocket_requires_hello_like_the_socket(swarmd: LocalSwarmd) -> None:
    with _web(swarmd) as client:
        with pytest.raises(RpcError) as exc:
            client.submit(RUN, "run.create", {"aim": "no token"})
        assert exc.value.code == UNAUTHENTICATED
        with pytest.raises(RpcError) as exc:
            client.hello("wrong-token")
        assert exc.value.code == UNAUTHENTICATED
        client.hello(_token(swarmd))
        assert client.submit(RUN, "run.create", {"aim": "now ok"})["status"] == "accepted"
    assert [r["run_id"] for r in _unix(swarmd).runs()] == [RUN]


@pytest.mark.integration
def test_stream_attach_and_exact_reconnect_over_websocket(swarmd: LocalSwarmd) -> None:
    with _unix(swarmd) as writer:
        writer.submit(RUN, "run.create", {"aim": "stream"})
        web = _web(swarmd, token=_token(swarmd))
        sub = web.subscribe(RUN)
        assert sub.snapshot_seq == 1
        assert sub.snapshot is not None and sub.snapshot["run_state"]["aim"] == "stream"
        for i in range(3):
            writer.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": "s"})
        seen = [sub.next()["seq"] for _ in range(3)]
        assert seen == [2, 3, 4]
        web.close()  # drop the browser

        for i in range(3, 6):  # events committed while it is away
            writer.submit(RUN, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": "s"})
        again = _web(swarmd, token=_token(swarmd))
        resumed = again.subscribe(RUN, after_seq=seen[-1])
        assert resumed.snapshot is None
        missed = [resumed.next()["seq"] for _ in range(3)]
        assert missed == [5, 6, 7]
        writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "live", "statement": "s"})
        assert resumed.next()["seq"] == 8
        again.close()


@pytest.mark.integration
def test_cockpit_tui_controller_runs_unchanged_over_websocket(swarmd: LocalSwarmd) -> None:
    """The strongest sibling check: the TUI's own controller, fed by a WebSocket client."""
    with _unix(swarmd) as writer:
        writer.submit(RUN, "run.create", {"aim": "tui over ws", "approval_mode": "manual"})
        cockpit = Cockpit(_web(swarmd, token=_token(swarmd)), RUN)
        cockpit.start()
        assert cockpit.vm.run_state["aim"] == "tui over ws"
        writer.submit(RUN, "hypothesis.add", {"hypothesis_id": "h1", "statement": "s"})
        for _ in range(200):
            cockpit.poll()
            if cockpit.vm.last_seq >= 2:
                break
            time.sleep(0.01)
        assert cockpit.vm.last_seq >= 2
        assert [line.type for line in cockpit.vm.feed][:2] == ["run.created", "hypothesis.added"]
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
def test_cross_site_origins_and_foreign_hosts_are_refused(swarmd: LocalSwarmd) -> None:
    assert swarmd.web is not None
    port = swarmd.web.port
    for origin in ("https://evil.example", "http://127.0.0.1:1", "null", f"http://evil:{port}"):
        with pytest.raises(ConnectionError, match="403"):
            SwarmClient.connect_websocket(swarmd.web.ws_url, origin=origin, timeout=5)
    for own in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
        with SwarmClient.connect_websocket(swarmd.web.ws_url, origin=own, timeout=5) as ok:
            assert ok.hello(_token(swarmd))["actor"]["kind"] == "user"
    # DNS rebinding: a page served under another name never gets an answer.
    assert _get(swarmd, "/", host=f"attacker.example:{port}")[0] == 403
    assert _get(swarmd, "/", host="127.0.0.1:1")[0] == 403


@pytest.mark.integration
def test_upgrade_requests_must_be_well_formed(swarmd: LocalSwarmd) -> None:
    assert swarmd.web is not None
    port = swarmd.web.port
    host = f"Host: 127.0.0.1:{port}\r\n"
    assert _http(port, f"GET /rpc HTTP/1.1\r\n{host}\r\n")[0] == 426
    no_key = f"GET /rpc HTTP/1.1\r\n{host}Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n\r\n"
    assert _http(port, no_key)[0] == 400
    assert _http(port, f"POST /rpc HTTP/1.1\r\n{host}\r\n")[0] == 405
    assert _http(port, "NONSENSE\r\n\r\n")[0] == 400


@pytest.mark.integration
def test_web_endpoint_binds_ipv4_loopback_only(swarmd: LocalSwarmd) -> None:
    for host in ("0.0.0.0", "192.168.1.10", "::1", "::"):
        with pytest.raises(ValueError, match="loopback"):
            LoopbackWebServer(swarmd.gateway, host=host)


# -- T2: static web cockpit --------------------------------------------------------------------


@pytest.mark.integration
def test_static_cockpit_is_served_read_only_with_a_strict_csp(swarmd: LocalSwarmd) -> None:
    status, headers, body = _get(swarmd, "/")
    assert status == 200
    assert body == (web_static_dir() / "index.html").read_bytes()
    assert headers["content-type"].startswith("text/html")
    csp = headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert f"ws://127.0.0.1:{swarmd.web.port if swarmd.web else 0}" in csp
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cache-control"] == "no-store"

    status, headers, body = _get(swarmd, "/app.js")
    assert status == 200 and "javascript" in headers["content-type"]
    assert body == (web_static_dir() / "app.js").read_bytes()
    assert _get(swarmd, "/style.css")[0] == 200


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
def test_static_server_refuses_anything_but_shipped_assets(swarmd: LocalSwarmd, path: str) -> None:
    assert _get(swarmd, path)[0] == 404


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
def test_swarm_web_prints_a_tokened_url_for_a_running_swarmd(swarmd: LocalSwarmd) -> None:
    out = io.StringIO()
    code = swarm_main(
        [
            "--state-dir",
            str(swarmd.paths.state_dir),
            "--no-autostart",
            "web",
            "--no-open",
            "--run",
            RUN,
        ],
        out=out,
    )
    assert code == 0
    assert swarmd.web is not None
    url = out.getvalue().strip()
    assert url.startswith(swarmd.web.url + "#token=")
    assert url.endswith(f"&run={RUN}")
    assert _token(swarmd) in url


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
