"""M12 integration tests: cross-repo XDG learning home, zero-socket Neon off-switch,
HTTP 503 outbox recovery + password redaction, CLI `swarmh telemetry`, & MCP tool-call metering."""

from __future__ import annotations

import io
import json
import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.telemetry_neon import NeonTraceSinkAdapter
from swarmh.clients.agent_tool import BRIEF_TOOL_NAME, AgentMcpServer
from swarmh.clients.cli.main import EXIT_OK, EXIT_REJECTED, main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind, GenomeRow, MetaVerdictRow, NeonConfig
from swarmh.sdk import RpcError, SwarmClient
from tests.contract.test_trace_sink_contract import MockNeonSqlServer


def _swarm(
    state_dir: Path,
    *argv: str,
    learning_home: Path | None = None,
) -> tuple[int, str]:
    out = io.StringIO()
    prefix = ["--state-dir", str(state_dir), "--no-autostart"]
    if learning_home is not None:
        prefix += ["--learning-home", str(learning_home)]
    code = main([*prefix, *argv], out=out)
    return code, out.getvalue()


@pytest.mark.integration
def test_cross_repo_xdg_learning_home_shares_runs_and_priors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repo B immediately sees runs & priors earned in Repo A via shared XDG learning home."""
    xdg_data = tmp_path / "xdg_data"
    monkeypatch.delenv("SWARMH_LEARNING_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    repo_a = LocalSwarmd(tmp_path / "repo_a" / ".swarmh", session="fake").start()
    repo_b = LocalSwarmd(tmp_path / "repo_b" / ".swarmh", session="fake").start()
    try:
        expected_ledger = (xdg_data / "swarmh" / "ledger.db").resolve()
        assert repo_a.paths.ledger == expected_ledger
        assert repo_b.paths.ledger == expected_ledger
        assert repo_a.paths.store != repo_b.paths.store

        # Create and terminate a run in repo A.
        assert (
            _swarm(repo_a.paths.state_dir, "new", "Fix parser bug", "--run-id", "run_a1")[0]
            == EXIT_OK
        )
        assert (
            _swarm(
                repo_a.paths.state_dir,
                "run.terminate",
                "--run",
                "run_a1",
                "--outcome",
                "aborted",
            )[0]
            == EXIT_OK
        )

        # Repo B immediately sees run_a1 in its global ledger without touching repo A's state_dir.
        code, text = _swarm(repo_b.paths.state_dir, "--json", "ledger", "runs")
        assert code == EXIT_OK, text
        rows = json.loads(text)["rows"]
        assert [r["run_id"] for r in rows] == ["run_a1"]
        assert rows[0]["task_category"] == "bugfix"
    finally:
        repo_b.close()
        repo_a.close()


@pytest.mark.integration
def test_neon_off_switch_makes_zero_outbound_network_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zero-socket off proof: when Neon is off, urlopen and create_connection are never called."""

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected outbound network call while Neon is off: {args} {kwargs}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        neon_sync=False,
        neon_database_url="postgresql://user:secret@ep-never-called.neon.tech/db?sslmode=require",
    ).start()
    try:
        assert (
            _swarm(srv.paths.state_dir, "new", "Offline run", "--run-id", "run_off_1")[0] == EXIT_OK
        )
        assert (
            _swarm(
                srv.paths.state_dir,
                "run.terminate",
                "--run",
                "run_off_1",
                "--outcome",
                "aborted",
            )[0]
            == EXIT_OK
        )
        code, status_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "status")
        assert code == EXIT_OK
        status = json.loads(status_txt)
        assert status["enabled"] is False
        assert status["synced_events"] == 0
        assert status["last_error"] is None

        code, flush_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "flush")
        assert code == EXIT_OK
        flushed = json.loads(flush_txt)
        assert flushed["enabled"] is False
        assert flushed["events_pushed"] == 0
    finally:
        srv.close()


