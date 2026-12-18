"""Frozen immutable data contracts for the standalone deterministic verifier."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from swarmh.verifier.canonical import canonical_json_bytes, freeze_value, thaw_value

CheckScope = Literal["artifact", "run"]
CheckStatus = Literal["pass", "fail", "error"]
Visibility = Literal["public", "operator_only"]
Verdict = Literal["pass", "fail", "incomplete", "error"]
MetricDirection = Literal["maximize", "minimize"]
Purpose = Literal["checkpoint", "decision"]
ProgressStatus = Literal["complete", "partial", "waiting", "error"]
DeltaStatus = Literal["improved", "regressed", "unchanged", "new"]


def _freeze_metrics(raw: Mapping[str, float]) -> Mapping[str, float]:
    out: dict[str, float] = {}
    for key, val in sorted(raw.items()):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            msg = f"Metric '{key}' must be a finite number, got {type(val).__name__}"
            raise TypeError(msg)
        fval = float(val)
        if not math.isfinite(fval):
            msg = f"Metric '{key}' must be finite, got {val!r}"
            raise ValueError(msg)
        out[str(key)] = 0.0 if fval == 0.0 else fval
    return MappingProxyType(out)


def _freeze_str_map(raw: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType({str(k): str(v) for k, v in sorted(raw.items())})


def _freeze_limits(raw: Mapping[str, int | float]) -> Mapping[str, int | float]:
    out: dict[str, int | float] = {}
    for key, val in sorted(raw.items()):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            msg = f"Limit '{key}' must be numeric"
            raise TypeError(msg)
        if isinstance(val, float) and not math.isfinite(val):
            msg = f"Limit '{key}' must be finite"
            raise ValueError(msg)
        out[str(key)] = val
    return MappingProxyType(out)


@dataclass(frozen=True, slots=True)
class CheckSpec:
    """One validated, immutable check specification within a VerificationProfile."""

    id: str
    kind: str
    params: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    required: bool = True
    weight_bps: int = 0
    visibility: Visibility = "public"

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", freeze_value(self.params))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "params": thaw_value(self.params),
            "required": self.required,
            "weight_bps": self.weight_bps,
            "visibility": self.visibility,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CheckSpec:
        vis_raw = str(data.get("visibility", "public"))
        vis: Visibility = "operator_only" if vis_raw == "operator_only" else "public"
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            params=dict(data.get("params", {})),
            required=bool(data.get("required", True)),
            weight_bps=int(data.get("weight_bps", 0)),
            visibility=vis,
        )


@dataclass(frozen=True, slots=True)
class VerificationProfile:
    """Compiled, version-pinned verification profile with canonical spec_digest."""

    schema_version: int
    id: str
    version: int
    allowed_paths: tuple[str, ...]
    protected_paths: tuple[str, ...]
    run_checks: tuple[CheckSpec, ...]
    artifact_checks: tuple[CheckSpec, ...]
    scoring: Mapping[str, Any]
    limits: Mapping[str, int | float]
    engine_version: str
    check_versions: Mapping[str, str]
    spec_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_paths", tuple(str(p) for p in self.allowed_paths))
        object.__setattr__(self, "protected_paths", tuple(str(p) for p in self.protected_paths))
        object.__setattr__(
            self,
            "run_checks",
            tuple(sorted(self.run_checks, key=lambda c: c.id)),
        )
        object.__setattr__(
            self,
            "artifact_checks",
            tuple(sorted(self.artifact_checks, key=lambda c: c.id)),
        )
        object.__setattr__(self, "scoring", freeze_value(self.scoring))
        object.__setattr__(self, "limits", _freeze_limits(self.limits))
        object.__setattr__(self, "check_versions", _freeze_str_map(self.check_versions))

    def to_canonical_payload(self) -> dict[str, Any]:
        """Payload hashed to produce `spec_digest` (excludes `spec_digest` itself)."""
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "version": self.version,
            "allowed_paths": list(self.allowed_paths),
            "protected_paths": list(self.protected_paths),
            "run_checks": [c.to_dict() for c in self.run_checks],
            "artifact_checks": [c.to_dict() for c in self.artifact_checks],
            "scoring": thaw_value(self.scoring),
            "limits": dict(self.limits),
            "engine_version": self.engine_version,
            "check_versions": dict(self.check_versions),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.to_canonical_payload(),
            "spec_digest": self.spec_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerificationProfile:
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            id=str(data["id"]),
            version=int(data["version"]),
            allowed_paths=tuple(str(p) for p in data.get("allowed_paths", ())),
            protected_paths=tuple(str(p) for p in data.get("protected_paths", ())),
            run_checks=tuple(CheckSpec.from_dict(c) for c in data.get("run_checks", ())),
            artifact_checks=tuple(CheckSpec.from_dict(c) for c in data.get("artifact_checks", ())),
            scoring=dict(data.get("scoring", {"policy": "all_required"})),
            limits=dict(data.get("limits", {})),
            engine_version=str(data["engine_version"]),
            check_versions={
                str(k): str(v) for k, v in dict(data.get("check_versions", {})).items()
            },
            spec_digest=str(data["spec_digest"]),
        )


@dataclass(frozen=True, slots=True)
class Finding:
    """Single deterministic check result with machine code, bounded evidence, and metrics."""

    check_id: str
    kind: str
    status: CheckStatus
    code: str
    message: str
    evidence: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    visibility: Visibility = "public"
    metrics: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", freeze_value(self.evidence))
        object.__setattr__(self, "metrics", _freeze_metrics(self.metrics))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "check_id": self.check_id,
            "kind": self.kind,
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "evidence": thaw_value(self.evidence),
            "visibility": self.visibility,
        }
        if self.metrics:
            out["metrics"] = dict(self.metrics)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Finding:
        raw_status = str(data["status"])
        status: CheckStatus
        if raw_status == "pass":
            status = "pass"
        elif raw_status == "fail":
            status = "fail"
        else:
            status = "error"
        raw_vis = str(data.get("visibility", "public"))
        vis: Visibility = "operator_only" if raw_vis == "operator_only" else "public"
        raw_metrics = data.get("metrics") or {}
        metrics = {str(k): float(v) for k, v in dict(raw_metrics).items()}
        return cls(
            check_id=str(data["check_id"]),
            kind=str(data["kind"]),
            status=status,
            code=str(data["code"]),
            message=str(data["message"]),
            evidence=dict(data.get("evidence", {})),
            visibility=vis,
            metrics=metrics,
        )


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Structured outcome returned by an injected `CommandExecutor` for trusted script checks."""

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    parsed_json: Mapping[str, Any] | None = None
    script_digest: str = ""

    def __post_init__(self) -> None:
        if self.parsed_json is not None:
            object.__setattr__(self, "parsed_json", freeze_value(self.parsed_json))


