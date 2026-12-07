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

from swarm_harness.core.domain.ids import RunId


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "responded": self.responded,
            "latency_s": self.latency_s,
            "detail": self.detail,
            "cost_usd": round(float(self.cost_usd), 10),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProbeOutcome:
        latency = data.get("latency_s")
        return cls(
            attempted=bool(data.get("attempted", False)),
            responded=bool(data.get("responded", False)),
            latency_s=float(latency) if latency is not None else None,
            detail=str(data.get("detail", "")),
            cost_usd=float(data.get("cost_usd", 0.0)),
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


def pairing_key(harness: str, model: str, working_dir: str | None) -> str:
    """Projection lookup key for the latest verdict of a pairing in a directory."""
    return f"{harness}|{model}|{working_dir or ''}"


__all__ = [
    "SPAWNABLE_VERDICTS",
    "CheckStatus",
    "HealthCheckItem",
    "HealthVerdict",
    "PreflightReport",
    "PreflightRequest",
    "ProbeOutcome",
    "classify_preflight",
    "pairing_key",
    "preflight_cache_key",
]
