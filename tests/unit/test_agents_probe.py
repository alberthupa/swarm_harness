"""Unit tests for CORE-01 pre-run agent responsiveness & quota probes."""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.health_fake import FakeHealthChecker
from swarmh.adapters.health_local import LocalHealthChecker, classify_probe_error
from swarmh.adapters.session_fake import FakeSessionAdapter, FakeSessionScript, FakeTurnStep
from swarmh.core.daemon.probe import AgentProbeService
from swarmh.core.domain import (
    CheckStatus,
    HealthCheckItem,
    HealthVerdict,
    PreflightReport,
    PreflightRequest,
    ProbeOutcome,
    RunId,
    SessionState,
    SessionStatus,
)
from swarmh.core.kernel import CommandBus


def _expected_nonce(check_id: str) -> str:
    return "PREFLIGHT-" + hashlib.sha256(check_id.encode("utf-8")).hexdigest()[:8].upper()


class _SlowHealthChecker:
    """Minimal HealthCheckerPort fixture with configurable delay and scripted outcomes."""

    def __init__(
        self,
        harness_id: str,
        *,
        delay_s: float = 0.0,
        verdict: str = "healthy",
        error_kind: str | None = None,
        detail: str = "ok",
        latency_s: float | None = None,
        missing_capabilities: tuple[str, ...] = ("cost_reporting",),
    ) -> None:
        self._harness_id = harness_id
        self._delay_s = delay_s
        self._verdict = verdict
        self._error_kind = error_kind
        self._detail = detail
        self._latency_s = latency_s
        self._missing_capabilities = missing_capabilities
        self.calls: list[PreflightRequest] = []
        self._lock = threading.Lock()

    @property
    def harness_id(self) -> str:
        return self._harness_id

    def cache_identity(self, request: PreflightRequest) -> str:
        return f"slow-1.0|{request.working_dir or ''}"

    def preflight(self, request: PreflightRequest) -> PreflightReport:
        with self._lock:
            self.calls.append(request)
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        base = (HealthCheckItem("binary", CheckStatus.PASS, f"/usr/bin/{self._harness_id}"),)
        if self._verdict == "healthy":
            return PreflightReport(
                items=(*base, HealthCheckItem("model", CheckStatus.PASS, request.model)),
                probe=ProbeOutcome(
                    attempted=request.live,
                    responded=request.live,
                    latency_s=(
                        self._latency_s
                        if self._latency_s is not None
                        else (self._delay_s if request.live else 0.005)
                    ),
                    detail=self._detail if request.live else "static check only",
                ),
                missing_capabilities=self._missing_capabilities,
                harness_version="1.0.0",
            )
        if self._verdict == "degraded":
            return PreflightReport(
                items=(*base, HealthCheckItem("model", CheckStatus.WARN, self._detail)),
                probe=ProbeOutcome(
                    attempted=request.live,
                    responded=request.live,
                    latency_s=self._latency_s or 0.1,
                    detail="ok",
                ),
                missing_capabilities=self._missing_capabilities,
                harness_version="1.0.0",
            )
        return PreflightReport(
            items=(*base, HealthCheckItem("model", CheckStatus.PASS, request.model)),
            probe=ProbeOutcome(
                attempted=True,
                responded=False,
                latency_s=self._latency_s or 0.1,
                detail=self._detail,
                error_kind=self._error_kind,
            ),
            missing_capabilities=self._missing_capabilities,
            harness_version="1.0.0",
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("output", "reason", "timed_out", "expected_kind"),
    [
        (
            "Error: You exceeded your current quota, insufficient_quota",
            None,
            False,
            "quota_exhausted",
        ),
        ("HTTP 429 Too Many Requests: rate limit exceeded", None, False, "rate_limit"),
        ("HTTP 401 Unauthorized: Invalid API key provided", None, False, "auth_error"),
        ("Error: provider not found for model foo", None, False, "invalid_model_prefix"),
        ("Error: model_not_found: bad-model-xyz", None, False, "model_unavailable"),
        ("still thinking...", None, True, "timeout"),
        ("random unrelated output", None, False, "probe_failed"),
    ],
)
def test_classify_probe_error_covers_actionable_failure_modes(
    output: str,
    reason: str | None,
    timed_out: bool,
    expected_kind: str,
) -> None:
    st = SessionStatus(session_id="s1", state=SessionState.ERROR, reason=reason) if reason else None
    kind, detail = classify_probe_error(
        output,
        st,
        expected="PREFLIGHT-1234ABCD",
        timed_out=timed_out,
        timeout_s=5.0,
    )
    assert kind == expected_kind
    assert detail