@dataclass(frozen=True, slots=True)
class RunFacts:
    """Bounded immutable snapshot of run-level facts for run checks (through through_seq)."""

    phase: str = ""
    active_agents: int = 0
    hypotheses: int = 0
    claims: int = 0
    publishers: int = 0
    candidates: int = 0
    through_seq: int = 0
    extra: Mapping[str, int | float | str | bool] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra", freeze_value(self.extra))

    def canonical_facts_dict(self) -> dict[str, Any]:
        """Exact facts supplied to run checks (excludes `through_seq` so unchanged facts dedupe)."""
        out: dict[str, Any] = {
            "phase": self.phase,
            "active_agents": self.active_agents,
            "hypotheses": self.hypotheses,
            "claims": self.claims,
            "publishers": self.publishers,
            "candidates": self.candidates,
        }
        if self.extra:
            out["extra"] = thaw_value(self.extra)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.canonical_facts_dict(),
            "through_seq": self.through_seq,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunFacts:
        raw_extra = data.get("extra") or {}
        return cls(
            phase=str(data.get("phase", "")),
            active_agents=int(data.get("active_agents", 0)),
            hypotheses=int(data.get("hypotheses", 0)),
            claims=int(data.get("claims", 0)),
            publishers=int(data.get("publishers", 0)),
            candidates=int(data.get("candidates", 0)),
            through_seq=int(data.get("through_seq", 0)),
            extra=dict(raw_extra),
        )


