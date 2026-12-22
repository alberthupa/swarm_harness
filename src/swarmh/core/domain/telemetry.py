"""Cloud telemetry & trace-sink domain contracts (`TraceSinkPort`, secret redaction, M12).

Pure domain module (stdlib only, no `urllib`/`http`/`socket`/`sqlite3`). Concrete Neon HTTPS
transport lives in `swarmh.adapters.telemetry_neon`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from swarmh.core.domain.errors import SwarmDomainError
from swarmh.core.domain.events import Event

_URL_CREDENTIALS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^:@/\s]+:)([^@/\s]+)(@)")


def redact_database_url(url: str) -> str:
    """Replace any embedded password in a connection URI with `***`."""
    return _URL_CREDENTIALS_RE.sub(r"\1***\3", url)


def redact_secrets(text: str, *, secrets: Sequence[str] = ()) -> str:
    """Scrub URL passwords and any explicit secret literals from diagnostic/error strings."""
    cleaned = redact_database_url(text)
    for secret in secrets:
        if secret and len(secret) >= 3:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


class TraceSinkError(SwarmDomainError):
    """Raised by a `TraceSinkPort` when a remote write fails."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class RunTelemetrySummary:
    """5D run summary row replicated to cloud telemetry (`swarmh_runs`, §4.1)."""

    run_id: str
    instance_id: str
    working_dir: str | None
    repo_fingerprint: str | None
    task_category: str
    genome_id: str | None
    environment_fingerprint: str | None
    outcome: str | None
    verified: bool
    passed: bool
    deliverable_score: float | None
    total_cost_usd: float
    total_tokens: int
    total_tool_calls: int
    total_wall_ms: int | None
    stall_count: int
    escalation_count: int
    safety_violations: int
    trajectory_signature: str
    created_at_ms: int
    finished_at_ms: int | None
    row_json: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "instance_id": self.instance_id,
            "working_dir": self.working_dir,
            "repo_fingerprint": self.repo_fingerprint,
            "task_category": self.task_category,
            "genome_id": self.genome_id,
            "environment_fingerprint": self.environment_fingerprint,
            "outcome": self.outcome,
            "verified": self.verified,
            "passed": self.passed,
            "deliverable_score": self.deliverable_score,
            "total_cost_usd": self.total_cost_usd,
            "total_tokens": self.total_tokens,
            "total_tool_calls": self.total_tool_calls,
            "total_wall_ms": self.total_wall_ms,
            "stall_count": self.stall_count,
            "escalation_count": self.escalation_count,
            "safety_violations": self.safety_violations,
            "trajectory_signature": self.trajectory_signature,
            "created_at_ms": self.created_at_ms,
            "finished_at_ms": self.finished_at_ms,
            "row_json": dict(self.row_json),
        }


@dataclass(frozen=True, slots=True)
class TelemetryFlushResult:
    """Outcome of one synchronous or background telemetry flush cycle."""

    enabled: bool
    events_pushed: int = 0
    runs_pushed: int = 0
    genomes_pushed: int = 0
    verdicts_pushed: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "events_pushed": self.events_pushed,
            "runs_pushed": self.runs_pushed,
            "genomes_pushed": self.genomes_pushed,
            "verdicts_pushed": self.verdicts_pushed,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class TelemetryStatus:
    """Read-only telemetry sync status returned by `telemetry.status` (never contains secrets)."""

    enabled: bool
    configured: bool
    sink_kind: str
    instance_id: str
    host_label: str
    batch_size: int
    flush_interval_seconds: float
    pending_runs: int
    synced_events: int
    synced_runs: int
    synced_genomes: int
    synced_verdicts: int
    last_sync_at_ms: int | None
    last_error: str | None
    backoff_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "sink_kind": self.sink_kind,
            "instance_id": self.instance_id,
            "host_label": self.host_label,
            "batch_size": self.batch_size,
            "flush_interval_seconds": self.flush_interval_seconds,
            "pending_runs": self.pending_runs,
            "synced_events": self.synced_events,
            "synced_runs": self.synced_runs,
            "synced_genomes": self.synced_genomes,
            "synced_verdicts": self.synced_verdicts,
            "last_sync_at_ms": self.last_sync_at_ms,
            "last_error": self.last_error,
            "backoff_seconds": self.backoff_seconds,
        }


@runtime_checkable
class TraceSinkPort(Protocol):
    """Out-of-band sink replicating committed traces, 5D run summaries, genomes, and verdicts."""

    @property
    def sink_id(self) -> str: ...

    def ensure_schema(self) -> None: ...

    def upsert_instance(self, instance_id: str, host_label: str, updated_at_ms: int) -> None: ...

    def push_events(self, run_id: str, events: Sequence[Event]) -> int: ...

    def push_run_summary(self, summary: RunTelemetrySummary) -> None: ...

    def push_genome(
        self,
        *,
        genome_id: str,
        parent_genome_id: str | None,
        stage: str,
        environment_fingerprint: str | None,
        spec_json: str,
        updated_at_ms: int,
    ) -> None: ...

    def push_verdict(
        self,
        *,
        verdict_id: str,
        genome_id: str,
        incumbent_genome_id: str | None,
        tier: str,
        accepted: bool,
        rejection_reason: str | None,
        pareto_json: str,
        created_at_ms: int,
    ) -> None: ...

    def close(self) -> None: ...


__all__ = [
    "RunTelemetrySummary",
    "TelemetryFlushResult",
    "TelemetryStatus",
    "TraceSinkError",
    "TraceSinkPort",
    "redact_database_url",
    "redact_secrets",
]
