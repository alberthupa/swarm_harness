"""Unit tests for CommandBus.authorize_spec and authority-projected MCP menus (BACKLOG-1 §G.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarmh.core.api import ControlGateway, McpMapping, tool_name
from swarmh.core.api.mcp import SNAPSHOT_TOOL_NAME
from swarmh.core.domain import Actor, ActorKind, AuthOutcome, RunId
from swarmh.core.kernel import CommandBus


def _make_gateway() -> tuple[CommandBus, ControlGateway]:
    bus = CommandBus()
    gw = ControlGateway(
        bus,
        principals={
            "user-tok": Actor(kind=ActorKind.USER, id="user"),
            "agent-tok": Actor(kind=ActorKind.SWARM_AGENT, id="ada"),
        },
    )
    return bus, gw


@pytest.mark.unit
def test_tools_for_agent_equals_guard_allow_set_minus_internal() -> None:
    bus, gw = _make_gateway()
    agent = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    mcp = McpMapping(bus.registry)

    expected_allow = {
        tool_name(spec.name)
        for spec in bus.registry.all_specs()
        if not spec.internal_only
        and bus.authorize_spec(None, agent, spec).outcome is AuthOutcome.ALLOW
    }
    tools = mcp.tools_for(gw, agent, prebind_run_id=True)
    tool_names = {t["name"] for t in tools}

    assert SNAPSHOT_TOOL_NAME in tool_names
    assert tool_names - {SNAPSHOT_TOOL_NAME} == expected_allow
    # Verify denied user/control primitives are never exposed to swarm_agent.
    assert "run_terminate" not in tool_names
    assert "agent_kill" not in tool_names
    assert "approval_grant" not in tool_names
    # Verify prebind_run_id strips run_id from inputSchema.
    for tool in tools:
        assert "run_id" not in tool["inputSchema"]["properties"]


@pytest.mark.unit
def test_tools_for_respects_run_locks_and_permission_overrides() -> None:
    bus, gw = _make_gateway()
    run_id = RunId("run_auth_proj")
    user = Actor(kind=ActorKind.USER, id="user")
    agent = Actor(kind=ActorKind.SWARM_AGENT, id="ada")

    bus.dispatch(
        {
            "envelope_id": "env_1",
            "command_id": "cmd_1",
            "run_id": str(run_id),
            "actor": user.to_dict(),
            "mode": "command",
            "primitive": "run.create",
            "params": {"aim": "test", "approval_mode": "autonomous"},
        }
    )

    mcp = McpMapping(bus.registry)
    # In autonomous mode, topology.reconfigure (BY_MODE for swarm_agent) becomes ALLOW.
    before_lock = {t["name"] for t in mcp.tools_for(gw, agent, run_id=run_id)}
    assert "topology_reconfigure" in before_lock

    # Locking the topology dimension hides topology_reconfigure from the agent's projected menu.
    bus.dispatch(
        {
            "envelope_id": "env_2",
            "command_id": "cmd_2",
            "run_id": str(run_id),
            "actor": user.to_dict(),
            "mode": "command",
            "primitive": "lock.set",
            "params": {"dimension": "topology"},
        }
    )
    after_lock = {t["name"] for t in mcp.tools_for(gw, agent, run_id=run_id)}
    assert "topology_reconfigure" not in after_lock


@pytest.mark.unit
def test_tools_for_hides_workspace_and_tree_tools_until_workspace_initialized(
    tmp_path: Path,
) -> None:
    from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
    from swarmh.core.planes.execution import WorkspaceManager

    bus, gw = _make_gateway()
    ws_adapter = FakeWorkspaceAdapter(tmp_path / "ws")
    ws_mgr = WorkspaceManager(bus, ws_adapter)
    bus.set_effect_dispatcher(ws_mgr.effect_dispatcher)

    run_id = RunId("run_ws_menu")
    user = Actor(kind=ActorKind.USER, id="user")
    agent = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bus.dispatch(
        {
            "envelope_id": "env_ws_1",
            "command_id": "cmd_ws_1",
            "run_id": str(run_id),
            "actor": user.to_dict(),
            "mode": "command",
            "primitive": "run.create",
            "params": {"aim": "doc run without workspace", "approval_mode": "autonomous"},
        }
    )

    mcp = McpMapping(bus.registry)
    no_ws_tools = {t["name"] for t in mcp.tools_for(gw, agent, run_id=run_id)}
    assert not any(name.startswith(("tree_", "workspace_")) for name in no_ws_tools)
    assert {"candidate_publish", "blackboard_post", "blackboard_claim"} <= no_ws_tools

    # Initializing a git-forest workspace makes tree_* / workspace_* tools available to agents.
    src_dir = tmp_path / "src_repo"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "README.md").write_text("hello\n", encoding="utf-8")
    reply = bus.dispatch(
        {
            "envelope_id": "env_ws_2",
            "command_id": "cmd_ws_2",
            "run_id": str(run_id),
            "actor": user.to_dict(),
            "mode": "command",
            "primitive": "workspace.init",
            "params": {"source": str(src_dir)},
        }
    )
    assert reply.status.value == "accepted"

    with_ws_tools = {t["name"] for t in mcp.tools_for(gw, agent, run_id=run_id)}
    assert {"workspace_isolate", "tree_commit", "tree_merge", "tree_diff"} <= with_ws_tools
