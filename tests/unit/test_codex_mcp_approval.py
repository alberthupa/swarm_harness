"""Unit tests for Codex MCP approval_mode rendering and swarmh-mcp tool annotations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.surface import CODEX_SURFACE_PROFILE, PackStore, SurfaceRenderer
from swarmh.clients.agent_tool.mcp_server import AgentMcpServer
from swarmh.core.domain import (
    AgentIdentity,
    AgentSurface,
    HarnessLaunchRequest,
    McpServerSpec,
    RunId,
)


class _FakeClient:
    def call(self, method: str, params: dict[str, Any]) -> Any:
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "run_snapshot",
                        "description": "Read run snapshot [read-only]",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                    {
                        "name": "blackboard_post",
                        "description": "Post a message to the blackboard.",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                ]
            }
        if method == "agent.brief":
            return {"text": "brief"}
        raise AssertionError(f"unexpected method {method}")


@pytest.mark.unit
def test_swarmh_mcp_emits_tool_safety_annotations() -> None:
    srv = AgentMcpServer(_FakeClient(), run_id="run_1", agent_id="codex")  # type: ignore[arg-type]
    resp = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert resp is not None
    by_name = {t["name"]: t for t in resp["result"]["tools"]}

    assert by_name["swarmh_brief"]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert by_name["run_snapshot"]["annotations"]["readOnlyHint"] is True
    assert by_name["run_snapshot"]["annotations"]["destructiveHint"] is False
    assert by_name["blackboard_post"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }


@pytest.mark.unit
def test_codex_renders_default_tools_approval_mode_for_builtin_participant_pack(
    tmp_path: Path,
) -> None:
    store = PackStore(tmp_path)
    surface, warnings = store.build_surface(
        run_id="run_c",
        agent_id="codex",
        peers=["neon"],
        cwd=str(tmp_path),
        task="solve",
    )
    assert warnings == ()
    assert surface.servers["swarmh"].approval_mode == "approve"

    rendered = SurfaceRenderer.render(CODEX_SURFACE_PROFILE, surface)
    assert 'mcp_servers.swarmh.default_tools_approval_mode="approve"' in rendered.argv_extra

    # Third-party server without approval_mode does NOT get auto-approved.
    third_party = AgentSurface(
        servers={"ext": McpServerSpec(name="ext", command="ext-mcp")},
        identity=AgentIdentity(run_id="run_c", agent_id="codex"),
    )
    rendered_ext = SurfaceRenderer.render(CODEX_SURFACE_PROFILE, third_party)
    assert not any("default_tools_approval_mode" in tok for tok in rendered_ext.argv_extra)

    # Full CodexHarnessDriver launch includes the approval_mode flag under auto_workspace.
    driver = CodexHarnessDriver(harness_version="0.177.4", codex_home=tmp_path / "codex_home")
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_c"),
            agent_id="codex",
            model="gpt-6.2-sol",
            permission_profile="auto_workspace",
            cwd=str(tmp_path),
            surface=surface,
        )
    )
    assert 'mcp_servers.swarmh.default_tools_approval_mode="approve"' in plan.spawn_spec.argv
    assert "--ask-for-approval" in plan.spawn_spec.argv
    assert "never" in plan.spawn_spec.argv
