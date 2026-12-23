"""M15 integration test: Tier-3 holdout quarantine redaction for swarm_agent & operator."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.core.learning import REDACTED_MARKER
from swarmh.sdk import RpcError, SwarmClient

SECRET_AIM = "TOP_SECRET_HOLDOUT_CRYPTO_ORACLE_FIX_99182"
SECRET_SCRIPT = "eval/secret_holdout_check.py"


def _install_holdout_suite(suites_root: Path) -> Path:
    suite_dir = suites_root / "holdouts" / "secret_holdout_v1"
    task_dir = suite_dir / "holdout_task_alpha"
    (task_dir / "repo" / "eval").mkdir(parents=True, exist_ok=True)
    script_bytes = b"print('{\"score\": 1.0}')\n"
    (task_dir / "repo" / SECRET_SCRIPT).write_bytes(script_bytes)
    digest = hashlib.sha256(script_bytes).hexdigest()

    (task_dir / "task.json").write_text(
        json.dumps(
            {
                "task_id": "holdout_task_alpha",
                "category": "security",
                "aim": SECRET_AIM,
                "eval_script": SECRET_SCRIPT,
                "eval_sha256": digest,
                "verifier_profile": {
                    "id": "secret_profile",
                    "version": 1,
                    "protected_paths": ["eval/**"],
                    "artifact_checks": [
                        {"id": "c1", "kind": "script.run", "script": SECRET_SCRIPT}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    (suite_dir / "suite.json").write_text(
        json.dumps(
            {
                "suite_id": "secret_holdout_v1",
                "tier": "holdouts",
                "quarantined": True,
                "version": 1,
                "tasks": ["holdout_task_alpha"],
            }
        ),
        encoding="utf-8",
    )
    return suite_dir


@pytest.mark.integration
def test_holdout_quarantine_redacted_for_swarm_agent_and_operator(tmp_path: Path) -> None:
    agent_token = "agent-holdout-test-secret"
    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="worker_1")},
    ).start()
    try:
        holdout_dir = _install_holdout_suite(srv.paths.suites)
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        op_token = (srv.paths.tokens / "operator.token").read_text(encoding="utf-8").strip()

        # User creates and terminates a quarantined holdout run + a normal public run.
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as user:
            user.submit(
                "holdout_run_01",
                "run.create",
                {
                    "aim": SECRET_AIM,
                    "working_dir": str(holdout_dir / "holdout_task_alpha"),
                    "approval_mode": "autonomous",
                    "metadata": {"quarantined": True, "tier": "holdouts"},
                },
            )
            user.submit("holdout_run_01", "run.terminate", {"outcome": "aborted"})

            user.submit(
                "public_run_01",
                "run.create",
                {"aim": "Public normal bugfix", "approval_mode": "autonomous"},
            )
            user.submit("public_run_01", "run.terminate", {"outcome": "aborted"})

            # User sees full unredacted portfolio and ledger rows.
            user_port = user.rsi_portfolio()
            assert isinstance(user_port["holdouts"], list)
            assert user_port["holdouts"][0]["tasks"][0]["aim"] == SECRET_AIM

            user_runs = user.call("ledger.query", {"table": "runs"})["rows"]
            assert any(r["raw_aim"] == SECRET_AIM for r in user_runs)

        # Neither `operator` nor `swarm_agent` may see ANY holdout aim, script, or path!
        for tok in (op_token, agent_token):
            with SwarmClient.connect_unix(str(srv.paths.socket), token=tok) as client:
                port_json = json.dumps(client.rsi_portfolio())
                assert SECRET_AIM not in port_json
                assert SECRET_SCRIPT not in port_json
                assert "secret_holdout_v1" not in port_json
                assert "holdout_task_alpha" not in port_json
                assert client.rsi_portfolio()["holdouts"]["redacted"] is True

                for table in ("runs", "evaluations", "phase_trajectories", "agent_pairings"):
                    q_json = json.dumps(client.call("ledger.query", {"table": table}))
                    assert SECRET_AIM not in q_json
                    assert "secret_holdout_v1" not in q_json
                    assert "holdout_task_alpha" not in q_json
                    if table == "runs":
                        assert REDACTED_MARKER in q_json

                listed_ids = [r["run_id"] for r in client.runs()]
                assert "public_run_01" in listed_ids
                assert "holdout_run_01" not in listed_ids

                with pytest.raises(RpcError, match="quarantined holdout"):
                    client.snapshot("holdout_run_01")
                with pytest.raises(RpcError, match="quarantined holdout"):
                    client.read_events("holdout_run_01")
                with pytest.raises(RpcError, match="quarantined holdout"):
                    client.replay("holdout_run_01")
    finally:
        srv.close()
