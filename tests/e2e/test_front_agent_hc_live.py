"""M13 E2E test: live FrontAgentService over real `hc` session + surface cleanup (ADR 0025)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.sdk import SwarmClient

pytestmark = [pytest.mark.e2e]


@pytest.mark.skipif(
    shutil.which("hc") is None
    or (shutil.which("agy") is None and shutil.which("opencode") is None),
    reason="requires hc and either agy or opencode on PATH",
)
def test_front_agent_hc_live_launch_and_surface_cleanup(tmp_path: Path) -> None:
    state = tmp_path / "state"
    srv = LocalSwarmd(state, session="hc").start()
    try:
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as client:
            st = client.front_ensure()
            assert st["running"] is True
            assert st["session_id"] is not None
            assert st["harness"] in {"agy", "opencode"}
            surface_dir = Path(str(st["surface_dir"]))
            assert surface_dir.is_dir()

            read_res = client.front_read(lines=40)
            assert "status" in read_res

            stopped = client.front_stop()
            assert stopped["stopped"] is True
            assert not surface_dir.exists()
    finally:
        srv.close()
