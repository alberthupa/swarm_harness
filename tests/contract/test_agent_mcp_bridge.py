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
