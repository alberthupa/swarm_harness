"""M13 integration test: Front Agent (operator.token via swarmh-front-mcp) authority firewall."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarmh.clients.operator.mcp_server import (
    APPROVALS_LIST_TOOL,
    CONFIRM_TOOL,
    LEDGER_ADVISE_TOOL,
    LEDGER_QUERY_TOOL,
    RUN_CREATE_PREVIEW_TOOL,
    RUN_EVENTS_TAIL_TOOL,
    RUN_PLAN_TOOL,
    RUN_SNAPSHOT_TOOL,
    RUNS_LIST_TOOL,
    SCOREBOARD_STATUS_TOOL,
    OperatorMcpServer,
)
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.sdk import RpcError, SwarmClient


def _call_mcp(server: OperatorMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert reply is not None and "result" in reply, reply
    return dict(reply["result"])


@pytest.mark.integration
def test_front_agent_concierge_tools_and_strict_authority_firewall(tmp_path: Path) -> None:
    agent_token = "front-fw-agent-secret"
    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="worker_a")},
    ).start()
    try:
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        op_token = (srv.paths.tokens / "operator.token").read_text(encoding="utf-8").strip()

        # User creates a supervised run, locks evaluation/objective/decision, and keeps
        # approval.grant user-only so the Front Agent cannot self-approve structural changes.
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as uclient:
            uclient.submit(
                "run_fw",
                "run.create",
                {"aim": "Harden parser security", "approval_mode": "supervised"},
            )
            uclient.submit("run_fw", "objective.propose", {"statement": "Harden parser"})
            uclient.submit(
                "run_fw",
                "approval.configure",
                {"operator_denied_primitives": ["approval.grant"]},
            )
            for dim in ("evaluation", "objective", "decision"):
                res = uclient.submit(
                    "run_fw", "lock.set", {"dimension": dim, "reason": "user lock"}
                )
                assert res["status"] == "accepted"

        with SwarmClient.connect_unix(str(srv.paths.socket), token=agent_token) as aclient:
            pending = aclient.submit("run_fw", "topology.reconfigure", {"graph": "mesh"})
            assert pending["status"] == "pending_approval"
            pending_cmd_id = str(pending["command_id"])

        # Front Agent connects strictly with operator.token through swarmh-front-mcp.
        with SwarmClient.connect_unix(str(srv.paths.socket), token=op_token) as op_client:
            assert op_client.actor == {"kind": "operator", "id": "operator"}
            mcp = OperatorMcpServer(op_client)
            init = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init is not None
            assert init["result"]["serverInfo"]["name"] == "swarmh-front-mcp"

            # 1. Read-only concierge & monitoring tools work cleanly.
            adv = _call_mcp(mcp, LEDGER_ADVISE_TOOL, {"aim": "Fix parser crash"})
            assert adv["isError"] is False
            assert adv["structuredContent"]["task_category"] == "bugfix"

            q = _call_mcp(mcp, LEDGER_QUERY_TOOL, {"table": "runs"})
            assert q["isError"] is False

            plan = _call_mcp(mcp, RUN_PLAN_TOOL, {"aim": "Fix parser crash"})
            assert plan["isError"] is False
            assert "field_sources" in plan["structuredContent"]

            runs = _call_mcp(mcp, RUNS_LIST_TOOL, {})
            assert runs["isError"] is False
            assert any(r["run_id"] == "run_fw" for r in runs["structuredContent"]["runs"])

            snap = _call_mcp(mcp, RUN_SNAPSHOT_TOOL, {"run_id": "run_fw"})
            assert snap["isError"] is False

            ev_tail = _call_mcp(mcp, RUN_EVENTS_TAIL_TOOL, {"run_id": "run_fw", "limit": 10})
            assert ev_tail["isError"] is False
            assert ev_tail["structuredContent"]["count"] >= 4

            sb = _call_mcp(mcp, SCOREBOARD_STATUS_TOOL, {"run_id": "run_fw"})
            assert sb["isError"] is False
            assert sb["structuredContent"]["run_id"] == "run_fw"

            ap = _call_mcp(mcp, APPROVALS_LIST_TOOL, {"run_id": "run_fw"})
            assert ap["isError"] is False

            # Previewing run creation does not mutate state until confirm_preview.
            prev_create = _call_mcp(
                mcp,
                RUN_CREATE_PREVIEW_TOOL,
                {"aim": "Draft preview only", "run_id": "run_preview_only", "include_start": False},
            )
            assert prev_create["isError"] is False
            assert not any(r["run_id"] == "run_preview_only" for r in op_client.runs())

            # 2. Authority Firewall: operator is 100% blocked from unlocking user locks,
            #    mutating locked dimensions, approving user-gated changes, or calling
            #    user-only daemon extensions!
            denied_calls: tuple[tuple[str, dict[str, Any]], ...] = (
                ("lock_clear", {"dimension": "evaluation"}),
                (
                    "evaluation_configure",
                    {"evaluators": [{"evaluator_id": "eval:fake", "kind": "fake"}]},
                ),
                ("objective_amend", {"statement": "Forged objective"}),
                ("decision_switch", {"protocol": "majority"}),
                ("approval_configure", {"approval_mode": "autonomous"}),
                ("approval_grant", {"command_id": pending_cmd_id}),
            )
            for tool_name, params in denied_calls:
                prev = _call_mcp(mcp, tool_name, {"run_id": "run_fw", "params": params})
                assert prev["isError"] is False
                pid = prev["structuredContent"]["preview_id"]
                exec_res = _call_mcp(mcp, CONFIRM_TOOL, {"preview_id": pid})
                assert exec_res["isError"] is True, f"{tool_name} must be rejected!"
                executed = exec_res["structuredContent"]["executed"]
                assert executed[0]["status"] == "rejected"
                assert executed[0]["error_code"] in {
                    "dimension_locked",
                    "actor_not_permitted",
                    "operator_not_delegated",
                }

            # 3. User-only gateway extensions refuse operator.token.
            user_only_calls: tuple[tuple[str, dict[str, Any]], ...] = (
                ("ledger.rebuild", {}),
                ("telemetry.configure", {"enabled": True}),
                ("telemetry.flush", {}),
                ("front.ensure", {}),
                ("front.keys", {"keys": ["enter"]}),
                ("front.interrupt", {}),
                ("front.stop", {}),
            )
            for method, ext_params in user_only_calls:
                with pytest.raises(RpcError, match="only the user"):
                    op_client.call(method, ext_params)
    finally:
        srv.close()


@pytest.mark.integration
def test_front_agent_interactive_keys_unblock_and_send(tmp_path: Path) -> None:
    from swarmh.adapters.session_fake import FakeSessionAdapter, FakeSessionScript, FakeTurnStep
    from swarmh.core.domain import SessionState

    srv = LocalSwarmd(tmp_path / "state", session="fake").start()
    try:
        sessions = srv.front._session_port
        assert isinstance(sessions, FakeSessionAdapter)
        sessions.register_script(
            "front",
            FakeSessionScript(
                initial_state=SessionState.BLOCKED,
                initial_blocked_kind="permission",
                initial_output=("Approve workspace permission? [Enter]",),
                steps=(FakeTurnStep(response_lines=("Front Agent working: plan ready.",)),),
            ),
        )
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as uclient:
            st = uclient.front_ensure()
            assert st["running"] is True
            assert st["state"] == "blocked"
            assert st["blocked_kind"] == "permission"
            initial_sid = st["session_id"]

            # Sending text while blocked refuses cleanly without killing the session.
            with pytest.raises(RpcError, match="blocked"):
                uclient.front_send("plan a benchmark run")
            st_still = uclient.front_status()
            assert st_still["session_id"] == initial_sid
            assert st_still["state"] == "blocked"

            # Pressing Enter via front.keys unblocks the interactive permission prompt.
            kres = uclient.front_keys(["enter"])
            assert kres["sent"] is True
            assert kres["keys"] == ["enter"]
            assert kres["status"]["state"] == "idle"
            assert kres["status"]["blocked_kind"] is None

            # Now front.send delivers cleanly and produces terminal output.
            sres = uclient.front_send("plan a benchmark run")
            assert sres["sent"] is True
            assert sres["receipt"]["delivered"] is True

            read_res = uclient.front_read(lines=80)
            assert "Front Agent working: plan ready." in read_res["output"]

            # Interrupt also works cleanly on the active session.
            ires = uclient.front_interrupt()
            assert ires["interrupted"] is True

            # Reset via ensure(restart=True, clear_messages=True) clears transcript & respawns.
            assert len(uclient.front_status()["messages"]) == 1
            r_st = uclient.front_ensure(restart=True, clear_messages=True)
            assert r_st["running"] is True
            assert r_st["session_id"] != initial_sid
            assert r_st["messages"] == []
    finally:
        srv.close()