@pytest.mark.unit
def test_local_checker_rejects_opencode_missing_provider_prefix_and_accepts_valid_multi(
    tmp_path: Path,
) -> None:
    sessions = FakeSessionAdapter()
    driver = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")
    checker = LocalHealthChecker(
        driver,
        sessions,
        which=lambda b: f"/usr/bin/{b}",
    )

    bad = checker.preflight(
        PreflightRequest(
            run_id=RunId("r_bad"),
            check_id="chk_bad_prefix",
            harness="opencode",
            model="deepseek-flash-latest",
            working_dir=str(tmp_path),
            live=False,
        )
    )
    by_name = {item.name: item for item in bad.items}
    assert by_name["model_prefix"].status is CheckStatus.FAIL
    assert bad.probe is None

    good = checker.preflight(
        PreflightRequest(
            run_id=RunId("r_good"),
            check_id="chk_good_prefix",
            harness="opencode",
            model="openrouter/deepseek/deepseek-chat",
            working_dir=str(tmp_path),
            live=False,
        )
    )
    good_by_name = {item.name: item for item in good.items}
    assert "model_prefix" not in good_by_name
    assert good_by_name["model"].status is CheckStatus.PASS
    assert good.probe is not None and not good.probe.attempted
    assert sessions.list_sessions() == ()


@pytest.mark.unit
def test_local_checker_classifies_quota_exhausted_from_probe_output(tmp_path: Path) -> None:
    sessions = FakeSessionAdapter(default_script=FakeSessionScript(echo_input=False))
    sessions.register_script(
        "preflight-chk_quota",
        FakeSessionScript(
            echo_input=False,
            steps=(
                FakeTurnStep(
                    response_lines=("Error: You have reached your usage limit / quota exceeded.",)
                ),
            ),
        ),
    )
    checker = LocalHealthChecker(
        FakeHarnessDriver("codex", default_model="gpt-6.2-sol"),
        sessions,
        which=lambda b: f"/usr/bin/{b}",
    )
    report = checker.preflight(
        PreflightRequest(
            run_id=RunId("r_q"),
            check_id="chk_quota",
            harness="codex",
            model="gpt-6.2-sol",
            working_dir=str(tmp_path),
            probe_timeout_s=1.0,
        )
    )
    assert report.probe is not None
    assert report.probe.attempted and not report.probe.responded
    assert report.probe.error_kind == "quota_exhausted"
    assert "quota" in report.probe.detail.lower()


