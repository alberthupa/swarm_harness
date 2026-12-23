"""M13 module tests: auto `rsi.advice.recorded` on `run.create` and Mode A fast default intake."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from swarmh.clients.cli.main import EXIT_OK, main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    Distillation,
    PriorRow,
    PromotionRow,
    RunId,
)
from swarmh.sdk import SwarmClient


def _swarm(state_dir: Path, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--state-dir", str(state_dir), "--no-autostart", *argv], out=out)
    return code, out.getvalue()


def _seed_promoted_bugfix_prior(srv: LocalSwarmd) -> str:
    pid = "prior:bugfix_star_delib"
    srv.ledger.replace_distillation(
        Distillation(
            task_category="bugfix",
            priors=(
                PriorRow(
                    prior_id=pid,
                    task_category="bugfix",
                    context_condition="start",
                    recommended_transition="star/deliberation/majority",
                    supporting_runs=4,
                    mean_score_delta=0.75,
                    mean_cost_usd=0.05,
                    confidence_interval=0.05,
                    score_per_usd=15.0,
                    evidence_run_ids='["r1","r2","r3","r4"]',
                    promoted=True,
                ),
            ),
        )
    )
    srv.ledger.record_promotion(
        PromotionRow(
            promotion_id=f"bench1:prior:{pid}",
            bench_id="bench1",
            kind="prior",
            ref_id=pid,
            metric="pass_rate",
            baseline=0.4,
            treatment=0.9,
            delta=0.5,
        )
    )
    return pid


@pytest.mark.module
def test_mode_a_fast_intake_auto_records_advice_applies_promoted_defaults_and_preserves_overrides(
    tmp_path: Path,
) -> None:
    srv = LocalSwarmd(tmp_path / "state", session="fake").start()
    try:
        pid = _seed_promoted_bugfix_prior(srv)
        # 1. `swarmh new` automatically records `rsi.advice.recorded` without needing start_intake.
        assert (
            _swarm(
                srv.paths.state_dir,
                "new",
                "Fix parser crash on empty input",
                "--run-id",
                "run_mode_a",
                "--approval-mode",
                "autonomous",
            )[0]
            == EXIT_OK
        )
        events = srv.storage.load_events(RunId("run_mode_a"))
        advice_events = [e for e in events if e.type == "rsi.advice.recorded"]
        assert len(advice_events) == 1
        assert advice_events[0].payload["task_category"] == "bugfix"

        # 2. `swarmh start` (default --intake fast) adopts promoted default for unset flags,
        #    records rsi_adoptions, and prints source attribution.
        code, text = _swarm(srv.paths.state_dir, "start", "run_mode_a", "--propose-only")
        assert code == EXIT_OK, text
        assert "topology=star[rsi:default]" in text
        assert "interaction=deliberation[rsi:default]" in text
        assert "decision=majority[rsi:default]" in text
        assert "policy=rule_table[fallback]" in text

        cfg_rev = srv.daemon.bus.state_store.projections(RunId("run_mode_a")).control.latest_config
        assert cfg_rev is not None
        assert (cfg_rev.topology, cfg_rev.interaction, cfg_rev.decision) == (
            "star",
            "deliberation",
            "majority",
        )
        proposed_ev = next(
            e for e in srv.storage.load_events(RunId("run_mode_a")) if e.type == "config.proposed"
        )
        assert proposed_ev.payload.get("rsi_adoptions") == [
            {"kind": "prior", "ref_id": pid, "as": "default"}
        ]

        # 3. Explicit user CLI override wins over RSI default; unset fields still adopt RSI.
        assert (
            _swarm(
                srv.paths.state_dir,
                "new",
                "Fix another crash",
                "--run-id",
                "run_override",
                "--approval-mode",
                "autonomous",
            )[0]
            == EXIT_OK
        )
        code2, text2 = _swarm(
            srv.paths.state_dir,
            "start",
            "run_override",
            "--topology",
            "mesh",
            "--propose-only",
        )
        assert code2 == EXIT_OK, text2
        assert "topology=mesh[user]" in text2
        assert "interaction=deliberation[rsi:default]" in text2

        # 4. `--intake off` ignores RSI advice completely and uses static fallback defaults.
        assert (
            _swarm(
                srv.paths.state_dir,
                "new",
                "Fix third crash",
                "--run-id",
                "run_off",
                "--approval-mode",
                "autonomous",
            )[0]
            == EXIT_OK
        )
        code3, text3 = _swarm(
            srv.paths.state_dir, "start", "run_off", "--intake", "off", "--propose-only"
        )
        assert code3 == EXIT_OK, text3
        assert "topology=mesh[fallback]" in text3
        assert "interaction=independent_exploration[fallback]" in text3
        proposed_off = next(
            e for e in srv.storage.load_events(RunId("run_off")) if e.type == "config.proposed"
        )
        assert "rsi_adoptions" not in proposed_off.payload

        # 5. `metadata.rsi = false` suppresses `rsi.advice.recorded` on `run.create`.
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as uclient:
            uclient.submit(
                "run_cold_meta",
                "run.create",
                {"aim": "Fix crash", "approval_mode": "autonomous", "metadata": {"rsi": False}},
            )
            plan = uclient.plan_start(aim="Fix crash", intake_mode="fast")
            assert plan["field_sources"]["topology"] == "rsi:default"
            assert plan["config"]["topology"] == "star"
        cold_events = srv.storage.load_events(RunId("run_cold_meta"))
        assert [e for e in cold_events if e.type == "rsi.advice.recorded"] == []
    finally:
        srv.close()


@pytest.mark.module
def test_start_intake_agent_hands_run_to_front_agent(tmp_path: Path) -> None:
    srv = LocalSwarmd(tmp_path / "state", session="fake").start()
    try:
        assert (
            _swarm(srv.paths.state_dir, "new", "Refactor auth module", "--run-id", "run_ag")[0]
            == EXIT_OK
        )
        code, text = _swarm(srv.paths.state_dir, "--json", "start", "run_ag", "--intake", "agent")
        assert code == EXIT_OK, text
        data = json.loads(text)
        assert data["mode"] == "agent"
        assert data["front"]["running"] is True
        assert data["front"]["focus_run_id"] == "run_ag"
        assert data["front"]["harness"] == "agy"
    finally:
        srv.close()
