"""Integration tests for CORE-01: non-blocking agents.probe, Front MCP, and CLI doctor."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.health_fake import FakeHealthChecker
from swarmh.adapters.health_local import LocalHealthChecker
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.clients.cli.main import EXIT_OK, EXIT_REJECTED
from swarmh.clients.cli.main import main as cli_main
from swarmh.clients.operator.mcp_server import AGENTS_PROBE_TOOL, OperatorMcpServer
from swarmh.core.daemon.serve import LocalSwarmd, ensure_tokens
from swarmh.core.domain import (
    CheckStatus,
    HarnessDriverPort,
    HealthCheckerPort,
    HealthCheckItem,
    PreflightReport,
    PreflightRequest,
    ProbeOutcome,
)
from swarmh.sdk import SwarmClient


class _BlockingScriptedChecker:
    """HealthCheckerPort that blocks on a threading.Event so tests can verify concurrency."""

    def __init__(self, harness_id: str, release: threading.Event, started: threading.Event) -> None:
        self._harness_id = harness_id
        self._release = release
        self._started = started

    @property
    def harness_id(self) -> str:
        return self._harness_id

    def cache_identity(self, request: PreflightRequest) -> str:
        return f"blocking-1.0|{request.working_dir or ''}"

    def preflight(self, request: PreflightRequest) -> PreflightReport:
        self._started.set()
        self._release.wait(timeout=5.0)
        return PreflightReport(
            items=(
                HealthCheckItem("binary", CheckStatus.PASS, f"/usr/bin/{self._harness_id}"),
                HealthCheckItem("model", CheckStatus.PASS, request.model),
            ),
            probe=ProbeOutcome(attempted=request.live, responded=True, latency_s=0.25, detail="ok"),
            harness_version="1.0.0",
        )


@pytest.mark.integration
def test_agents_probe_does_not_block_concurrent_rpcs_across_or_within_connections(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()
    drivers: dict[str, HarnessDriverPort] = {
        "opencode": FakeHarnessDriver("opencode", default_model="openrouter/ds"),
        "codex": FakeHarnessDriver("codex", default_model="gpt-6.2-sol"),
    }
    checkers: dict[str, HealthCheckerPort] = {
        "opencode": _BlockingScriptedChecker("opencode", release, started),
        "codex": FakeHealthChecker("codex"),
    }

    daemon = LocalSwarmd(
        tmp_path / "state",
        learning_home=tmp_path / "learning",
        session="fake",
        drivers=drivers,
        health_checkers=checkers,
        web_port=0,
    ).start()
    try:
        user_token, _op_token = ensure_tokens(daemon.paths)
        assert daemon.web is not None
        with (
            SwarmClient.connect_unix(str(daemon.paths.socket), token=user_token) as client_a,
            SwarmClient.connect_websocket(daemon.web.ws_url, token=user_token) as ws_client,
        ):
            probe_result: dict[str, Any] = {}
            probe_errors: list[BaseException] = []

            def _run_probe() -> None:
                try:
                    probe_result.update(
                        ws_client.probe_agents(
                            agents=[
                                {
                                    "agent_id": "oc-1",
                                    "harness": "opencode",
                                    "model": "openrouter/ds",
                                }
                            ],
                            timeout_s=5.0,
                        )
                    )
                except BaseException as exc:  # pragma: no cover - surfaced by assert below
                    probe_errors.append(exc)

            t = threading.Thread(target=_run_probe, daemon=True)
            t.start()
            assert started.wait(timeout=3.0), "probe did not start"

            # 1) Another connection (Unix socket) must not stall while probe is blocked.
            t0 = time.monotonic()
            runs = client_a.runs()
            front_st = client_a.front_status()
            cross_elapsed = time.monotonic() - t0
            assert runs == []
            assert front_st["state"] == "stopped"
            assert cross_elapsed < 0.5

            # 2) The SAME WebSocket connection must also serve concurrent RPCs immediately.
            t1 = time.monotonic()
            same_conn_runs = ws_client.runs()
            same_conn_front = ws_client.front_read(lines=20)
            same_elapsed = time.monotonic() - t1
            assert same_conn_runs == []
            assert "status" in same_conn_front
            assert same_elapsed < 0.5

            release.set()
            t.join(timeout=5.0)
            assert not t.is_alive()
            assert not probe_errors
            assert probe_result["ok"] is True
            assert probe_result["agents"][0]["verdict"] == "ready"
    finally:
        release.set()
        daemon.close()


@pytest.mark.integration
def test_front_mcp_agents_probe_supports_agents_preview_id_and_run_id(tmp_path: Path) -> None:
    oc_driver = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")
    sessions = FakeSessionAdapter()
    drivers: dict[str, HarnessDriverPort] = {
        "opencode": oc_driver,
        "codex": FakeHarnessDriver("codex", default_model="gpt-6.2-sol"),
    }
    checkers: dict[str, HealthCheckerPort] = {
        "opencode": LocalHealthChecker(
            oc_driver, sessions, which=lambda b: f"/usr/bin/{b}", probe=False
        ),
        "codex": FakeHealthChecker("codex"),
    }
    daemon = LocalSwarmd(
        tmp_path / "state",
        learning_home=tmp_path / "learning",
        session="fake",
        drivers=drivers,
        health_checkers=checkers,
    ).start()
    try:
        _user_token, op_token = ensure_tokens(daemon.paths)
        with SwarmClient.connect_unix(str(daemon.paths.socket), token=op_token) as client:
            server = OperatorMcpServer(client)
            listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert listed is not None
            tools = {t["name"]: t for t in listed["result"]["tools"]}
            assert AGENTS_PROBE_TOOL in tools
            assert tools[AGENTS_PROBE_TOOL]["annotations"]["readOnlyHint"] is True

            # 1) Direct agents list with one healthy codex + one invalid-prefix opencode.
            direct = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": AGENTS_PROBE_TOOL,
                        "arguments": {
                            "agents": [
                                {"agent_id": "c1", "harness": "codex", "model": "gpt-6.2-sol"},
                                {
                                    "agent_id": "oc-bad",
                                    "harness": "opencode",
                                    "model": "deepseek-no-prefix",
                                },
                            ],
                            "live": False,
                        },
                    },
                }
            )
            assert direct is not None
            sc = direct["result"]["structuredContent"]
            assert sc["ok"] is False
            by_id = {a["agent_id"]: a for a in sc["agents"]}
            assert by_id["c1"]["verdict"] == "ready"
            assert by_id["oc-bad"]["verdict"] == "unreachable"
            assert by_id["oc-bad"]["error_kind"] == "invalid_model_prefix"

            # 2) Probe via preview_id from run_create_preview (must stay read-only!).
            pv = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "run_create_preview",
                        "arguments": {
                            "aim": "Verify preview probe",
                            "working_dir": str(tmp_path),
                            "overrides": {
                                "agents": [
                                    {"agent_id": "c1", "harness": "codex", "model": "gpt-6.2-sol"}
                                ]
                            },
                        },
                    },
                }
            )
            assert pv is not None
            preview_id = pv["result"]["structuredContent"]["preview_id"]
            via_pv = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": AGENTS_PROBE_TOOL,
                        "arguments": {"preview_id": preview_id, "live": False},
                    },
                }
            )
            assert via_pv is not None
            pv_sc = via_pv["result"]["structuredContent"]
            assert pv_sc["ok"] is True
            assert [a["agent_id"] for a in pv_sc["agents"]] == ["c1"]
            assert client.runs() == [], "agents_probe must remain strictly read-only"
    finally:
        daemon.close()


@pytest.mark.integration
def test_cli_doctor_roster_and_run_exit_codes_and_json(tmp_path: Path) -> None:
    oc_driver = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")
    sessions = FakeSessionAdapter()
    drivers: dict[str, HarnessDriverPort] = {
        "opencode": oc_driver,
        "codex": FakeHarnessDriver("codex", default_model="gpt-6.2-sol"),
    }
    checkers: dict[str, HealthCheckerPort] = {
        "opencode": LocalHealthChecker(
            oc_driver, sessions, which=lambda b: f"/usr/bin/{b}", probe=False
        ),
        "codex": FakeHealthChecker("codex"),
    }
    daemon = LocalSwarmd(
        tmp_path / "state",
        learning_home=tmp_path / "learning",
        session="fake",
        drivers=drivers,
        health_checkers=checkers,
    ).start()
    try:
        good_cfg = tmp_path / "good_swarm.json"
        good_cfg.write_text(
            json.dumps(
                {
                    "agents": [
                        {"agent_id": "c1", "harness": "codex", "model": "gpt-6.2-sol"},
                        {
                            "agent_id": "oc1",
                            "harness": "opencode",
                            "model": "openrouter/~deepseek/deepseek-flash-latest",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        out_ok = io.StringIO()
        rc_ok = cli_main(
            [
                "--state-dir",
                str(daemon.paths.state_dir),
                "--no-autostart",
                "--json",
                "doctor",
                "--roster",
                str(good_cfg),
                "--no-live",
            ],
            out=out_ok,
        )
        assert rc_ok == EXIT_OK
        payload = json.loads(out_ok.getvalue())
        assert payload["ok"] is True
        assert payload["summary"]["ready"] == 2

        bad_cfg = tmp_path / "bad_swarm.json"
        bad_cfg.write_text(
            json.dumps(
                {
                    "agents": [
                        {"agent_id": "oc-bad", "harness": "opencode", "model": "deepseek-no-slash"}
                    ]
                }
            ),
            encoding="utf-8",
        )
        out_bad = io.StringIO()
        rc_bad = cli_main(
            [
                "--state-dir",
                str(daemon.paths.state_dir),
                "--no-autostart",
                "doctor",
                "--roster",
                str(bad_cfg),
                "--no-live",
            ],
            out=out_bad,
        )
        assert rc_bad == EXIT_REJECTED
        assert "invalid_model_prefix" in out_bad.getvalue()
    finally:
        daemon.close()
