"""Pure preflight-health domain model (M6-T2, arch_summary.md §10.2.1, ADR 0010)."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.ids import RunId


class HealthVerdict(StrEnum):
    """Preflight verdict for a pairing in a working directory."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


SPAWNABLE_VERDICTS: frozenset[HealthVerdict] = frozenset(
    {HealthVerdict.HEALTHY, HealthVerdict.DEGRADED}
)


class CheckStatus(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class HealthCheckItem:
    """One static or dynamic check with its evidence."""

    name: str
    status: CheckStatus
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status.value, "detail": self.detail}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HealthCheckItem:
        return cls(
            name=str(data["name"]),
            status=CheckStatus(str(data["status"])),
            detail=str(data.get("detail", "")),
        )


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """Result of a bounded throwaway-session response probe."""

    attempted: bool
    responded: bool = False
    latency_s: float | None = None
    detail: str = ""
    cost_usd: float = 0.0
    error_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "attempted": self.attempted,
            "responded": self.responded,
            "latency_s": self.latency_s,
            "detail": self.detail,
            "cost_usd": round(float(self.cost_usd), 10),
        }
        if self.error_kind is not None:
            out["error_kind"] = self.error_kind
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProbeOutcome:
        latency = data.get("latency_s")
        raw_kind = data.get("error_kind")
        return cls(
            attempted=bool(data.get("attempted", False)),
            responded=bool(data.get("responded", False)),
            latency_s=float(latency) if latency is not None else None,
            detail=str(data.get("detail", "")),
            cost_usd=float(data.get("cost_usd", 0.0)),
            error_kind=str(raw_kind) if raw_kind is not None else None,
        )


@dataclass(frozen=True, slots=True)
class PreflightRequest:
    """What to check: one pairing (harness, model, effort, options) in one working directory."""

    run_id: RunId
    check_id: str
    harness: str
    model: str
    working_dir: str | None = None
    effort: str | None = None
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    probe_timeout_s: float | None = None
    live: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.options, MappingProxyType):
            object.__setattr__(self, "options", MappingProxyType(copy.deepcopy(dict(self.options))))


@dataclass(frozen=True, slots=True)
class PreflightReport:
    """Evidence a `HealthCheckerPort` returns; the verdict is derived by `classify_preflight`."""

    items: tuple[HealthCheckItem, ...] = ()
    probe: ProbeOutcome | None = None
    missing_capabilities: tuple[str, ...] = ()
    harness_version: str | None = None


def classify_preflight(report: PreflightReport) -> HealthVerdict:
    """`fail` or unanswered probe -> unhealthy; `warn`/missing capability -> degraded."""
    if any(item.status is CheckStatus.FAIL for item in report.items):
        return HealthVerdict.UNHEALTHY
    if report.probe is not None and report.probe.attempted and not report.probe.responded:
        return HealthVerdict.UNHEALTHY
    if report.missing_capabilities or any(i.status is CheckStatus.WARN for i in report.items):
        return HealthVerdict.DEGRADED
    return HealthVerdict.HEALTHY


def preflight_cache_key(
    *,
    harness: str,
    identity: str,
    model: str,
    effort: str | None,
    options: Mapping[str, Any],
) -> str:
    """Stable cache key; `identity` carries harness version + directory fingerprint."""
    canonical = json.dumps(
        {
            "harness": harness,
            "identity": identity,
            "model": model,
            "effort": effort,
            "options": dict(options),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "pf_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


RUNTIME_HEALTH_STATES: frozenset[str] = frozenset(
    {"healthy", "degraded", "stalled", "unresponsive", "blocked"}
)


@dataclass(frozen=True, slots=True)
class StalenessThresholds:
    """Deterministic runtime watchdog thresholds (seconds / counts), arch §10.2.2, ADR 0011.

    `by_protocol` overrides any field per active interaction protocol (phase-aware thresholds).
    """

    watch_interval_s: float = 30.0
    idle_no_progress_s: float = 300.0
    working_no_progress_s: float = 900.0
    no_liveness_s: float = 1200.0
    token_burn_without_progress: int = 200_000
    repeated_output_count: int = 3
    phase_grace_s: float = 60.0
    blocked_auth_startup_grace_s: float = 15.0
    by_protocol: Mapping[str, Mapping[str, float]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def with_overrides(self, overrides: Mapping[str, Any] | None) -> StalenessThresholds:
        """Return thresholds with validated scalar field overrides applied (pure)."""
        if not overrides:
            return self
        float_fields = {
            "watch_interval_s",
            "idle_no_progress_s",
            "working_no_progress_s",
            "no_liveness_s",
            "phase_grace_s",
        }
        nonneg_float_fields = {"blocked_auth_startup_grace_s"}
        int_fields = {"token_burn_without_progress", "repeated_output_count"}
        values: dict[str, Any] = {}
        for key, raw in overrides.items():
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)) and (
                (key in float_fields and float(raw) > 0)
                or (key in nonneg_float_fields and float(raw) >= 0)
            ):
                values[key] = float(raw)
            elif key in int_fields and isinstance(raw, int) and raw > 0:
                values[key] = int(raw)
        if not values:
            return self
        return StalenessThresholds(
            watch_interval_s=values.get("watch_interval_s", self.watch_interval_s),
            idle_no_progress_s=values.get("idle_no_progress_s", self.idle_no_progress_s),
            working_no_progress_s=values.get("working_no_progress_s", self.working_no_progress_s),
            no_liveness_s=values.get("no_liveness_s", self.no_liveness_s),
            token_burn_without_progress=values.get(
                "token_burn_without_progress", self.token_burn_without_progress
            ),
            repeated_output_count=values.get("repeated_output_count", self.repeated_output_count),
            phase_grace_s=values.get("phase_grace_s", self.phase_grace_s),
            blocked_auth_startup_grace_s=values.get(
                "blocked_auth_startup_grace_s", self.blocked_auth_startup_grace_s
            ),
            by_protocol=self.by_protocol,
        )

    def for_protocol(self, protocol: str | None) -> StalenessThresholds:
        override = self.by_protocol.get(protocol or "", {})
        if not override:
            return self
        return self.with_overrides(override)


def pairing_key(harness: str, model: str, working_dir: str | None) -> str:
    """Projection lookup key for the latest verdict of a pairing in a directory."""
    return f"{harness}|{model}|{working_dir or ''}"


__all__ = [
    "RUNTIME_HEALTH_STATES",
    "SPAWNABLE_VERDICTS",
    "CheckStatus",
    "HealthCheckItem",
    "HealthVerdict",
    "PreflightReport",
    "PreflightRequest",
    "ProbeOutcome",
    "StalenessThresholds",
    "classify_preflight",
    "pairing_key",
    "preflight_cache_key",
]
