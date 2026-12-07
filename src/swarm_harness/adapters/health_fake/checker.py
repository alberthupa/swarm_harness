"""Scriptable HealthCheckerPort fixtures: healthy / degraded / unhealthy (M6-T2)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from swarm_harness.core.domain import (
    CheckStatus,
    HealthCheckItem,
    HealthVerdict,
    PreflightReport,
    PreflightRequest,
    ProbeOutcome,
)


@dataclass(frozen=True, slots=True)
class FakeHealthScript:
    verdict: HealthVerdict = HealthVerdict.HEALTHY
    detail: str = ""
    missing_capabilities: tuple[str, ...] = ("cost_reporting",)
    probe_cost_usd: float = 0.001
    raise_error: bool = False


class FakeHealthChecker:
    """Deterministic checker; per-model scripts, call counting, settable directory fingerprints."""

    def __init__(self, harness_id: str, *, version: str = "fake-1.0.0") -> None:
        self._harness_id = harness_id
        self._version = version
        self._scripts: dict[str, FakeHealthScript] = {}
        self._fingerprints: dict[str, str] = {}
        self.calls: list[PreflightRequest] = []

    @property
    def harness_id(self) -> str:
        return self._harness_id

    @property
    def preflight_calls(self) -> int:
        return len(self.calls)

    def script(
        self,
        model: str,
        verdict: HealthVerdict | str,
        *,
        detail: str = "",
        missing_capabilities: Sequence[str] = ("cost_reporting",),
        probe_cost_usd: float = 0.001,
        raise_error: bool = False,
    ) -> None:
        self._scripts[model] = FakeHealthScript(
            verdict=HealthVerdict(verdict),
            detail=detail,
            missing_capabilities=tuple(missing_capabilities),
            probe_cost_usd=probe_cost_usd,
            raise_error=raise_error,
        )

    def set_version(self, version: str) -> None:
        self._version = version

    def set_directory_fingerprint(self, working_dir: str, fingerprint: str) -> None:
        self._fingerprints[working_dir] = fingerprint

    def cache_identity(self, request: PreflightRequest) -> str:
        wd = request.working_dir or ""
        return f"{self._version}|{wd}|{self._fingerprints.get(wd, 'fp0')}"

    def preflight(self, request: PreflightRequest) -> PreflightReport:
        self.calls.append(request)
        sc = self._scripts.get(request.model, FakeHealthScript())
        if sc.raise_error:
            msg = sc.detail or "scripted checker failure"
            raise RuntimeError(msg)
        base = (
            HealthCheckItem("binary", CheckStatus.PASS, f"{self._harness_id} found"),
            HealthCheckItem("working_dir", CheckStatus.PASS, request.working_dir or "-"),
        )
        if sc.verdict is HealthVerdict.HEALTHY:
            return PreflightReport(
                items=(*base, HealthCheckItem("model", CheckStatus.PASS, request.model)),
                probe=ProbeOutcome(
                    attempted=True, responded=True, latency_s=0.5, cost_usd=sc.probe_cost_usd
                ),
                harness_version=self._version,
            )
        if sc.verdict is HealthVerdict.DEGRADED:
            return PreflightReport(
                items=(
                    *base,
                    HealthCheckItem("model", CheckStatus.PASS, request.model),
                    HealthCheckItem("telemetry", CheckStatus.WARN, sc.detail or "no cost reports"),
                ),
                probe=ProbeOutcome(
                    attempted=True, responded=True, latency_s=1.0, cost_usd=sc.probe_cost_usd
                ),
                missing_capabilities=sc.missing_capabilities,
                harness_version=self._version,
            )
        return PreflightReport(
            items=(
                *base,
                HealthCheckItem("model", CheckStatus.FAIL, sc.detail or "model rejected"),
            ),
            probe=ProbeOutcome(
                attempted=True,
                responded=False,
                detail="probe timed out",
                cost_usd=sc.probe_cost_usd,
            ),
            harness_version=self._version,
        )


__all__ = ["FakeHealthChecker", "FakeHealthScript"]
