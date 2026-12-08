"""Integration tests for LocalSwarmd real-agent wiring, event pump, and `swarm start`."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path

import pytest

from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.clients.cli.main import EXIT_OK
from swarm_harness.clients.cli.main import main as cli_main
from swarm_harness.core.daemon.serve import LocalSwarmd


def _wait_until(pred: object, *, timeout_s: float = 5.0) -> bool:
    assert callable(pred)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


@pytest.mark.integration
def test_local_swarmd_start_event_pump_and_agent_token_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "project"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmd.run_until_stopped, daemon=True)
    loop.start()
    try:
        # 1. `swarm new` captures working_dir.
        out = io.StringIO()
        code = cli_main(
            [
                "--state-dir",
                str(state_dir),
                "--no-autostart",
                "new",
                "Solve AoC Day 1",
                "--run-id",
                "run_real_wire",
                "--working-dir",
                str(work_dir),
            ],
            out=out,
        )
        assert code == EXIT_OK
        assert "swarm start run_real_wire" in out.getvalue()

        # 2. `swarm start` proposes + approves objective & config and spawns both agents.
        start_out = io.StringIO()
        code = cli_main(
            [
                "--state-dir",
                str(state_dir),
                "--no-autostart",
                "--json",
                "start",
                "run_real_wire",
                "--agent",
                "ada:claude",
                "--agent",
                "bo:codex",
            ],
            out=start_out,
        )
        assert code == EXIT_OK
        start_data = json.loads(start_out.getvalue())
        assert start_data["snapshot"]["run_state"]["status"] == "running"
        assert start_data["snapshot"]["run_state"]["working_dir"] == str(work_dir.resolve())

        # Both sessions spawned in FakeSessionAdapter with cwd and SWARM_* env vars.
        live = sessions.list_sessions()
        assert len(live) == 2
        by_agent = {st.agent_id: st for st in live}
        assert set(by_agent.keys()) == {"ada", "bo"}
        assert by_agent["ada"].cwd == str(work_dir.resolve())
        assert by_agent["bo"].cwd == str(work_dir.resolve())

        ada_env = sessions.spawn_env(by_agent["ada"].session_id)
        assert ada_env["SWARM_STATE_DIR"] == str(state_dir.resolve())
        assert ada_env["SWARM_AUTH_FILE"] == "agents/ada.token"
        assert ada_env["SWARM_TOKEN"] == "agents/ada.token"
        assert ada_env["SWARM_RUN_ID"] == "run_real_wire"
        assert ada_env["SWARM_AGENT_ID"] == "ada"

        # 3. Live session event pump populates session_id and live status in roster projection.
        def _roster_synced() -> bool:
            snap_out = io.StringIO()
            cli_main(
                ["--state-dir", str(state_dir), "--no-autostart", "snapshot", "run_real_wire"],
                out=snap_out,
            )
            roster = json.loads(snap_out.getvalue())["projections"]["roster"]["agents"]
            return bool(
                roster["ada"]["session_id"] == by_agent["ada"].session_id
                and roster["bo"]["session_id"] == by_agent["bo"].session_id
            )

        assert _wait_until(_roster_synced, timeout_s=5.0)

        # Simulate agent turning working -> idle and verify pump updates roster.
        sessions.simulate_working(by_agent["ada"].session_id)
        assert _wait_until(
            lambda: (
                swarmd.daemon.bus.state_store.projections(
                    by_agent["ada"].run_id  # type: ignore[arg-type]
                )
                .roster.agents["ada"]
                .status
                == "working"
            ),
            timeout_s=3.0,
        )

        # 4. Agent uses SWARM_AUTH_FILE alone (even if harness strips *TOKEN* env vars)
        #    and authenticates as `swarm_agent:ada`.
        monkeypatch.setenv("SWARM_STATE_DIR", ada_env["SWARM_STATE_DIR"])
        monkeypatch.delenv("SWARM_TOKEN", raising=False)
        monkeypatch.setenv("SWARM_AUTH_FILE", ada_env["SWARM_AUTH_FILE"])
        post_out = io.StringIO()
        code = cli_main(
            [
                "--no-autostart",
                "--json",
                "blackboard.post",
                "--run",
                "run_real_wire",
                "--topic",
                "solution",
                "--body",
                "186276",
            ],
            out=post_out,
        )
        assert code == EXIT_OK
        post_reply = json.loads(post_out.getvalue())
        assert post_reply["events"][0]["actor"] == {"id": "ada", "kind": "swarm_agent"}

        # Verify token file permissions are 0600.
        token_file = state_dir / "tokens" / "agents" / "ada.token"
        assert (os.stat(token_file).st_mode & 0o777) == 0o600

        # 5. Terminating the run stops sessions cleanly.
        monkeypatch.delenv("SWARM_AUTH_FILE", raising=False)
        term_out = io.StringIO()
        code = cli_main(
            [
                "--state-dir",
                str(state_dir),
                "--no-autostart",
                "run.terminate",
                "--run",
                "run_real_wire",
                "--outcome",
                "aborted",
                "--reason",
                "test complete",
            ],
            out=term_out,
        )
        assert code == EXIT_OK
        assert sessions.list_sessions() == ()
    finally:
        swarmd.stop()
        loop.join(timeout=3.0)
        swarmd.close()