@pytest.mark.unit
def test_agent_probe_service_runs_distinct_pairings_in_parallel_and_deduplicates(
    tmp_path: Path,
) -> None:
    c_codex = _SlowHealthChecker("codex", delay_s=0.22, verdict="healthy")
    c_agy = _SlowHealthChecker("agy", delay_s=0.22, verdict="healthy")
    c_oc = _SlowHealthChecker(
        "opencode",
        delay_s=0.22,
        verdict="unhealthy",
        error_kind="quota_exhausted",
        detail="quota exceeded",
    )
    service = AgentProbeService(
        drivers={
            "codex": FakeHarnessDriver("codex", default_model="gpt-6.2-sol"),
            "agy": FakeHarnessDriver("agy", default_model="gemini-4-neon-high"),
            "opencode": FakeHarnessDriver("opencode", default_model="openrouter/ds"),
        },
        health_checkers={"codex": c_codex, "agy": c_agy, "opencode": c_oc},
        bus=CommandBus(),
        runtime_lock=threading.RLock(),
        default_working_dir=str(tmp_path),
    )

    t0 = time.monotonic()
    res = service.probe(
        {
            "agents": [
                {"agent_id": "codex-1", "harness": "codex", "model": "gpt-6.2-sol"},
                {"agent_id": "codex-2", "harness": "codex", "model": "gpt-6.2-sol"},
                {"agent_id": "agy-1", "harness": "agy", "model": "gemini-4-neon-high"},
                {"agent_id": "oc-1", "harness": "opencode", "model": "openrouter/ds"},
            ],
            "timeout_s": 5.0,
        }
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.55, f"expected parallel probes (~0.22s), took {elapsed:.2f}s"
    assert len(c_codex.calls) == 1, "duplicate (harness, model) pairing must be probed once"
    assert len(c_agy.calls) == 1
    assert len(c_oc.calls) == 1
    assert res["ok"] is False
    assert res["summary"] == {
        "total": 4,
        "ready": 3,
        "degraded": 0,
        "unreachable": 1,
        "unique_pairings": 3,
    }
    by_id: dict[str, Any] = {a["agent_id"]: a for a in res["agents"]}
    assert by_id["codex-1"]["verdict"] == "ready"
    assert by_id["codex-2"]["verdict"] == "ready"
    assert by_id["codex-1"]["missing_capabilities"] == ["cost_reporting"]
    assert by_id["agy-1"]["verdict"] == "ready"
    assert by_id["oc-1"]["verdict"] == "unreachable"
    assert by_id["oc-1"]["error_kind"] == "quota_exhausted"


@pytest.mark.unit
def test_agent_probe_service_handles_unknown_harness_bad_effort_and_degraded_latency(
    tmp_path: Path,
) -> None:
    codex_driver = CodexHarnessDriver(codex_binary="codex", harness_version="0.174.0")
    slow_ok = _SlowHealthChecker("codex", latency_s=1.5, verdict="healthy")
    warn_fake = FakeHealthChecker("agy")
    warn_fake.script("gemini-4-neon-high", HealthVerdict.DEGRADED, detail="unverified tier")

    service = AgentProbeService(
        drivers={
            "codex": codex_driver,
            "agy": FakeHarnessDriver("agy", default_model="gemini-4-neon-high"),
        },
        health_checkers={"codex": slow_ok, "agy": warn_fake},
        bus=CommandBus(),
        runtime_lock=threading.RLock(),
        default_working_dir=str(tmp_path),
    )

    res = service.probe(
        {
            "agents": [
                {"agent_id": "slow-codex", "harness": "codex", "model": "sol", "effort": "high"},
                {"agent_id": "bad-effort", "harness": "codex", "model": "sol", "effort": "turbo"},
                {"agent_id": "warn-agy", "harness": "agy", "model": "gemini-4-neon-high"},
                {"agent_id": "ghost", "harness": "nonexistent", "model": "m"},
            ],
            "degraded_latency_ms": 1000,
        }
    )
    by_id = {a["agent_id"]: a for a in res["agents"]}
    assert by_id["slow-codex"]["verdict"] == "degraded"
    assert by_id["slow-codex"]["resolved_model"] == "gpt-6.2-sol"
    assert "slow response" in by_id["slow-codex"]["detail"]
    assert by_id["bad-effort"]["verdict"] == "unreachable"
    assert by_id["bad-effort"]["error_kind"] == "invalid_config"
    assert by_id["warn-agy"]["verdict"] == "degraded"
    assert by_id["ghost"]["verdict"] == "unreachable"
    assert by_id["ghost"]["error_kind"] == "unknown_harness"


@pytest.mark.unit
def test_opencode_live_probe_uses_initial_prompt_flag_and_fast_fails_on_provider_error(
    tmp_path: Path,
) -> None:
    class _PromptCapturingSessionPort(FakeSessionAdapter):
        def __init__(self, reply_line: str) -> None:
            super().__init__()
            self._reply_line = reply_line
            self.spawned_argvs: list[tuple[str, ...]] = []
            self.send_called = 0

        def spawn(self, spec: Any) -> str:
            self.spawned_argvs.append(tuple(spec.argv))
            sid = super().spawn(spec)
            self.register_script(
                spec.agent_id,
                FakeSessionScript(
                    echo_input=False,
                    steps=(FakeTurnStep(response_lines=(self._reply_line,)),),
                ),
            )
            return sid

        def send(
            self,
            session_id: str,
            text: str,
            *,
            wait_until_idle: bool = False,
            timeout_s: float | None = None,
            force: bool = False,
        ) -> Any:
            self.send_called += 1
            return super().send(
                session_id, text, wait_until_idle=wait_until_idle, timeout_s=timeout_s, force=force
            )

        def read(self, session_id: str, *, tail_lines: int | None = None) -> str:
            del session_id, tail_lines
            return self._reply_line + "\n"

    driver = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")
    ok_port = _PromptCapturingSessionPort(_expected_nonce("chk_oc_live"))
    ok_checker = LocalHealthChecker(driver, ok_port, which=lambda b: f"/usr/bin/{b}")
    ok_report = ok_checker.preflight(
        PreflightRequest(
            run_id=RunId("r_oc_ok"),
            check_id="chk_oc_live",
            harness="opencode",
            model="openrouter/~deepseek/deepseek-flash-latest",
            working_dir=str(tmp_path),
            probe_timeout_s=5.0,
        )
    )
    assert ok_port.send_called == 0, "opencode probe must submit via --prompt, not post-spawn send"
    assert "--prompt" in ok_port.spawned_argvs[0]
    assert ok_report.probe is not None and ok_report.probe.responded

    err_port = _PromptCapturingSessionPort("Error: model_not_found: openrouter/bogus-model")
    err_checker = LocalHealthChecker(driver, err_port, which=lambda b: f"/usr/bin/{b}")
    t0 = time.monotonic()
    err_report = err_checker.preflight(
        PreflightRequest(
            run_id=RunId("r_oc_err"),
            check_id="chk_oc_err",
            harness="opencode",
            model="openrouter/bogus-model",
            working_dir=str(tmp_path),
            probe_timeout_s=10.0,
        )
    )
    assert time.monotonic() - t0 < 2.0, "provider error should fast-fail instead of waiting timeout"
    assert err_report.probe is not None and not err_report.probe.responded
    assert err_report.probe.error_kind == "model_unavailable"
