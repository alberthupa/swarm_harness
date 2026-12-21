"""Contract tests for the agent-side stdio MCP bridge `swarmh-mcp` (BACKLOG-1 §E, §G.2)."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarmh.clients.agent_tool import BRIEF_TOOL_NAME, AgentMcpServer
from swarmh.clients.agent_tool import main as bridge_main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.sdk import SwarmClient

RUN = "run_mcp_bridge_01"


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    agent_token = "tok-agent-ada"
    server = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="ada")},
    ).start()
    (server.paths.tokens / "agents").mkdir(parents=True, exist_ok=True)
    (server.paths.tokens / "agents" / "ada.token").write_text(agent_token, encoding="utf-8")
    yield server
    server.close()


def _rpc_roundtrip(server: AgentMcpServer, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stdin = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    stdout = io.StringIO()
    server.serve(stdin, stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


@pytest.mark.contract
def test_agent_mcp_bridge_initializes_lists_projected_tools_and_submits_as_agent(
    swarmhd: LocalSwarmd,
) -> None:
    user_token = (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
    with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
        uclient.submit(
            RUN,
            "run.create",
            {"aim": "verify mcp bridge", "approval_mode": "autonomous"},
        )

    agent_token = (
        (swarmhd.paths.tokens / "agents" / "ada.token").read_text(encoding="utf-8").strip()
    )
    with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=agent_token) as aclient:
        bridge = AgentMcpServer(aclient, run_id=RUN, agent_id="ada")
        replies = _rpc_roundtrip(
            bridge,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "hypothesis_add",
                        "arguments": {
                            "params": {"hypothesis_id": "hyp-ada-1", "statement": "MCP works"}
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "run_snapshot", "arguments": {}},
                },
            ],
        )

    assert len(replies) == 4
    init_res = replies[0]["result"]
    assert init_res["serverInfo"]["name"] == "swarmh-mcp"
    assert "END YOUR TURN" in init_res["instructions"]

    tool_names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"hypothesis_add", "candidate_publish", "run_snapshot", BRIEF_TOOL_NAME} <= tool_names
    # Primitives denied to swarm_agent in primitives.yaml are never exposed even in autonomous mode.
    assert "approval_grant" not in tool_names
    assert "lock_set" not in tool_names

    hyp_call = replies[2]["result"]
    assert hyp_call["isError"] is False
    assert hyp_call["structuredContent"]["status"] == "accepted"
    assert hyp_call["structuredContent"]["events"][0]["actor"] == {
        "kind": "swarm_agent",
        "id": "ada",
    }

    snap_call = replies[3]["result"]
    assert snap_call["isError"] is False
    hyps = snap_call["structuredContent"]["projections"]["shared_state"]["hypotheses"]
    assert "hyp-ada-1" in hyps


@pytest.mark.contract
def test_agent_mcp_bridge_exits_nonzero_when_socket_unreachable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = tmp_path / "missing_state"
    (state / "tokens").mkdir(parents=True)
    (state / "tokens" / "ada.token").write_text("secret", encoding="utf-8")

    code = bridge_main(
        ["--state-dir", str(state), "--token", "ada.token", "--run-id", RUN, "--agent-id", "ada"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "swarmh-mcp:" in err
    assert len(err.strip().splitlines()) == 1


@pytest.mark.contract
def test_agent_mcp_bridge_reconnects_after_daemon_restart(tmp_path: Path) -> None:
    state_dir = tmp_path / "state_restart"
    agent_token = "tok-agent-ada"
    principals = {agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="ada")}

    srv1 = LocalSwarmd(state_dir, session="fake", extra_principals=principals).start()
    user_token = (srv1.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
    with SwarmClient.connect_unix(str(srv1.paths.socket), token=user_token) as uclient:
        uclient.submit(RUN, "run.create", {"aim": "survive restart", "approval_mode": "autonomous"})

    def _connect() -> SwarmClient:
        return SwarmClient.connect_unix(str(srv1.paths.socket), token=agent_token)

    bridge = AgentMcpServer(
        _connect(),
        run_id=RUN,
        agent_id="ada",
        reconnect=_connect,
        max_attempts=4,
        retry_backoff_s=0.02,
    )
    try:
        r1 = bridge.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "hypothesis_add",
                    "arguments": {"params": {"hypothesis_id": "h1", "statement": "before restart"}},
                },
            }
        )
        assert r1 is not None and r1["result"]["isError"] is False

        # Restart swarmhd on the same state_dir (old socket dies, new socket binds).
        srv1.close()
        srv2 = LocalSwarmd(state_dir, session="fake", extra_principals=principals).start()
        try:
            r2 = bridge.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "candidate_publish",
                        "arguments": {"params": {"candidate_id": "c1", "summary": "after restart"}},
                    },
                }
            )
            assert r2 is not None
            assert r2["result"]["isError"] is False
            assert r2["result"]["structuredContent"]["status"] == "accepted"

            r3 = bridge.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": BRIEF_TOOL_NAME, "arguments": {}},
                }
            )
            assert r3 is not None
            assert r3["result"]["isError"] is False
        finally:
            srv2.close()
    finally:
        bridge.client.close()


@pytest.mark.contract
def test_agent_mcp_bridge_retries_timeout_idempotently(swarmhd: LocalSwarmd) -> None:
    from swarmh.sdk import RpcError
    from swarmh.sdk.wire import INTERNAL_ERROR

    user_token = (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
    with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
        uclient.submit(
            RUN, "run.create", {"aim": "idempotent retry", "approval_mode": "autonomous"}
        )

    agent_token = (
        (swarmhd.paths.tokens / "agents" / "ada.token").read_text(encoding="utf-8").strip()
    )

    class _DropReplyOnceClient:
        """Forwards the first tools/call to swarmhd, then simulates a client-side timeout."""

        def __init__(self, inner: SwarmClient) -> None:
            self._inner = inner
            self._dropped = False

        @property
        def closed(self) -> str | None:
            return self._inner.closed

        def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
            result = self._inner.call(method, params)
            if method == "tools/call" and not self._dropped:
                self._dropped = True
                raise RpcError(INTERNAL_ERROR, "timeout waiting for 'tools/call'")
            return result

        def close(self) -> None:
            self._inner.close()

    def _connect() -> SwarmClient:
        return SwarmClient.connect_unix(str(swarmhd.paths.socket), token=agent_token)

    flaky = _DropReplyOnceClient(_connect())
    bridge = AgentMcpServer(
        flaky,  # type: ignore[arg-type]
        run_id=RUN,
        agent_id="ada",
        reconnect=_connect,
        max_attempts=3,
        retry_backoff_s=0.01,
    )
    try:
        reply = bridge.handle(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "candidate_publish",
                    "arguments": {"params": {"candidate_id": "cand-idem", "summary": "v1"}},
                },
            }
        )
        assert reply is not None
        assert reply["result"]["isError"] is False
        # Replayed via idempotency_key -> exactly one candidate.published event committed!
        assert reply["result"]["structuredContent"]["replayed"] is True

        with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
            events = uclient.read_events(RUN)
            published = [e for e in events if e["type"] == "candidate.published"]
            assert len(published) == 1
    finally:
        bridge.client.close()


@pytest.mark.contract
def test_agent_mcp_bridge_brief_surfaces_transport_error_instead_of_unavailable() -> None:
    from swarmh.sdk import RpcError
    from swarmh.sdk.wire import INTERNAL_ERROR, METHOD_NOT_FOUND

    class _ErrClient:
        def __init__(self, code: int, msg: str) -> None:
            self._code = code
            self._msg = msg
            self.closed = None

        def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
            del method, params
            raise RpcError(self._code, self._msg)

        def close(self) -> None:
            pass

    timeout_bridge = AgentMcpServer(
        _ErrClient(INTERNAL_ERROR, "timeout waiting for 'agent.brief'"),  # type: ignore[arg-type]
        run_id=RUN,
        agent_id="ada",
    )
    res_timeout = timeout_bridge.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": BRIEF_TOOL_NAME}}
    )
    assert res_timeout is not None
    assert "error" in res_timeout
    assert res_timeout["error"]["code"] == INTERNAL_ERROR
    assert "timeout" in res_timeout["error"]["message"]

    missing_bridge = AgentMcpServer(
        _ErrClient(METHOD_NOT_FOUND, "unknown method 'agent.brief'"),  # type: ignore[arg-type]
        run_id=RUN,
        agent_id="ada",
    )
    res_missing = missing_bridge.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": BRIEF_TOOL_NAME}}
    )
    assert res_missing is not None
    assert res_missing["result"]["isError"] is True
    assert "not available" in res_missing["result"]["content"][0]["text"]
