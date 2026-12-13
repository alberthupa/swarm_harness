"""Render contract tests for SurfaceRenderer across every harness driver (BACKLOG-1 §B, §G.3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_claude import ClaudeHarnessDriver
from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.harness_pi import PiHarnessDriver
from swarmh.adapters.surface import GENERIC_TIER_C_PROFILE, SurfaceRenderer
from swarmh.core.domain import (
    AgentIdentity,
    AgentSurface,
    GuidanceDoc,
    HarnessLaunchRequest,
    McpServerSpec,
    RunId,
    SurfaceTier,
)


def _sample_surface(surface_dir: Path, *, include_secret: bool = True) -> AgentSurface:
    servers = {
        "swarmh": McpServerSpec(
            name="swarmh",
            command="swarmh-mcp",
            args=(),
            env_vars=(
                "SWARMH_STATE_DIR",
                "SWARMH_AUTH_FILE",
                "SWARMH_RUN_ID",
                "SWARMH_AGENT_ID",
                "PATH",
            ),
            pack_id="participant",
            pack_version="1",
        ),
    }
    if include_secret:
        servers["apify"] = McpServerSpec(
            name="apify",
            command="npx",
            args=("-y", "@apify/actors-mcp-server"),
            env={"APIFY_TOKEN": "super-secret-value"},
            pack_id="apify",
            pack_version="1",
        )
    return AgentSurface(
        servers=servers,
        guidance=(GuidanceDoc(id="participant", title="Protocol", content="End turn when idle."),),
        identity=AgentIdentity(
            run_id="run_s1",
            agent_id="ada",
            peers=("ada", "bo"),
            cwd="/tmp/work",
        ),
        task="Solve the benchmark cleanly.",
        surface_dir=str(surface_dir),
    )


@pytest.mark.unit
def test_codex_renders_tier_a_mcp_flags_and_tears_down_surface(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "runs" / "run_s1" / "agents" / "ada" / "surface"
    driver = CodexHarnessDriver(harness_version="0.177.3", codex_home=tmp_path / "codex_home")
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_s1"),
            agent_id="ada",
            cwd=str(tmp_path / "work"),
            permission_profile="auto_workspace",
            surface=_sample_surface(sdir),
        )
    )
    argv = plan.spawn_spec.argv
    assert plan.resolved_settings.mcp_enabled is True
    assert any('mcp_servers.swarmh.command="swarmh-mcp"' in a for a in argv)
    assert any("mcp_servers.swarmh.env_vars=" in a for a in argv)
    assert any('mcp_servers.apify.command="npx"' in a for a in argv)
    # Secret values must never appear in resolved_settings metadata.
    meta_json = json.dumps(plan.resolved_settings.to_dict()["harness_specific"])
    assert "super-secret-value" not in meta_json
    assert "APIFY_TOKEN" in meta_json
    assert sdir.is_dir()

    lease = driver.setup_trust(
        run_id=RunId("run_s1"), agent_id="ada", workspace_path=str(tmp_path / "work")
    )
    driver.teardown_trust(lease)
    assert not sdir.exists()


@pytest.mark.unit
def test_agy_renders_session_scoped_settings_json_and_tears_down(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "runs" / "run_s1" / "agents" / "neon" / "surface"
    driver = AgyHarnessDriver(
        harness_version="1.5.29",
        settings_path=tmp_path / "agy_global.json",
        journal_path=tmp_path / "agy_journal.json",
    )
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_s1"),
            agent_id="neon",
            cwd=str(tmp_path / "work"),
            surface=_sample_surface(sdir, include_secret=False),
        )
    )
    argv = list(plan.spawn_spec.argv)
    assert plan.resolved_settings.mcp_enabled is True
    assert "--add-dir" in argv and "--settings" in argv
    added_dir = Path(argv[argv.index("--add-dir") + 1])
    assert added_dir == sdir
    mcp_cfg = added_dir / ".agents" / "plugins" / "swarmh" / "mcp_config.json"
    data = json.loads(mcp_cfg.read_text(encoding="utf-8"))
    assert data["mcpServers"]["swarmh"]["command"] == "swarmh-mcp"
    settings_file = Path(argv[argv.index("--settings") + 1])
    assert settings_file.is_relative_to(sdir)
    settings_data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "mcp(swarmh_swarmh/*)" in settings_data["permissions"]["allow"]
    # User-global settings untouched.
    assert not (tmp_path / "agy_global.json").exists()

    lease = driver.setup_trust(
        run_id=RunId("run_s1"), agent_id="neon", workspace_path=str(tmp_path / "work")
    )
    driver.teardown_trust(lease)
    assert not sdir.exists()


@pytest.mark.unit
def test_claude_renders_strict_mcp_config_and_guidance_file(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "runs" / "run_s1" / "agents" / "cl" / "surface"
    driver = ClaudeHarnessDriver(harness_version="2.0.0")
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_s1"),
            agent_id="cl",
            cwd=str(tmp_path / "work"),
            surface=_sample_surface(sdir, include_secret=False),
        )
    )
    argv = list(plan.spawn_spec.argv)
    assert plan.resolved_settings.mcp_enabled is True
    assert "--mcp-config" in argv and "--strict-mcp-config" in argv
    mcp_file = Path(argv[argv.index("--mcp-config") + 1])
    assert mcp_file.is_relative_to(sdir)
    assert json.loads(mcp_file.read_text(encoding="utf-8"))["mcpServers"]["swarmh"] == {
        "command": "swarmh-mcp",
        "args": [],
    }
    assert "--append-system-prompt-file" in argv


@pytest.mark.unit
def test_opencode_renders_run_scoped_opencode_config_env(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "runs" / "run_s1" / "agents" / "oc" / "surface"
    driver = OpenCodeHarnessDriver(harness_version="1.19.6")
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_s1"),
            agent_id="oc",
            cwd=str(tmp_path / "work"),
            surface=_sample_surface(sdir, include_secret=False),
        )
    )
    assert plan.resolved_settings.mcp_enabled is True
    cfg_path = Path(plan.spawn_spec.env["OPENCODE_CONFIG"])
    assert cfg_path.is_relative_to(sdir)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["mcp"]["swarmh"]["command"] == ["swarmh-mcp"]
    assert len(cfg["instructions"]) == 1


@pytest.mark.unit
def test_pi_renders_tier_b_skill_and_never_claims_mcp_enabled(tmp_path: Path) -> None:
    sdir = tmp_path / "state" / "runs" / "run_s1" / "agents" / "pi1" / "surface"
    driver = PiHarnessDriver(harness_version="0.9.0")
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_s1"),
            agent_id="pi1",
            cwd=str(tmp_path / "work"),
            surface=_sample_surface(sdir, include_secret=False),
        )
    )
    argv = list(plan.spawn_spec.argv)
    assert plan.resolved_settings.mcp_enabled is False
    assert plan.resolved_settings.harness_specific["surface_tier"] == SurfaceTier.TIER_B.value
    assert "--skill" in argv
    assert "--append-system-prompt" in argv
    skill_path = Path(argv[argv.index("--skill") + 1])
    assert skill_path.is_relative_to(sdir)


@pytest.mark.unit
def test_generic_tier_c_degrades_to_prompt_with_no_files(tmp_path: Path) -> None:
    del tmp_path
    surface = AgentSurface(
        servers={"swarmh": McpServerSpec(name="swarmh", command="swarmh-mcp")},
        guidance=(GuidanceDoc(id="p", title="P", content="Use swarmh CLI."),),
        identity=AgentIdentity(run_id="r1", agent_id="a1", peers=("a1", "a2")),
        task="Pure objective",
    )
    rendered = SurfaceRenderer.render(GENERIC_TIER_C_PROFILE, surface)
    assert rendered.tier is SurfaceTier.TIER_C
    assert rendered.mcp_enabled is False
    assert rendered.files == ()
    assert rendered.task_prompt_text == "Pure objective"
    assert rendered.system_prompt_text is not None
    assert "Use swarmh CLI." in rendered.system_prompt_text