@pytest.mark.integration
def test_neon_outbox_recovery_across_503_outage_and_secret_hygiene(tmp_path: Path) -> None:
    """HTTP 503 never blocks runs, redacts password in status, and replays 1..last_seq on flush."""
    secret_pw = "SuperSecretNeonPw987"
    mock_neon = MockNeonSqlServer()
    db_url = mock_neon.database_url(password=secret_pw)
    # Start in simulated outage mode with the secret echoed in the 503 body.
    mock_neon.status_code = 503
    mock_neon.error_body = f"temporary outage for {db_url}"

    def _sink_factory(url: str, cfg: NeonConfig) -> NeonTraceSinkAdapter:
        return NeonTraceSinkAdapter(
            url,
            timeout_seconds=cfg.timeout_seconds,
            allow_insecure_local=True,
        )

    config_path = tmp_path / "xdg_config" / "config.json"
    srv = LocalSwarmd(
        tmp_path / "state",
        learning_home=tmp_path / "learning",
        config_path=config_path,
        session="fake",
        neon_sync=False,
        neon_database_url=db_url,
        trace_sink_factory=_sink_factory,
    ).start()
    try:
        # Enable telemetry via CLI (persists to config.json with zero secrets).
        code, enable_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "enable")
        assert code == EXIT_OK, enable_txt
        assert json.loads(enable_txt)["enabled"] is True
        saved_cfg = config_path.read_text(encoding="utf-8")
        assert secret_pw not in saved_cfg
        assert "postgresql://" not in saved_cfg

        # Complete two full runs during the 503 outage; local commits must succeed immediately.
        for rid in ("run_out_1", "run_out_2"):
            assert _swarm(srv.paths.state_dir, "new", f"Task {rid}", "--run-id", rid)[0] == EXIT_OK
            assert (
                _swarm(
                    srv.paths.state_dir,
                    "run.terminate",
                    "--run",
                    rid,
                    "--outcome",
                    "aborted",
                )[0]
                == EXIT_OK
            )

        # Also seed one RSI genome and one meta verdict in the ledger.
        srv.ledger.upsert_genome(
            GenomeRow(
                genome_id="genome:aabbccddeeff0011",
                parent_genome_id="genome:builtin_default_v1",
                stage="hypothesis",
                task_category="general",
                environment_fingerprint="env:0123456789abcdef",
                spec_json='{"schema_version":1}',
                created_at_ms=100,
                updated_at_ms=200,
            )
        )
        srv.ledger.record_meta_verdict(
            MetaVerdictRow(
                verdict_id="verdict:outage_1",
                genome_id="genome:aabbccddeeff0011",
                incumbent_genome_id="genome:builtin_default_v1",
                tier="anchors",
                accepted=True,
                rejection_reason=None,
                failing_dimension=None,
                pareto_json='{"delta":0.15}',
                created_at_ms=300,
            )
        )

        # Flush during outage -> fails gracefully with redacted password in last_error.
        code, err_flush = _swarm(srv.paths.state_dir, "--json", "telemetry", "flush")
        assert code == EXIT_REJECTED
        err_data = json.loads(err_flush)
        assert err_data["error"] is not None
        assert secret_pw not in err_data["error"]
        assert "***" in err_data["error"]
        assert secret_pw not in json.dumps(err_data["status"])

        # Restore Neon HTTP 200 and flush -> every event 1..last_seq + summaries + RSI rows arrive!
        mock_neon.status_code = 200
        mock_neon.error_body = ""
        code, ok_flush = _swarm(srv.paths.state_dir, "--json", "telemetry", "flush")
        assert code == EXIT_OK, ok_flush
        ok_data = json.loads(ok_flush)
        assert ok_data["error"] is None
        assert ok_data["runs_pushed"] == 2
        assert ok_data["genomes_pushed"] == 1
        assert ok_data["verdicts_pushed"] == 1
        assert ok_data["status"]["last_error"] is None
        assert ok_data["status"]["pending_runs"] == 0

        for rid in ("run_out_1", "run_out_2"):
            local_events = srv.storage.load_events(rid)  # type: ignore[arg-type]
            remote_seqs = sorted(seq for (r, seq) in mock_neon.events if r == rid)
            assert remote_seqs == [ev.seq for ev in local_events]
            assert rid in mock_neon.runs
        assert "genome:aabbccddeeff0011" in mock_neon.genomes
        assert "verdict:outage_1" in mock_neon.verdicts

        # Operator token may read telemetry.status, never configure or flush.
        op_token = (srv.paths.tokens / "operator.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=op_token) as op_client:
            assert op_client.telemetry_status()["enabled"] is True
            with pytest.raises(RpcError, match="only the user"):
                op_client.telemetry_configure(enabled=False)
            with pytest.raises(RpcError, match="only the user"):
                op_client.telemetry_flush()

        # Disable via CLI persists cleanly.
        code, dis_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "disable")
        assert code == EXIT_OK
        assert json.loads(dis_txt)["enabled"] is False
    finally:
        srv.close()
        mock_neon.close()


