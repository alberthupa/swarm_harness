"""Unit and contract tests for pulled `agent.brief` and Tier A concise nudges (BACKLOG-1 §C)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from swarmh.clients.agent_tool import BRIEF_TOOL_NAME, AgentMcpServer
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind, RunId
from swarmh.sdk import SwarmClient

RUN = "run_brief_01"


def _rpc(bridge: AgentMcpServer, msg: dict[str, Any]) -> dict[str, Any]:
    out = io.StringIO()
    bridge.serve(io.StringIO(json.dumps(msg) + "\n"), out)
    return dict(json.loads(out.getvalue().splitlines()[0]))


@pytest.mark.unit
def test_agent_brief_evolves_across_phases_without_shell_verbs(tmp_path: Path) -> None:
    agent_token = "tok-ada"
    swarmhd = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="ada")},
    ).start()
    try:
        user_token = (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
            uclient.submit(
                RUN,
                "run.create",
                {"aim": "compare strategies", "approval_mode": "autonomous"},
            )
            uclient.submit(
                RUN,
                "agent.spawn",
                {"agent_id": "ada", "harness": "fake", "model": "fake-1"},
            )
            uclient.submit(
                RUN,
                "agent.spawn",
                {"agent_id": "bo", "harness": "fake", "model": "fake-1"},
            )
            uclient.submit(RUN, "interaction.switch", {"protocol": "independent_exploration"})

        with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=agent_token) as aclient:
            bridge = AgentMcpServer(aclient, run_id=RUN, agent_id="ada")

            # 1. initialize.instructions embeds the live independent_exploration brief
            init_reply = _rpc(bridge, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            instructions = init_reply["result"]["instructions"]
            assert "independent_exploration" in instructions
            assert "hypothesis_add" in instructions
            assert "shell/bash" not in instructions

            # 2. swarmh_brief tool returns concise structured brief (<= 15 lines, no shell verbs)
            brief1 = _rpc(
                bridge,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": BRIEF_TOOL_NAME, "arguments": {}},
                },
            )["result"]["structuredContent"]
            assert brief1["protocol"] == "independent_exploration"
            assert brief1["peers"] == ["bo"]
            assert len(brief1["text"].splitlines()) <= 15
            assert "shell/bash" not in brief1["text"]
            assert "swarmh " not in brief1["text"]

            # 3. Publish a candidate as bo and switch to peer_review -> brief updates live!
            with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
                uclient.submit(
                    RUN,
                    "candidate.publish",
                    {"candidate_id": "cand-bo-1", "summary": "Bo proposal"},
                )
                uclient.submit(RUN, "interaction.switch", {"protocol": "peer_review"})

            brief2 = _rpc(
                bridge,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": BRIEF_TOOL_NAME, "arguments": {}},
                },
            )["result"]["structuredContent"]
            assert brief2["protocol"] == "peer_review"
            assert "cand-bo-1 (rev 1)" in brief2["pending_reviews"]
            assert "candidate_approve" in brief2["text"]
            assert len(brief2["text"].splitlines()) <= 15

            # 4. MCP resource swarmh://run/<id>/brief returns the same live JSON
            res_reply = _rpc(
                bridge,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": f"swarmh://run/{RUN}/brief"},
                },
            )
            res_body = json.loads(res_reply["result"]["contents"][0]["text"])
            assert res_body["protocol"] == "peer_review"

            # 5. Switch to synthesis -> brief switches to parent_candidate_ids contract
            with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
                uclient.submit(RUN, "interaction.switch", {"protocol": "synthesis"})
            brief3 = _rpc(
                bridge,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": BRIEF_TOOL_NAME, "arguments": {}},
                },
            )["result"]["structuredContent"]
            assert brief3["protocol"] == "synthesis"
            assert "parent_candidate_ids" in brief3["text"]
            assert "shell/bash" not in brief3["text"]
    finally:
        swarmhd.close()


@pytest.mark.unit
def test_tier_a_agent_receives_concise_nudge_while_tier_c_keeps_full_directive(
    tmp_path: Path,
) -> None:
    swarmhd = LocalSwarmd(tmp_path / "state", session="fake").start()
    try:
        user_token = (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
            uclient.submit(
                RUN + "_nudge",
                "run.create",
                {"aim": "nudge test", "approval_mode": "autonomous"},
            )
            # Agent with mcp_config -> FakeHarnessDriver sets mcp_enabled=True (Tier A)
            uclient.submit(
                RUN + "_nudge",
                "agent.spawn",
                {
                    "agent_id": "mcp_agent",
                    "harness": "fake",
                    "model": "fake-1",
                    "options": {"mcp_config": {"command": "swarmh-mcp"}},
                },
            )
            # Agent without mcp_config -> mcp_enabled=False (Tier B/C)
            uclient.submit(
                RUN + "_nudge",
                "agent.spawn",
                {"agent_id": "cli_agent", "harness": "fake", "model": "fake-1"},
            )
            uclient.submit(
                RUN + "_nudge",
                "interaction.switch",
                {"protocol": "independent_exploration"},
            )

        events = swarmhd.daemon.bus.event_log.events(RunId(RUN + "_nudge"))
        by_agent = {
            ev.payload["agent_id"]: ev.payload["text"]
            for ev in events
            if ev.type == "agent.directive.sent"
        }
        assert "swarmh_brief" in by_agent["mcp_agent"]
        assert "shell/bash" not in by_agent["mcp_agent"]
        assert "shell/bash" in by_agent["cli_agent"]
    finally:
        swarmhd.close()