@dataclass(frozen=True, slots=True)
class CanonicalReport:
    """Strictly content-addressed report: identical verification_key => byte-identical JSON.

    Excludes candidate/run identity (`subject_id`, `subject_revision`, `eval_id`, `at_seq`),
    which live in `EvidenceEnvelope` so identical inputs share identical canonical bytes.
    """

    schema_version: int
    verification_key: str
    scope: CheckScope
    spec_id: str
    spec_version: int
    spec_digest: str
    input_digest: str
    verdict: Verdict
    score_bps: int
    required_passed: int
    required_total: int
    findings: tuple[Finding, ...]
    protected_path_violations: tuple[str, ...] = ()
    metrics: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    cacheable: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "findings", tuple(sorted(self.findings, key=lambda f: f.check_id)))
        object.__setattr__(
            self,
            "protected_path_violations",
            tuple(sorted(str(p) for p in self.protected_path_violations)),
        )
        object.__setattr__(self, "metrics", _freeze_metrics(self.metrics))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "verification_key": self.verification_key,
            "scope": self.scope,
            "spec_id": self.spec_id,
            "spec_version": self.spec_version,
            "spec_digest": self.spec_digest,
            "input_digest": self.input_digest,
            "verdict": self.verdict,
            "score_bps": self.score_bps,
            "required_passed": self.required_passed,
            "required_total": self.required_total,
            "findings": [f.to_dict() for f in self.findings],
            "protected_path_violations": list(self.protected_path_violations),
            "cacheable": self.cacheable,
        }
        if self.metrics:
            out["metrics"] = dict(self.metrics)
        return out

    def canonical_bytes(self) -> bytes:
        """Byte-identical canonical JSON representation."""
        return canonical_json_bytes(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanonicalReport:
        raw_scope = str(data.get("scope", "artifact"))
        scope: CheckScope = "run" if raw_scope == "run" else "artifact"
        raw_verdict = str(data["verdict"])
        verdict: Verdict
        if raw_verdict == "pass":
            verdict = "pass"
        elif raw_verdict == "fail":
            verdict = "fail"
        elif raw_verdict == "incomplete":
            verdict = "incomplete"
        else:
            verdict = "error"
        raw_metrics = data.get("metrics") or {}
        metrics = {str(k): float(v) for k, v in dict(raw_metrics).items()}
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            verification_key=str(data["verification_key"]),
            scope=scope,
            spec_id=str(data["spec_id"]),
            spec_version=int(data["spec_version"]),
            spec_digest=str(data["spec_digest"]),
            input_digest=str(data["input_digest"]),
            verdict=verdict,
            score_bps=int(data["score_bps"]),
            required_passed=int(data["required_passed"]),
            required_total=int(data["required_total"]),
            findings=tuple(Finding.from_dict(f) for f in data.get("findings", ())),
            protected_path_violations=tuple(
                str(p) for p in data.get("protected_path_violations", ())
            ),
            metrics=metrics,
            cacheable=bool(data.get("cacheable", True)),
        )


@dataclass(frozen=True, slots=True)
class EvidenceEnvelope:
    """Run/subject binding and non-canonical execution metadata wrapping a CanonicalReport."""

    eval_id: str
    run_id: str
    purpose: Purpose
    subject_id: str
    subject_revision: int | None
    requested_at_seq: int
    through_seq: int
    report: CanonicalReport
    telemetry: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "telemetry", freeze_value(self.telemetry))

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": self.eval_id,
            "run_id": self.run_id,
            "purpose": self.purpose,
            "subject_id": self.subject_id,
            "subject_revision": self.subject_revision,
            "requested_at_seq": self.requested_at_seq,
            "through_seq": self.through_seq,
            "report": self.report.to_dict(),
            "telemetry": thaw_value(self.telemetry),
        }


