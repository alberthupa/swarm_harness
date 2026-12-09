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


@pytest.mark.integration
def test_swarm_start_defaults_to_three_opencode_deepseek_and_supports_yaml_config(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmd.run_until_stopped, daemon=True)
    loop.start()
    try:
        # Default `swarm start <run>` launches 3 opencode agents with deepseek-flash-latest.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Default 3x opencode test",
                    "--run-id",
                    "run_default_3",
                    "--working-dir",
                    str(work_dir),
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        out = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "--json",
                    "start",
                    "run_default_3",
                ],
                out=out,
            )
            == EXIT_OK
        )
        roster = json.loads(out.getvalue())["snapshot"]["roster"]["agents"]
        assert sorted(roster.keys()) == ["opencode-1", "opencode-2", "opencode-3"]
        for rec in roster.values():
            assert rec["harness"] == "opencode"
            assert rec["model"] == "openrouter/~deepseek/deepseek-flash-latest"

        # YAML `--config` launches custom heterogeneous roster.
        cfg_file = tmp_path / "custom.yaml"
        cfg_file.write_text(
            "topology: mesh\n"
            "agents:\n"
            "  - agent_id: ds1\n"
            "    harness: opencode\n"
            "    model: openrouter/~deepseek/deepseek-flash-latest\n"
            "  - agent_id: c1\n"
            "    harness: codex\n"
            "    model: gpt-6.2-sol\n",
            encoding="utf-8",
        )
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "YAML config test",
                    "--run-id",
                    "run_yaml_cfg",
                    "--working-dir",
                    str(work_dir),
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        yaml_out = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "--json",
                    "start",
                    "run_yaml_cfg",
                    "--config",
                    str(cfg_file),
                ],
                out=yaml_out,
            )
            == EXIT_OK
        )
        yaml_roster = json.loads(yaml_out.getvalue())["snapshot"]["roster"]["agents"]
        assert sorted(yaml_roster.keys()) == ["c1", "ds1"]
        assert yaml_roster["ds1"]["harness"] == "opencode"
        assert yaml_roster["c1"]["harness"] == "codex"
    finally:
        swarmd.stop()
        loop.join(timeout=3.0)
        swarmd.close()


@pytest.mark.integration
def test_default_rule_table_surfaces_supervised_approvals_and_status_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmd.run_until_stopped, daemon=True)
    loop.start()
    try:
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Test default rule_table supervised approvals",
                    "--run-id",
                    "run_sup_pol",
                    "--working-dir",
                    str(work_dir),
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        # Default `swarm start` uses control_policy=rule_table and decision=majority.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "start",
                    "run_sup_pol",
                    "--count",
                    "2",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )

        # Agent 1 posts blackboard + hypothesis + candidate; agent 2 publishes ONLY a candidate
        # (skipping hypothesis.add). Because `swarm start` defaults `require_hypothesis: false`,
        # phase.exit_condition_met still fires instead of deadlocking.
        monkeypatch.setenv("SWARM_STATE_DIR", str(state_dir.resolve()))
        monkeypatch.delenv("SWARM_TOKEN", raising=False)
        for aid in ("opencode-1", "opencode-2"):
            monkeypatch.setenv("SWARM_AUTH_FILE", f"agents/{aid}.token")
            assert (
                cli_main(
                    [
                        "--no-autostart",
                        "blackboard.post",
                        "--run",
                        "run_sup_pol",
                        "--topic",
                        "answer",
                        "--body",
                        "186276",
                    ],
                    out=io.StringIO(),
                )
                == EXIT_OK
            )
            if aid == "opencode-1":
                assert (
                    cli_main(
                        [
                            "--no-autostart",
                            "hypothesis.add",
                            "--run",
                            "run_sup_pol",
                            "--hypothesis-id",
                            f"hyp-{aid}",
                            "--statement",
                            "Top 3 IDs multiply to 186276",
                        ],
                        out=io.StringIO(),
                    )
                    == EXIT_OK
                )
            assert (
                cli_main(
                    [
                        "--no-autostart",
                        "candidate.publish",
                        "--run",
                        "run_sup_pol",
                        "--candidate-id",
                        f"cand-{aid}",
                        "--summary",
                        "186276",
                    ],
                    out=io.StringIO(),
                )
                == EXIT_OK
            )
        monkeypatch.delenv("SWARM_AUTH_FILE", raising=False)

        # In supervised mode, rule_table reacts to phase.exit_condition_met and surfaces
        # pending approvals (`topology.reconfigure` and `interaction.switch`).
        approvals_out = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "--json",
                    "approvals",
                    "run_sup_pol",
                ],
                out=approvals_out,
            )
            == EXIT_OK
        )
        pending = json.loads(approvals_out.getvalue())
        pending_prims = {entry["primitive"] for entry in pending.values()}
        assert "interaction.switch" in pending_prims
        assert "topology.reconfigure" in pending_prims

        # `run.status` exposes policy, shared-state counts, and pending approval count.
        status_out = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "--json",
                    "run.status",
                    "--run",
                    "run_sup_pol",
                ],
                out=status_out,
            )
            == EXIT_OK
        )
        status = json.loads(status_out.getvalue())["result"]
        assert status["control_policy"] == "rule_table"
        assert status["control_mode"] == "rule_table"
        assert status["decision_protocol"] == "majority"
        assert status["blackboard_post_count"] == 2
        assert status["hypothesis_count"] == 1
        assert status["candidate_count"] == 2
        assert status["pending_approval_count"] == len(pending)

        # Inject a health_watch deadline.reached tick and verify `swarm events` hides it by
        # default while `swarm events --all` includes it.
        from swarm_harness.core.domain import (
            Actor,
            ActorKind,
            CommandId,
            Envelope,
            EnvelopeId,
            PrimitiveMode,
            RunId,
        )

        swarmd.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId("env_hw_tick"),
                command_id=CommandId("cmd_hw_tick"),
                run_id=RunId("run_sup_pol"),
                actor=Actor(kind=ActorKind.SERVICE, id="scheduler"),
                mode=PrimitiveMode.COMMAND,
                primitive="deadline.reached",
                params={"kind": "health_watch", "timer_id": "health_watch"},
            )
        )
        ev_default = io.StringIO()
        assert (
            cli_main(
                ["--state-dir", str(state_dir), "--no-autostart", "events", "run_sup_pol"],
                out=ev_default,
            )
            == EXIT_OK
        )
        assert "health_watch" not in ev_default.getvalue()

        ev_all = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "events",
                    "run_sup_pol",
                    "--all",
                ],
                out=ev_all,
            )
            == EXIT_OK
        )
        assert "health_watch" in ev_all.getvalue()

        # Opting out via `--control-policy none` shows manual-control status & hint.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Manual control test",
                    "--run-id",
                    "run_manual_pol",
                    "--working-dir",
                    str(work_dir),
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "start",
                    "run_manual_pol",
                    "--count",
                    "1",
                    "--control-policy",
                    "none",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        manual_approvals = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "approvals",
                    "run_manual_pol",
                ],
                out=manual_approvals,
            )
            == EXIT_OK
        )
        assert "(no pending approvals)" in manual_approvals.getvalue()
        assert "manual control" in manual_approvals.getvalue()

        manual_status_out = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "--json",
                    "run.status",
                    "--run",
                    "run_manual_pol",
                ],
                out=manual_status_out,
            )
            == EXIT_OK
        )
        manual_status = json.loads(manual_status_out.getvalue())["result"]
        assert manual_status["control_policy"] is None
        assert "manual" in manual_status["control_mode"]
    finally:
        swarmd.stop()
        loop.join(timeout=3.0)
        swarmd.close()
