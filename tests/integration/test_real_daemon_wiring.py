"""Integration tests for LocalSwarmd real-agent wiring, event pump, and `swarmh start`."""

from __future__ import annotations

import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.clients.cli.main import EXIT_OK
from swarmh.clients.cli.main import main as cli_main
from swarmh.core.daemon.serve import LocalSwarmd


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

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
    loop.start()
    try:
        # 1. `swarmh new` captures working_dir.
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
        assert "swarmh start run_real_wire" in out.getvalue()

        # 2. `swarmh start` proposes + approves objective & config and spawns both agents.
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
        assert ada_env["SWARMH_STATE_DIR"] == str(state_dir.resolve())
        assert ada_env["SWARMH_AUTH_FILE"] == "agents/ada.token"
        assert ada_env["SWARMH_TOKEN"] == "agents/ada.token"
        assert ada_env["SWARMH_RUN_ID"] == "run_real_wire"
        assert ada_env["SWARMH_AGENT_ID"] == "ada"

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
                swarmhd.daemon.bus.state_store.projections(
                    by_agent["ada"].run_id  # type: ignore[arg-type]
                )
                .roster.agents["ada"]
                .status
                == "working"
            ),
            timeout_s=3.0,
        )

        # 4. Agent uses SWARMH_AUTH_FILE alone (even if harness strips *TOKEN* env vars)
        #    and authenticates as `swarm_agent:ada`.
        monkeypatch.setenv("SWARMH_STATE_DIR", ada_env["SWARMH_STATE_DIR"])
        monkeypatch.delenv("SWARMH_TOKEN", raising=False)
        monkeypatch.setenv("SWARMH_AUTH_FILE", ada_env["SWARMH_AUTH_FILE"])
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
        monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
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
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()


