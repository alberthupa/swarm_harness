"""Unit tests for slim prompts, aim lint, and `swarmh doctor --surface` (BACKLOG-1 §G.6-G.7)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from swarmh.clients.cli.main import EXIT_OK
from swarmh.clients.cli.main import main as cli_main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.sdk.run_config import lint_aim, plan_start


@pytest.mark.unit
def test_aim_lint_warns_without_mutating_objective() -> None:
    clean = "Compare three short-term investment strategies."
    assert lint_aim(clean) == ()

    noisy = "Solve X and run `swarmh candidate.publish --run r1` when done."
    warnings = lint_aim(noisy)
    assert len(warnings) == 1
    assert "swarmh_brief" in warnings[0]

    plan = plan_start(run_id="r_lint", aim=noisy, working_dir="/tmp/work")
    assert plan["statement"] == noisy  # never rewrites user's text
    assert plan["warnings"] == list(warnings)


@pytest.mark.unit
def test_tier_a_and_b_harnesses_receive_slim_identity_and_pure_objective() -> None:
    aim = "Design a caching layer."
    plan = plan_start(
        run_id="r_slim",
        aim=aim,
        working_dir="/tmp/work",
        overrides={"agents": ["c1:codex", "a1:agy", "p1:pi", "f1:fake"]},
    )
    by_id = {a["agent_id"]: a["options"] for a in plan["config"]["agents"]}

    for aid in ("c1", "a1", "p1"):
        assert by_id[aid]["task_prompt"] == aim
        assert "shell/bash" not in by_id[aid]["system_prompt"]
        assert f"swarmh participant '{aid}'" in by_id[aid]["system_prompt"]

    # Tier C fallback (unknown/fake harness) still gets runnable CLI + turn-yielding instructions.
    assert "shell/bash" in by_id["f1"]["system_prompt"]
    assert "end your turn" in by_id["f1"]["system_prompt"].lower()


@pytest.mark.unit
def test_doctor_surface_cli_renders_and_cleans_up(tmp_path: Path) -> None:
    state = tmp_path / "state"
    swarmhd = LocalSwarmd(state, session="fake").start()
    try:
        out = io.StringIO()
        code = cli_main(
            [
                "--state-dir",
                str(state),
                "--no-autostart",
                "--json",
                "doctor",
                "--surface",
                "codex",
                "--no-live",
            ],
            out=out,
        )
        assert code == EXIT_OK
        res = json.loads(out.getvalue())
        assert res["harness"] == "codex"
        assert res["tier"] == "tier_a"
        assert res["mcp_rendered"] is True
        assert any("mcp_servers.swarmh_probe.command=" in a for a in res["argv_extra"])
        # Ephemeral doctor surface directory cleaned up after probe.
        doctor_dir = state / "doctor"
        assert not doctor_dir.exists() or list(doctor_dir.iterdir()) == []
    finally:
        swarmhd.close()