@dataclass(frozen=True, slots=True)
class CandidateObservation:
    """Input record for one candidate evaluated (or unchecked) in a checkpoint."""

    subject_id: str
    observed_revision: int | None
    report: CanonicalReport | None = None
    unavailable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CandidateProgress:
    """Aggregated progress row for one candidate, including staleness & primary metric."""

    subject_id: str
    observed_revision: int | None
    current_revision: int | None
    freshness: str  # "current" | "superseded_by_rN" | "unchecked"
    verdict: Verdict | Literal["unchecked"]
    score_bps: int
    required_passed: int
    required_total: int
    primary_metric: float | None = None
    metrics: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    key_finding: str | None = None
    protected_path_violations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "metrics", _freeze_metrics(self.metrics))
        object.__setattr__(
            self,
            "protected_path_violations",
            tuple(sorted(str(p) for p in self.protected_path_violations)),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "subject_id": self.subject_id,
            "observed_revision": self.observed_revision,
            "current_revision": self.current_revision,
            "freshness": self.freshness,
            "verdict": self.verdict,
            "score_bps": self.score_bps,
            "required_passed": self.required_passed,
            "required_total": self.required_total,
            "key_finding": self.key_finding,
            "protected_path_violations": list(self.protected_path_violations),
        }
        if self.primary_metric is not None:
            out["primary_metric"] = self.primary_metric
        if self.metrics:
            out["metrics"] = dict(self.metrics)
        return out


@dataclass(frozen=True, slots=True)
class CandidateDelta:
    """Scoped checkpoint-to-checkpoint trajectory delta for one candidate."""

    subject_id: str
    status: DeltaStatus
    prev_passed: int | None
    curr_passed: int
    required_total: int
    prev_score_bps: int | None
    curr_score_bps: int
    prev_metric: float | None = None
    curr_metric: float | None = None
    metric_delta: float | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "subject_id": self.subject_id,
            "status": self.status,
            "prev_passed": self.prev_passed,
            "curr_passed": self.curr_passed,
            "required_total": self.required_total,
            "prev_score_bps": self.prev_score_bps,
            "curr_score_bps": self.curr_score_bps,
            "summary": self.summary,
        }
        if self.prev_metric is not None:
            out["prev_metric"] = self.prev_metric
        if self.curr_metric is not None:
            out["curr_metric"] = self.curr_metric
        if self.metric_delta is not None:
            out["metric_delta"] = self.metric_delta
        return out


@dataclass(frozen=True, slots=True)
class ProgressSummary:
    """Overall run health scoreboard and checkpoint-to-checkpoint trajectory."""

    status: ProgressStatus
    run_verdict: Verdict | None
    run_checks_passed: int
    run_checks_total: int
    total_candidates: int
    checked_candidates: int
    passing_candidates: int
    failing_candidates: int
    unchecked_candidates: int
    error_candidates: int
    best_candidate_id: str | None
    best_score_bps: int | None
    primary_metric_key: str | None
    primary_metric_direction: MetricDirection
    best_metric_value: float | None
    candidates: tuple[CandidateProgress, ...]
    deltas: tuple[CandidateDelta, ...] = ()
    compared_to_eval_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "run_verdict": self.run_verdict,
            "run_checks_passed": self.run_checks_passed,
            "run_checks_total": self.run_checks_total,
            "total_candidates": self.total_candidates,
            "checked_candidates": self.checked_candidates,
            "passing_candidates": self.passing_candidates,
            "failing_candidates": self.failing_candidates,
            "unchecked_candidates": self.unchecked_candidates,
            "error_candidates": self.error_candidates,
            "best_candidate_id": self.best_candidate_id,
            "best_score_bps": self.best_score_bps,
            "primary_metric_key": self.primary_metric_key,
            "primary_metric_direction": self.primary_metric_direction,
            "best_metric_value": self.best_metric_value,
            "candidates": [c.to_dict() for c in self.candidates],
            "deltas": [d.to_dict() for d in self.deltas],
            "compared_to_eval_id": self.compared_to_eval_id,
        }


__all__ = [
    "CandidateDelta",
    "CandidateObservation",
    "CandidateProgress",
    "CanonicalReport",
    "CheckScope",
    "CheckSpec",
    "CheckStatus",
    "CommandResult",
    "DeltaStatus",
    "EvidenceEnvelope",
    "Finding",
    "MetricDirection",
    "ProgressStatus",
    "ProgressSummary",
    "Purpose",
    "RunFacts",
    "Verdict",
    "VerificationProfile",
    "Visibility",
]