@pytest.mark.integration
def test_swarm_start_defaults_to_three_opencode_deepseek_and_supports_yaml_config(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
    loop.start()
    try:
        # Default `swarmh start <run>` launches 3 opencode agents with deepseek-flash-latest.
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
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()


@pytest.mark.integration
def test_default_rule_table_surfaces_supervised_approvals_and_status_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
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
        # Default `swarmh start` uses control_policy=rule_table and decision=majority.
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
        # (skipping hypothesis.add). Because `swarmh start` defaults `require_hypothesis: false`,
        # phase.exit_condition_met still fires instead of deadlocking.
        monkeypatch.setenv("SWARMH_STATE_DIR", str(state_dir.resolve()))
        monkeypatch.delenv("SWARMH_TOKEN", raising=False)
        for aid in ("opencode-1", "opencode-2"):
            monkeypatch.setenv("SWARMH_AUTH_FILE", f"agents/{aid}.token")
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
        monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)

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

        # Inject a health_watch deadline.reached tick and verify `swarmh events` hides it by
        # default while `swarmh events --all` includes it.
        from swarmh.core.domain import (
            Actor,
            ActorKind,
            CommandId,
            Envelope,
            EnvelopeId,
            PrimitiveMode,
            RunId,
        )

        swarmhd.daemon.bus.dispatch(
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
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()


@pytest.mark.integration
def test_adaptive_tie_breaker_transforms_to_synthesis_unanimity_and_escalates_on_second_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
    loop.start()
    try:
        # --- Scenario A (supervised, matching real runs): majority tie -> synthesis
        #     -> targeted unanimity peer_review -> accepted termination.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Solve AoC Day 9",
                    "--run-id",
                    "run_tie_heal",
                    "--approval-mode",
                    "supervised",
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
                    "run_tie_heal",
                    "--count",
                    "3",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )

        monkeypatch.setenv("SWARMH_STATE_DIR", str(state_dir.resolve()))
        monkeypatch.delenv("SWARMH_TOKEN", raising=False)

        def _as_agent(aid: str, *argv: str) -> None:
            monkeypatch.setenv("SWARMH_AUTH_FILE", f"agents/{aid}.token")
            assert cli_main(["--no-autostart", *argv], out=io.StringIO()) == EXIT_OK

        def _pending(run_id: str) -> dict[str, dict[str, Any]]:
            monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
            buf = io.StringIO()
            assert (
                cli_main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--no-autostart",
                        "--json",
                        "approvals",
                        run_id,
                    ],
                    out=buf,
                )
                == EXIT_OK
            )
            result: dict[str, dict[str, Any]] = json.loads(buf.getvalue())
            return result

        def _grant_all(run_id: str, *, only_primitives: set[str] | None = None) -> list[str]:
            monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
            granted: list[str] = []
            for cid, item in sorted(_pending(run_id).items()):
                prim = str(item.get("primitive", ""))
                if only_primitives is not None and prim not in only_primitives:
                    continue
                assert (
                    cli_main(
                        [
                            "--state-dir",
                            str(state_dir),
                            "--no-autostart",
                            "approval.grant",
                            "--run",
                            run_id,
                            "--command-id",
                            cid,
                        ],
                        out=io.StringIO(),
                    )
                    == EXIT_OK
                )
                granted.append(prim)
            return granted

        def _status(run_id: str) -> dict[str, Any]:
            monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
            buf = io.StringIO()
            assert (
                cli_main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--no-autostart",
                        "--json",
                        "run.status",
                        "--run",
                        run_id,
                    ],
                    out=buf,
                )
                == EXIT_OK
            )
            res: dict[str, Any] = json.loads(buf.getvalue())["result"]
            return res

        # Phase 1: all 3 agents publish candidates -> rule_table queues blackboard + peer_review.
        for aid in ("opencode-1", "opencode-2", "opencode-3"):
            _as_agent(
                aid,
                "candidate.publish",
                "--run",
                "run_tie_heal",
                "--candidate-id",
                f"cand-{aid}",
                "--summary",
                "42",
            )
        granted_p2 = _grant_all("run_tie_heal")
        assert {"topology.reconfigure", "interaction.switch"} <= set(granted_p2)
        assert _status("run_tie_heal")["interaction_protocol"] == "peer_review"
        assert _status("run_tie_heal")["phase_count"] == 2

        # Phase 2: create an exact 2-way tie at quorum (matching real supervised runs):
        # - cand-opencode-2 gets 2 votes (opencode-1 + author opencode-2 -> 1 peer vote, no quorum)
        # - cand-opencode-1 gets 2 peer votes (opencode-2 + opencode-3 -> quorum met!)
        # PeerReviewPlugin emits phase.exit_condition_met; rule_table auto-runs decision.request
        # (non-structural), majority hits a 2-way tie (accepted=False), and rule_table queues
        # adaptive transformation into Phase 3 (`synthesis`) in pending approvals!
        for voter, target in (
            ("opencode-1", "cand-opencode-2"),
            ("opencode-2", "cand-opencode-2"),
            ("opencode-2", "cand-opencode-1"),
            ("opencode-3", "cand-opencode-1"),
        ):
            _as_agent(
                voter,
                "candidate.approve",
                "--run",
                "run_tie_heal",
                "--candidate-id",
                target,
                "--revision",
                "1",
            )

        # Tie -> rule_table queued adaptive transformation into Phase 3 (`synthesis`).
        pending_synth = _pending("run_tie_heal")
        synth_switches = [
            cid
            for cid, item in pending_synth.items()
            if item.get("primitive") == "interaction.switch"
            and (item.get("params") or {}).get("protocol") == "synthesis"
        ]
        assert len(synth_switches) == 1
        _grant_all("run_tie_heal", only_primitives={"topology.reconfigure", "interaction.switch"})

        p3 = _status("run_tie_heal")
        assert p3["interaction_protocol"] == "synthesis"
        assert p3["phase_count"] == 3

        # Phase 3: opencode-1 publishes a synthesized candidate citing both tied parents.
        _as_agent(
            "opencode-1",
            "candidate.publish",
            "--run",
            "run_tie_heal",
            "--candidate-id",
            "cand-synth",
            "--summary",
            "Synthesized canonical answer: 42",
            "--parent-candidate-ids",
            '["cand-opencode-1","cand-opencode-2"]',
        )

        # rule_table queues decision.switch(unanimity) + targeted peer_review on ["cand-synth"].
        _grant_all("run_tie_heal", only_primitives={"decision.switch", "interaction.switch"})
        p4 = _status("run_tie_heal")
        assert p4["interaction_protocol"] == "peer_review"
        assert p4["decision_protocol"] == "unanimity"
        assert p4["phase_count"] == 4

        # Phase 4: partial approval (1/3) must NOT prematurely trigger on old Phase-2 candidates.
        before_pending = set(_pending("run_tie_heal"))
        _as_agent(
            "opencode-1",
            "candidate.approve",
            "--run",
            "run_tie_heal",
            "--candidate-id",
            "cand-synth",
            "--revision",
            "1",
        )
        assert set(_pending("run_tie_heal")) == before_pending

        # Remaining two agents approve cand-synth -> peer_review_quorum_met -> decision.request
        # auto-runs -> unanimity accepts cand-synth -> rule_table queues run.terminate(accepted)!
        for aid in ("opencode-2", "opencode-3"):
            _as_agent(
                aid,
                "candidate.approve",
                "--run",
                "run_tie_heal",
                "--candidate-id",
                "cand-synth",
                "--revision",
                "1",
            )
        granted_term = _grant_all("run_tie_heal", only_primitives={"run.terminate"})
        assert granted_term == ["run.terminate"]
        res = _status("run_tie_heal")
        assert res["status"] == "terminated"
        assert res["outcome"] == "accepted"
        assert res["selected_candidate_id"] == "cand-synth"

        # --- Scenario B: if consensus STILL fails during/after synthesis, rule_table escalates.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Escalation test",
                    "--run-id",
                    "run_tie_esc",
                    "--approval-mode",
                    "autonomous",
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
                    "run_tie_esc",
                    "--count",
                    "2",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        for aid in ("opencode-1", "opencode-2"):
            _as_agent(
                aid,
                "candidate.publish",
                "--run",
                "run_tie_esc",
                "--candidate-id",
                f"c-{aid}",
                "--summary",
                "x",
            )
        monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
        # First failed decision (phase 2) -> switches to synthesis.
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "decision.request",
                    "--run",
                    "run_tie_esc",
                    "--reason",
                    "no_votes_yet",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        assert _status("run_tie_esc")["interaction_protocol"] == "synthesis"
        # Second failed decision during synthesis -> run.escalated!
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "decision.request",
                    "--run",
                    "run_tie_esc",
                    "--reason",
                    "still_no_consensus",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        esc_snap = io.StringIO()
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "snapshot",
                    "run_tie_esc",
                ],
                out=esc_snap,
            )
            == EXIT_OK
        )
        escalations = json.loads(esc_snap.getvalue())["projections"]["control"]["escalations"]
        assert len(escalations) == 1
        assert "adaptive synthesis" in escalations[0]["reason"]
    finally:
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()


