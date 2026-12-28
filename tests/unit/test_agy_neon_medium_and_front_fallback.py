"""M13 unit tests: AgyHarnessDriver Neon Medium resolution & FrontAgentService auto-fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.health_fake import FakeHealthChecker
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.surface import PackStore
from swarmh.core.daemon.front import (
    FALLBACK_PAIRING,
    PRIMARY_PAIRING,
    FrontAgentService,
)
from swarmh.core.domain import (
    CheckStatus,
    HarnessLaunchRequest,
    HealthCheckItem,
    PreflightReport,
    PreflightRequest,
    RunId,
    SendReceipt,
    SessionError,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("effort", "expected_model"),
    [
        ("medium", "gemini-4-neon-medium"),
        ("low", "gemini-4-neon-low"),
        ("high", "gemini-4-neon-high"),
        ("xhigh", "gemini-4-neon-xhigh"),
        (None, "gemini-4-neon-high"),
    ],
)
def test_agy_driver_resolves_neon_model_for_effort_tier(
    tmp_path: Path, effort: str | None, expected_model: str
) -> None:
    driver = AgyHarnessDriver(
        agy_binary="agy",
        harness_version="1.6.2",
        settings_path=tmp_path / "settings.json",
    )
    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_front"),
            agent_id="front",
            model="neon",
            effort=effort,
            cwd=str(tmp_path),
            permission_profile="read_only",
        )
    )
    assert plan.resolved_settings.resolved_model == expected_model
    expected_eff = effort or "high"
    assert plan.resolved_settings.resolved_effort == expected_eff
    assert plan.spawn_spec.argv[:5] == (
        "agy",
        "--model",
        expected_model,
        "--effort",
        expected_eff,
    )


class _UnhealthyHealthChecker(FakeHealthChecker):
    def __init__(self, harness: str, detail: str) -> None:
        super().__init__(harness)
        self._detail = detail

    def preflight(self, request: PreflightRequest) -> PreflightReport:
        _ = request
        return PreflightReport(
            items=(HealthCheckItem(name="binary", status=CheckStatus.FAIL, detail=self._detail),),
            harness_version="unknown",
        )


def _unhealthy_checker(harness: str, detail: str) -> FakeHealthChecker:
    return _UnhealthyHealthChecker(harness, detail)


@pytest.mark.unit
def test_front_agent_uses_agy_neon_medium_when_healthy_and_cleans_surface_on_stop(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    work = tmp_path / "repo"
    work.mkdir()
    sessions = FakeSessionAdapter()
    agy_driver = AgyHarnessDriver(
        agy_binary="agy",
        harness_version="1.6.2",
        settings_path=tmp_path / "agy_settings.json",
    )
    oc_driver = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")

    svc = FrontAgentService(
        state_dir=state,
        session_port=sessions,
        drivers={"agy": agy_driver, "opencode": oc_driver},
        pack_store=PackStore(state),
        health_checkers={
            "agy": FakeHealthChecker("agy"),
            "opencode": FakeHealthChecker("opencode"),
        },
        working_dir=str(work),
        probe_preflight=True,
    )
    try:
        st = svc.ensure({"run_id": "run_1"})
        assert st["running"] is True
        assert st["harness"] == PRIMARY_PAIRING.harness == "agy"
        assert st["model"] == "gemini-4-neon-medium"
        assert st["effort"] == "medium"
        assert st["fallback_used"] is False
        assert st["focus_run_id"] == "run_1"
        assert st["attach_command"] == ["hc", "attach", st["session_id"]]
        rec = sessions._sessions[st["session_id"]]
        assert "--mode" in rec.argv
        assert rec.argv[rec.argv.index("--mode") + 1] == "auto"
        # Isolated front surface materialized strictly inside <state>/front/surface.
        surface_dir = state / "front" / "surface"
        assert surface_dir.is_dir()
        assert list(work.iterdir()) == []

        stopped = svc.stop()
        assert stopped["stopped"] is True
        assert not surface_dir.exists()
    finally:
        svc.close()


@pytest.mark.unit
def test_front_agent_falls_back_to_opencode_when_agy_unhealthy_on_preflight(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    sessions = FakeSessionAdapter()
    svc = FrontAgentService(
        state_dir=state,
        session_port=sessions,
        drivers={
            "agy": FakeHarnessDriver("agy"),
            "opencode": FakeHarnessDriver("opencode"),
        },
        pack_store=PackStore(state),
        health_checkers={
            "agy": _unhealthy_checker("agy", "agy binary missing"),
            "opencode": FakeHealthChecker("opencode"),
        },
        working_dir=str(tmp_path),
        probe_preflight=True,
    )
    try:
        st = svc.ensure()
        assert st["running"] is True
        assert st["harness"] == FALLBACK_PAIRING.harness == "opencode"
        assert st["model"] == FALLBACK_PAIRING.model
        assert st["fallback_used"] is True
        assert "agy binary missing" in str(st["fallback_reason"])
    finally:
        svc.close()


@pytest.mark.unit
def test_front_agent_falls_back_to_opencode_on_quota_limit_during_send(tmp_path: Path) -> None:
    state = tmp_path / "state"
    sessions = FakeSessionAdapter()
    svc = FrontAgentService(
        state_dir=state,
        session_port=sessions,
        drivers={
            "agy": FakeHarnessDriver("agy"),
            "opencode": FakeHarnessDriver("opencode"),
        },
        pack_store=PackStore(state),
        health_checkers={
            "agy": FakeHealthChecker("agy"),
            "opencode": FakeHealthChecker("opencode"),
        },
        working_dir=str(tmp_path),
        probe_preflight=True,
    )
    try:
        st1 = svc.ensure()
        assert st1["harness"] == "agy"
        primary_sid = str(st1["session_id"])

        # Simulate QUOTA_EXHAUSTED when sending to the primary agy session.
        orig_send = sessions.send

        def _quota_on_primary(
            session_id: str,
            message: str,
            *,
            wait_until_idle: bool = True,
            force: bool = False,
            timeout_s: float | None = None,
        ) -> SendReceipt:
            if session_id == primary_sid:
                raise SessionError("QUOTA_EXHAUSTED: agy quota limit reached")
            return orig_send(
                session_id,
                message,
                wait_until_idle=wait_until_idle,
                force=force,
                timeout_s=timeout_s,
            )

        sessions.send = _quota_on_primary  # type: ignore[method-assign]
        res = svc.send({"text": "plan my bugfix run"})
        assert res["sent"] is True
        assert res["status"]["harness"] == "opencode"
        assert res["status"]["model"] == FALLBACK_PAIRING.model
        assert res["status"]["fallback_used"] is True
        assert "QUOTA_EXHAUSTED" in str(res["status"]["fallback_reason"])
    finally:
        svc.close()