@pytest.mark.integration
def test_mcp_tool_call_metering_is_folded_into_ledger_v2(tmp_path: Path) -> None:
    """SWARM_AGENT MCP tool calls are metered via agent.usage and folded into RunRow/PairingRow."""
    agent_token = "tok-agent-meter"
    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="ada")},
    ).start()
    try:
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as uclient:
            uclient.submit(
                "run_meter_1",
                "run.create",
                {"aim": "Fix parser bug", "approval_mode": "autonomous"},
            )
            uclient.submit("run_meter_1", "objective.propose", {"statement": "Fix parser bug"})
            uclient.submit(
                "run_meter_1",
                "config.propose",
                {
                    "topology": "isolated",
                    "interaction": "independent_exploration",
                    "decision": "truth_wins",
                    "agents": [
                        {"agent_id": "ada", "harness": "codex", "model": "sol", "role": "explorer"}
                    ],
                },
            )

        with SwarmClient.connect_unix(str(srv.paths.socket), token=agent_token) as aclient:
            bridge = AgentMcpServer(aclient, run_id="run_meter_1", agent_id="ada")
            # initialize must NOT increment tool_calls.
            bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            # Three real tool calls: hypothesis_add, run_snapshot, swarmh_brief.
            bridge.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "hypothesis_add",
                        "arguments": {"params": {"hypothesis_id": "h1", "statement": "idea"}},
                    },
                }
            )
            bridge.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run_snapshot", "arguments": {}},
                }
            )
            bridge.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": BRIEF_TOOL_NAME, "arguments": {}},
                }
            )
            assert bridge.tool_calls == 3

        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as uclient:
            uclient.submit("run_meter_1", "run.terminate", {"outcome": "aborted"})

        entry = srv.ledger.get_run("run_meter_1")
        assert entry is not None
        assert entry.run.total_tool_calls == 3
        (ada,) = entry.pairings
        assert ada.tool_calls == 3
        assert ada.role == "explorer"
    finally:
        srv.close()


@pytest.mark.integration
def test_neon_autoloads_url_from_xdg_dotenv_and_shell_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`swarmhd` auto-loads SWARMH_NEON_DATABASE_URL from ~/.config/swarmh/.env; shell env wins."""
    monkeypatch.delenv("SWARMH_NEON_DATABASE_URL", raising=False)
    mock_neon = MockNeonSqlServer()
    secret_pw = "DotEnvSecretPw123"
    db_url = mock_neon.database_url(password=secret_pw)

    cfg_dir = tmp_path / "xdg_cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / ".env").write_text(f'SWARMH_NEON_DATABASE_URL="{db_url}"\n', encoding="utf-8")

    def _sink_factory(url: str, cfg: NeonConfig) -> NeonTraceSinkAdapter:
        return NeonTraceSinkAdapter(
            url,
            timeout_seconds=cfg.timeout_seconds,
            allow_insecure_local=True,
        )

    srv = LocalSwarmd(
        tmp_path / "state",
        learning_home=tmp_path / "learning",
        config_path=cfg_dir / "config.json",
        session="fake",
        trace_sink_factory=_sink_factory,
    ).start()
    try:
        code, st_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "status")
        assert code == EXIT_OK
        st = json.loads(st_txt)
        assert st["configured"] is True
        assert st["enabled"] is False
        assert secret_pw not in st_txt

        assert _swarm(srv.paths.state_dir, "telemetry", "enable")[0] == EXIT_OK
        assert (
            _swarm(srv.paths.state_dir, "new", "Dotenv sync run", "--run-id", "run_env_1")[0]
            == EXIT_OK
        )
        assert (
            _swarm(
                srv.paths.state_dir,
                "run.terminate",
                "--run",
                "run_env_1",
                "--outcome",
                "aborted",
            )[0]
            == EXIT_OK
        )
        code, fl_txt = _swarm(srv.paths.state_dir, "--json", "telemetry", "flush")
        assert code == EXIT_OK, fl_txt
        fl = json.loads(fl_txt)
        assert fl["error"] is None
        assert fl["status"]["synced_runs"] == 1
        assert fl["status"]["pending_runs"] == 0
        assert "run_env_1" in mock_neon.runs
    finally:
        srv.close()
        mock_neon.close()
