"""Unit tests for M6-T2 preflight health: verdict rules, cache key, checkers, monitor guards."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.health_fake import FakeHealthChecker
from swarm_harness.adapters.health_local import LocalHealthChecker, directory_fingerprint
from swarm_harness.adapters.session_fake import FakeSessionAdapter, FakeSessionScript, FakeTurnStep
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CheckStatus,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    HealthCheckerPort,
    HealthCheckItem,
    HealthVerdict,
    PreflightReport,
    PreflightRequest,
    PrimitiveMode,
    ProbeOutcome,
    RunId,
    classify_preflight,
    pairing_key,
    preflight_cache_key,
)
from swarm_harness.core.kernel import CommandBus
from swarm_harness.core.planes.execution import HealthMonitor

RUN = RunId("run_unit_pf")


def _req(check_id: str = "hc_unit_0001", **kw: object) -> PreflightRequest:
    base: dict[str, object] = {"run_id": RUN, "check_id": check_id, "harness": "fake", "model": "m"}
    base.update(kw)
    return PreflightRequest(**base)  # type: ignore[arg-type]


# --- verdict + keys ------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("items", "probe", "missing", "expected"),
    [
        ((CheckStatus.PASS,), ProbeOutcome(attempted=True, responded=True), (), "healthy"),
        ((CheckStatus.PASS,), None, (), "healthy"),
        ((CheckStatus.PASS,), ProbeOutcome(attempted=False), (), "healthy"),
        ((CheckStatus.WARN,), None, (), "degraded"),
        ((CheckStatus.PASS,), None, ("cost_reporting",), "degraded"),
        ((CheckStatus.WARN, CheckStatus.FAIL), None, (), "unhealthy"),
        ((CheckStatus.PASS,), ProbeOutcome(attempted=True, responded=False), (), "unhealthy"),
    ],
)
def test_classify_preflight(
    items: tuple[CheckStatus, ...],
    probe: ProbeOutcome | None,
    missing: tuple[str, ...],
    expected: str,
) -> None:
    report = PreflightReport(
        items=tuple(HealthCheckItem(f"c{i}", st) for i, st in enumerate(items)),
        probe=probe,
        missing_capabilities=missing,
    )
    assert classify_preflight(report) is HealthVerdict(expected)


@pytest.mark.unit
def test_cache_key_is_stable_and_sensitive_to_every_dimension() -> None:
    base = {"harness": "h", "identity": "v1|fp", "model": "m", "effort": None, "options": {"a": 1}}
    key = preflight_cache_key(**base)  # type: ignore[arg-type]
    assert key == preflight_cache_key(**{**base, "options": {"a": 1}})  # type: ignore[arg-type]
    for field_name, value in (
        ("harness", "h2"),
        ("identity", "v2|fp"),
        ("model", "m2"),
        ("effort", "high"),
        ("options", {"a": 2}),
    ):
        assert preflight_cache_key(**{**base, field_name: value}) != key  # type: ignore[arg-type]
    assert pairing_key("h", "m", None) == "h|m|"


# --- fake checker --------------------------------------------------------------------------


@pytest.mark.unit
def test_fake_checker_fixtures_produce_each_verdict() -> None:
    checker = FakeHealthChecker("fake")
    assert isinstance(checker, HealthCheckerPort)
    checker.script("deg", "degraded")
    checker.script("bad", "unhealthy")
    assert classify_preflight(checker.preflight(_req(model="ok"))) is HealthVerdict.HEALTHY
    assert classify_preflight(checker.preflight(_req(model="deg"))) is HealthVerdict.DEGRADED
    assert classify_preflight(checker.preflight(_req(model="bad"))) is HealthVerdict.UNHEALTHY
    assert checker.preflight_calls == 3


# --- local checker -------------------------------------------------------------------------


def _expected_token(check_id: str) -> str:
    return "PREFLIGHT-" + hashlib.sha256(check_id.encode()).hexdigest()[:8].upper()


def _local(
    *,
    which_ok: bool = True,
    reply: str | None = None,
    required_env: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> tuple[LocalHealthChecker, FakeSessionAdapter]:
    sessions = FakeSessionAdapter(default_script=FakeSessionScript(echo_input=False))
    if reply is not None:
        sessions.register_script(
            "preflight-hc_unit_0001",
            FakeSessionScript(echo_input=True, steps=(FakeTurnStep(response_lines=(reply,)),)),
        )
    checker = LocalHealthChecker(
        FakeHarnessDriver("fake", default_model="m"),
        sessions,
        required_env=required_env,
        env=env or {},
        which=(lambda b: f"/usr/bin/{b}") if which_ok else (lambda b: None),
    )
    return checker, sessions


@pytest.mark.unit
def test_local_checker_healthy_when_probe_answers_with_transformed_nonce(tmp_path: Path) -> None:
    checker, sessions = _local(reply=_expected_token("hc_unit_0001"))
    report = checker.preflight(_req(working_dir=str(tmp_path)))
    assert classify_preflight(report) is HealthVerdict.HEALTHY, report
    assert report.probe is not None
    assert report.probe.responded
    assert sessions.list_sessions(run_id=RUN) == (), "probe session must be torn down"


@pytest.mark.unit
def test_local_checker_echo_of_prompt_alone_does_not_count_as_response(tmp_path: Path) -> None:
    checker, _ = _local(reply="sure")
    report = checker.preflight(_req(working_dir=str(tmp_path)))
    assert classify_preflight(report) is HealthVerdict.UNHEALTHY
    assert report.probe is not None
    assert "expected" in report.probe.detail


@pytest.mark.unit
def test_local_checker_static_failures_skip_probe(tmp_path: Path) -> None:
    checker, _ = _local(which_ok=False)
    report = checker.preflight(_req(working_dir=str(tmp_path / "missing")))
    names = {i.name: i.status for i in report.items}
    assert names["binary"] is CheckStatus.FAIL
    assert names["working_dir"] is CheckStatus.FAIL
    assert report.probe is None
    assert classify_preflight(report) is HealthVerdict.UNHEALTHY

    creds, _ = _local(reply=_expected_token("hc_unit_0001"), required_env=("API_KEY",))
    assert {i.name: i.status for i in creds.preflight(_req()).items}["credentials"] is (
        CheckStatus.FAIL
    )


@pytest.mark.unit
@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_local_checker_unwritable_dir_fails_and_changes_fingerprint(tmp_path: Path) -> None:
    ro = tmp_path / "ro"
    ro.mkdir()
    before = directory_fingerprint(str(ro))
    ro.chmod(0o500)
    try:
        checker, _ = _local()
        items = {i.name: i for i in checker.preflight(_req(working_dir=str(ro))).items}
        assert items["working_dir"].status is CheckStatus.FAIL
        assert directory_fingerprint(str(ro)) != before
    finally:
        ro.chmod(0o700)


# --- monitor guards ------------------------------------------------------------------------


def _env(primitive: str, params: dict[str, object], actor: Actor, n: int) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{n}"),
        command_id=CommandId(f"cmd_{n}"),
        run_id=RUN,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.unit
def test_monitor_guards_check_params_and_result_submission() -> None:
    bus = CommandBus()
    HealthMonitor(bus, checkers={"fake": FakeHealthChecker("fake")})
    user = Actor(kind=ActorKind.USER, id="u")

    bad = bus.dispatch(
        _env("health.check", {"harness": "fake", "model": "m", "probe_timeout_seconds": 0}, user, 1)
    )
    assert bad.status is CommandStatus.REJECTED
    assert bad.error_code == "invalid_probe_timeout"

    ok = bus.dispatch(_env("health.check", {"harness": "fake", "model": "m"}, user, 2))
    assert ok.status is CommandStatus.ACCEPTED
    check_id = ok.result["check_id"]
    assert bus.state_store.projections(RUN).health.results[check_id]["verdict"] == "healthy"

    svc = Actor(kind=ActorKind.SERVICE, id="health_monitor")
    result = {"verdict": "healthy", "items": [], "cache_key": "k", "cached": False}
    dup = bus.dispatch(_env("health.checked", {"check_id": check_id, **result}, svc, 3))
    assert dup.error_code == "health_check_already_recorded"
    unknown = bus.dispatch(_env("health.checked", {"check_id": "nope", **result}, svc, 4))
    assert unknown.error_code == "health_check_not_found"
    # Only the health_monitor service principal may submit verdicts.
    forged = bus.dispatch(_env("health.checked", {"check_id": check_id, **result}, user, 5))
    assert forged.status is CommandStatus.REJECTED
    assert forged.error_code == "internal_principal_required"
    other_svc = Actor(kind=ActorKind.SERVICE, id="evaluator_service")
    spoof = bus.dispatch(_env("health.checked", {"check_id": "x", **result}, other_svc, 6))
    assert spoof.status is CommandStatus.REJECTED
