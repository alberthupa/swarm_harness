"""Tagged e2e test spawning and stopping a real Codex session via HcSessionAdapter (M3-T5).

Optional in CI; runs via `task test:e2e`. Skips cleanly when `hc` or `codex` is absent.
Does not send prompts to any live LLM API — only verifies trust setup, real session launch,
labels/outlive_parent, clean stop/remove, and trust journal cleanup.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_codex import CodexHarnessDriver
from swarm_harness.adapters.session_hc import HcSessionAdapter
from swarm_harness.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    HarnessLaunchRequest,
    RunId,
)
from tests.contract.session_conformance import wait_until

HC_AVAILABLE = shutil.which("hc") is not None
CODEX_AVAILABLE = shutil.which("codex") is not None


@pytest.mark.e2e
def test_codex_driver_spawns_and_stops_real_session_via_hc(tmp_path: Path) -> None:
    if not HC_AVAILABLE or not CODEX_AVAILABLE:
        pytest.skip("Both `hc` and `codex` must be installed on PATH for this e2e test")

    hc_home = Path(tempfile.mkdtemp(prefix="hc_cdx_", dir="/tmp"))
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    hc_env = {
        "HOME": str(hc_home),
        "XDG_STATE_HOME": str(hc_home),
        "XDG_RUNTIME_DIR": str(hc_home),
        "XDG_CONFIG_HOME": str(hc_home),
    }

    driver = CodexHarnessDriver(codex_binary="codex", codex_home=codex_home)
    adapter = HcSessionAdapter(
        hc_binary="hc",
        env=hc_env,
        descriptors={"codex": driver.capability_descriptor()},
    )
    run_id = RunId("run_e2e_codex")
    lease = driver.setup_trust(
        run_id=run_id,
        agent_id="codex_real",
        workspace_path=str(workspace),
    )

    session_id: str | None = None
    try:
        # Trust entry written to isolated CODEX_HOME/config.toml
        cfg_before = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
        assert cfg_before["projects"][str(workspace.resolve())]["trust_level"] == "trusted"

        plan = driver.resolve_launch(
            HarnessLaunchRequest(
                run_id=run_id,
                agent_id="codex_real",
                model="default",
                effort="low",
                cwd=str(workspace),
                permission_profile="read_only",
                extra_options={"no_alt_screen": True},
            )
        )
        sid = adapter.spawn(plan.spawn_spec)
        session_id = sid

        # Verify session is live with mandatory labels and outlive_parent=True.
        assert wait_until(
            lambda: adapter.status(sid).session_id == sid,
            timeout_s=5.0,
        )
        st = adapter.status(sid)
        assert st.labels[LABEL_SWARM_RUN] == str(run_id)
        assert st.labels[LABEL_SWARM_AGENT] == "codex_real"
        assert st.labels[LABEL_SWARM_HARNESS] == "codex"
        assert st.no_parent is True
        assert st.outlive_parent is True

        stopped = adapter.stop(sid, remove=True)
        assert stopped.state.is_terminal()
        assert adapter.list_sessions(run_id=run_id) == ()
        session_id = None
    finally:
        if session_id is not None:
            adapter.stop(session_id, remove=True)
        driver.teardown_trust(lease)
        adapter.close()
        subprocess.run(
            ["hc", "server", "stop"],
            env={**os.environ, **hc_env},
            capture_output=True,
            check=False,
        )
        shutil.rmtree(hc_home, ignore_errors=True)

    # Trust entry must be cleanly removed after teardown.
    text_after = (codex_home / "config.toml").read_text(encoding="utf-8")
    cfg_after = tomllib.loads(text_after) if text_after.strip() else {}
    assert str(workspace.resolve()) not in cfg_after.get("projects", {})
    assert driver.trust_journal.active_leases() == ()