@pytest.mark.integration
def test_concurrent_synthesis_race_and_distinct_author_exploration_resolve_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces the exact `run_10` autonomous multi-agent race end-to-end."""
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
    loop.start()
    try:
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Solve AoC Day 6",
                    "--run-id",
                    "run_10_repro",
                    "--approval-mode",
                    "autonomous",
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
                    "run_10_repro",
                    "--agent",
                    "ds:opencode",
                    "--agent",
                    "ergo:opencode",
                    "--agent",
                    "inkling:opencode",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )

        monkeypatch.setenv("SWARMH_STATE_DIR", str(state_dir.resolve()))
        monkeypatch.delenv("SWARMH_TOKEN", raising=False)

        def _as_agent(aid: str, *argv: str) -> None:
            monkeypatch.setenv("SWARMH_AUTH_FILE", f"agents/{aid}.token")
            assert cli_main(["--no-autostart", *argv], out=io.StringIO()) == EXIT_OK

        def _status() -> dict[str, Any]:
            monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
            buf = io.StringIO()
            assert (
                cli_main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--no-autostart",
                        "--json",
                        "run.status",
                        "--run",
                        "run_10_repro",
                    ],
                    out=buf,
                )
                == EXIT_OK
            )
            res: dict[str, Any] = json.loads(buf.getvalue())["result"]
            return res

        # Phase 1: `inkling` publishes TWO drafts and `ds` publishes one (3 candidates total,
        # only 2 distinct authors). Phase 1 must wait for `ergo` instead of exiting early!
        _as_agent(
            "ds",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-ds-1",
            "--summary",
            "Part1+Part2",
        )
        _as_agent(
            "inkling",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-inkling-1",
            "--summary",
            "Part1 only",
        )
        _as_agent(
            "inkling",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-inkling-2",
            "--summary",
            "Part1 only v2",
        )
        assert _status()["interaction_protocol"] == "independent_exploration"

        # Now `ergo` publishes -> 3 distinct authors -> auto-switches to Phase 2 (`peer_review`).
        _as_agent(
            "ergo",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-ergo-1",
            "--summary",
            "Part1+Part2",
        )
        assert _status()["interaction_protocol"] == "peer_review"
        assert _status()["phase_count"] == 2

        # Phase 2: 3-way tie at 2 votes each (ds+inkling on cand-ds-1 & cand-inkling-1, then
        # ds+inkling on cand-ergo-1 hits peer_review quorum -> majority ties -> Phase 3 synthesis).
        for voter, target in (
            ("ds", "cand-inkling-1"),
            ("ds", "cand-ds-1"),
            ("inkling", "cand-ds-1"),
            ("inkling", "cand-inkling-1"),
            ("ds", "cand-ergo-1"),
            ("inkling", "cand-ergo-1"),
        ):
            _as_agent(
                voter,
                "candidate.approve",
                "--run",
                "run_10_repro",
                "--candidate-id",
                target,
                "--revision",
                "1",
            )
        assert _status()["interaction_protocol"] == "synthesis"
        assert _status()["phase_count"] == 3

        # Phase 3: `inkling` finishes first with incomplete synthesis -> auto-switches to Phase 4
        # (`peer_review` + `unanimity`, initially targeted at `cand-inkling-synth`).
        _as_agent(
            "inkling",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-inkling-synth",
            "--summary",
            "Part 1 only synthesis",
            "--parent-candidate-ids",
            '["cand-ds-1","cand-ergo-1","cand-inkling-1"]',
        )
        p4 = _status()
        assert p4["interaction_protocol"] == "peer_review"
        assert p4["decision_protocol"] == "unanimity"
        assert p4["phase_count"] == 4

        # Phase 4: `ds` objects to `cand-inkling-synth` -> author `inkling` receives a directive!
        _as_agent(
            "ds",
            "candidate.object",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-inkling-synth",
            "--revision",
            "1",
            "--reason",
            "Missing Part 2 answer",
        )
        from swarmh.core.domain import RunId

        obj_directives = [
            ev
            for ev in swarmhd.daemon.bus.event_log.events(RunId("run_10_repro"))
            if ev.type == "agent.directive.sent"
            and ev.payload.get("agent_id") == "inkling"
            and "Missing Part 2 answer" in str(ev.payload.get("text", ""))
        ]
        assert len(obj_directives) == 1

        # Concurrently, `ergo` publishes its complete synthesis `cand-ergo-synth-1` during Phase 4.
        _as_agent(
            "ergo",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-ergo-synth-1",
            "--summary",
            "Complete Part 1 + Part 2 synthesis",
            "--parent-candidate-ids",
            '["cand-ds-1","cand-ergo-1","cand-inkling-1"]',
        )
        # A peer's approval of the first draft cannot count for the replacement revision.
        _as_agent(
            "ds",
            "candidate.approve",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-ergo-synth-1",
            "--revision",
            "1",
        )
        _as_agent(
            "ergo",
            "candidate.publish",
            "--run",
            "run_10_repro",
            "--candidate-id",
            "cand-ergo-synth-1",
            "--summary",
            "Revised synthesis",
        )
        target = "--run run_10_repro --candidate-id cand-ergo-synth-1 --revision 2"
        reviewers = [
            ev.payload["agent_id"]
            for ev in swarmhd.daemon.bus.event_log.events(RunId("run_10_repro"))
            if ev.type == "agent.directive.sent"
            and f"swarmh candidate.approve {target}" in ev.payload["text"]
            and f"swarmh candidate.object {target}" in ev.payload["text"]
        ]
        assert sorted(reviewers) == ["ds", "ergo", "inkling"]
        for voter in ("inkling", "ds"):
            _as_agent(
                voter,
                "candidate.approve",
                "--run",
                "run_10_repro",
                "--candidate-id",
                "cand-ergo-synth-1",
                "--revision",
                "2",
            )
        assert _status()["status"] == "running"
        _as_agent("ergo", "candidate.approve", *target.split())
        final = _status()
        assert final["status"] == "terminated"
        assert final["outcome"] == "accepted"
        assert final["selected_candidate_id"] == "cand-ergo-synth-1"
    finally:
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()


@pytest.mark.integration
def test_killing_hung_agent_unblocks_independent_exploration_and_peer_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Killing an unresponsive agent immediately re-evaluates phase exit in both protocols."""
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sessions = FakeSessionAdapter()

    swarmhd = LocalSwarmd(state_dir, session="fake", session_port=sessions).start()
    loop = threading.Thread(target=swarmhd.run_until_stopped, daemon=True)
    loop.start()
    try:
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "new",
                    "Find Jan 2027 AI conferences",
                    "--run-id",
                    "run_kill_unblock",
                    "--approval-mode",
                    "autonomous",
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
                    "run_kill_unblock",
                    "--agent",
                    "ds:opencode",
                    "--agent",
                    "ergo:opencode",
                    "--agent",
                    "nemotron:opencode",
                    "--agent",
                    "ling:opencode",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )

        monkeypatch.setenv("SWARMH_STATE_DIR", str(state_dir.resolve()))
        monkeypatch.delenv("SWARMH_TOKEN", raising=False)

        def _as_agent(aid: str, *argv: str) -> None:
            monkeypatch.setenv("SWARMH_AUTH_FILE", f"agents/{aid}.token")
            assert cli_main(["--no-autostart", *argv], out=io.StringIO()) == EXIT_OK

        def _status() -> dict[str, Any]:
            monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
            buf = io.StringIO()
            assert (
                cli_main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--no-autostart",
                        "--json",
                        "run.status",
                        "--run",
                        "run_kill_unblock",
                    ],
                    out=buf,
                )
                == EXIT_OK
            )
            res: dict[str, Any] = json.loads(buf.getvalue())["result"]
            return res

        # 3 of 4 agents publish candidates; `ling` hangs -> still in independent_exploration.
        for aid in ("ds", "ergo", "nemotron"):
            _as_agent(
                aid,
                "candidate.publish",
                "--run",
                "run_kill_unblock",
                "--candidate-id",
                f"cand-{aid}",
                "--summary",
                "WACV 2027",
            )
        assert _status()["interaction_protocol"] == "independent_exploration"

        # Kill hung `ling` -> remaining 3/3 active agents already published -> Phase 2 peer_review!
        monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "agent.kill",
                    "--run",
                    "run_kill_unblock",
                    "--agent-id",
                    "ling",
                    "--reason",
                    "recovery: unresponsive",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        assert _status()["interaction_protocol"] == "peer_review"
        assert _status()["phase_count"] == 2

        # Phase 2 (3 active agents: ds, ergo, nemotron). `ds` and `ergo` approve `cand-ergo`
        # (1 of 2 non-author peers -> waiting on `nemotron`).
        for voter in ("ds", "ergo"):
            _as_agent(
                voter,
                "candidate.approve",
                "--run",
                "run_kill_unblock",
                "--candidate-id",
                "cand-ergo",
                "--revision",
                "1",
            )
        assert _status()["status"] == "running"

        # Kill hung `nemotron` -> remaining peer pool for `cand-ergo` is [ds] (1/1 approved),
        # so peer_review immediately reaches quorum -> majority accepts `cand-ergo` (2/2) -> done!
        monkeypatch.delenv("SWARMH_AUTH_FILE", raising=False)
        assert (
            cli_main(
                [
                    "--state-dir",
                    str(state_dir),
                    "--no-autostart",
                    "agent.kill",
                    "--run",
                    "run_kill_unblock",
                    "--agent-id",
                    "nemotron",
                    "--reason",
                    "recovery: unresponsive",
                ],
                out=io.StringIO(),
            )
            == EXIT_OK
        )
        final = _status()
        assert final["status"] == "terminated"
        assert final["outcome"] == "accepted"
        assert final["selected_candidate_id"] == "cand-ergo"
    finally:
        swarmhd.stop()
        loop.join(timeout=3.0)
        swarmhd.close()
