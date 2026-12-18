"""Pure verification orchestrator: deterministic check execution and canonical reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from swarmh.verifier.canonical import sha256_bytes, sha256_canonical
from swarmh.verifier.checks._helpers import truncate_text
from swarmh.verifier.model import (
    CanonicalReport,
    CheckSpec,
    Finding,
    RunFacts,
    VerificationProfile,
)
from swarmh.verifier.ports import (
    CommandExecutor,
    ScoringPolicy,
    SnapshotView,
    Subject,
)
from swarmh.verifier.registry import CheckRegistry, default_registry
from swarmh.verifier.scoring import default_scoring_policies


def _snapshot_manifest_digest(snapshot: SnapshotView) -> str:
    entries: list[dict[str, Any]] = []
    for path in sorted(snapshot.list_paths()):
        data = snapshot.read_bytes(path)
        if data is None:
            continue
        entries.append(
            {
                "path": path,
                "size": len(data),
                "sha256": sha256_bytes(data),
            }
        )
    return sha256_canonical(entries)


def compute_artifact_verification_key(
    *,
    profile: VerificationProfile,
    base_manifest_digest: str,
    input_digest: str,
    protected_changes_digest: str,
    runner_env_fingerprint: str,
) -> str:
    """Compute canonical SHA-256 verification key for an artifact verification."""
    return sha256_canonical(
        {
            "scope": "artifact",
            "spec_digest": profile.spec_digest,
            "base_manifest_digest": base_manifest_digest,
            "input_digest": input_digest,
            "protected_changes_digest": protected_changes_digest,
            "engine_version": profile.engine_version,
            "check_versions": dict(profile.check_versions),
            "runner_env_fingerprint": runner_env_fingerprint,
        }
    )


def compute_run_verification_key(
    *,
    profile: VerificationProfile,
    run_facts_digest: str,
) -> str:
    """Compute canonical SHA-256 verification key for a run-fact verification."""
    return sha256_canonical(
        {
            "scope": "run",
            "spec_digest": profile.spec_digest,
            "run_facts_digest": run_facts_digest,
            "engine_version": profile.engine_version,
            "check_versions": dict(profile.check_versions),
        }
    )


def _run_checks(
    checks: Sequence[CheckSpec],
    subject: Subject,
    registry: CheckRegistry,
) -> tuple[tuple[Finding, ...], dict[str, float], bool]:
    """Run checks in deterministic sorted check-ID order; aggregate metrics and cacheability."""
    findings: list[Finding] = []
    aggregated_metrics: dict[str, float] = {}
    cacheable = True

    for spec in sorted(checks, key=lambda c: c.id):
        if spec.kind == "script.run" and bool(spec.params.get("allow_network", False)):
            cacheable = False
        handler = registry.get(spec.kind)
        if handler is None:
            findings.append(
                Finding(
                    check_id=spec.id,
                    kind=spec.kind,
                    status="error",
                    code="unknown_check_kind",
                    message=f"Check handler '{spec.kind}' is not registered",
                    visibility=spec.visibility,
                )
            )
            continue
        if handler.scope != subject.scope:
            findings.append(
                Finding(
                    check_id=spec.id,
                    kind=spec.kind,
                    status="error",
                    code="check_scope_mismatch",
                    message=(
                        f"Check '{spec.kind}' expects scope '{handler.scope}', "
                        f"got '{subject.scope}'"
                    ),
                    visibility=spec.visibility,
                )
            )
            continue
        try:
            finding = handler.evaluate(subject, spec)
        except Exception as exc:
            finding = Finding(
                check_id=spec.id,
                kind=spec.kind,
                status="error",
                code="check_exception",
                message=(
                    f"Check '{spec.id}' raised {type(exc).__name__}: {truncate_text(str(exc), 150)}"
                ),
                evidence={"exception_type": type(exc).__name__},
                visibility=spec.visibility,
            )
        findings.append(finding)
        for mkey, mval in sorted(finding.metrics.items()):
            # Deterministic last-writer-wins by sorted check_id.
            aggregated_metrics[mkey] = mval

    return tuple(sorted(findings, key=lambda f: f.check_id)), aggregated_metrics, cacheable


def verify_artifact(
    profile: VerificationProfile,
    snapshot: SnapshotView,
    *,
    input_digest: str | None = None,
    base_manifest_digest: str = "",
    protected_changes_digest: str = "",
    protected_path_violations: Sequence[str] = (),
    runner_env_fingerprint: str = "inprocess",
    registry: CheckRegistry | None = None,
    scoring_policies: Mapping[str, ScoringPolicy] | None = None,
    command_executor: CommandExecutor | None = None,
) -> CanonicalReport:
    """Evaluate all artifact checks in `profile` over a pinned `SnapshotView`."""
    reg = registry if registry is not None else default_registry()
    policies = scoring_policies if scoring_policies is not None else default_scoring_policies()
    sorted_violations = tuple(sorted(str(p) for p in protected_path_violations))
    eff_protected_digest = (
        protected_changes_digest
        if protected_changes_digest
        else sha256_canonical(list(sorted_violations))
    )
    eff_input_digest = (
        input_digest
        if input_digest is not None
        else sha256_canonical(
            {
                "snapshot_manifest_digest": _snapshot_manifest_digest(snapshot),
                "base_manifest_digest": base_manifest_digest,
                "protected_changes_digest": eff_protected_digest,
            }
        )
    )
    vkey = compute_artifact_verification_key(
        profile=profile,
        base_manifest_digest=base_manifest_digest,
        input_digest=eff_input_digest,
        protected_changes_digest=eff_protected_digest,
        runner_env_fingerprint=runner_env_fingerprint,
    )

    subject = Subject(
        scope="artifact",
        snapshot=snapshot,
        command_executor=command_executor,
        protected_path_violations=sorted_violations,
        limits=profile.limits,
    )
    findings, metrics, cacheable = _run_checks(profile.artifact_checks, subject, reg)
    specs_by_id = {spec.id: spec for spec in profile.artifact_checks}
    policy_name = str(profile.scoring.get("policy", "all_required"))
    policy = policies.get(policy_name)
    if policy is None:
        return CanonicalReport(
            schema_version=1,
            verification_key=vkey,
            scope="artifact",
            spec_id=profile.id,
            spec_version=profile.version,
            spec_digest=profile.spec_digest,
            input_digest=eff_input_digest,
            verdict="error",
            score_bps=0,
            required_passed=0,
            required_total=sum(1 for s in profile.artifact_checks if s.required),
            findings=findings,
            protected_path_violations=sorted_violations,
            metrics=metrics,
            cacheable=cacheable,
        )

    outcome = policy.score(
        findings,
        specs_by_id,
        protected_path_violations=sorted_violations,
        config=profile.scoring,
        metrics=metrics,
    )
    return CanonicalReport(
        schema_version=1,
        verification_key=vkey,
        scope="artifact",
        spec_id=profile.id,
        spec_version=profile.version,
        spec_digest=profile.spec_digest,
        input_digest=eff_input_digest,
        verdict=outcome.verdict,
        score_bps=outcome.score_bps,
        required_passed=outcome.required_passed,
        required_total=outcome.required_total,
        findings=findings,
        protected_path_violations=sorted_violations,
        metrics=metrics,
        cacheable=cacheable,
    )


def verify_run(
    profile: VerificationProfile,
    run_facts: RunFacts,
    *,
    registry: CheckRegistry | None = None,
    scoring_policies: Mapping[str, ScoringPolicy] | None = None,
) -> CanonicalReport:
    """Evaluate all run-level checks in `profile` over bounded immutable `RunFacts`."""
    reg = registry if registry is not None else default_registry()
    policies = scoring_policies if scoring_policies is not None else default_scoring_policies()
    facts_digest = sha256_canonical(run_facts.canonical_facts_dict())
    vkey = compute_run_verification_key(profile=profile, run_facts_digest=facts_digest)

    subject = Subject(
        scope="run",
        run_facts=run_facts,
        limits=profile.limits,
    )
    findings, metrics, cacheable = _run_checks(profile.run_checks, subject, reg)
    specs_by_id = {spec.id: spec for spec in profile.run_checks}
    policy = policies.get("all_required")
    if policy is None or not profile.run_checks:
        return CanonicalReport(
            schema_version=1,
            verification_key=vkey,
            scope="run",
            spec_id=profile.id,
            spec_version=profile.version,
            spec_digest=profile.spec_digest,
            input_digest=facts_digest,
            verdict="incomplete" if not profile.run_checks else "error",
            score_bps=0,
            required_passed=0,
            required_total=0,
            findings=findings,
            protected_path_violations=(),
            metrics=metrics,
            cacheable=cacheable,
        )

    outcome = policy.score(
        findings,
        specs_by_id,
        protected_path_violations=(),
        config={"policy": "all_required"},
        metrics=metrics,
    )
    return CanonicalReport(
        schema_version=1,
        verification_key=vkey,
        scope="run",
        spec_id=profile.id,
        spec_version=profile.version,
        spec_digest=profile.spec_digest,
        input_digest=facts_digest,
        verdict=outcome.verdict,
        score_bps=outcome.score_bps,
        required_passed=outcome.required_passed,
        required_total=outcome.required_total,
        findings=findings,
        protected_path_violations=(),
        metrics=metrics,
        cacheable=cacheable,
    )


def verify(
    profile: VerificationProfile,
    subject: Subject,
    *,
    input_digest: str | None = None,
    base_manifest_digest: str = "",
    protected_changes_digest: str = "",
    runner_env_fingerprint: str = "inprocess",
    registry: CheckRegistry | None = None,
    scoring_policies: Mapping[str, ScoringPolicy] | None = None,
) -> CanonicalReport:
    """Unified pure entrypoint dispatching to `verify_artifact` or `verify_run` by subject scope."""
    if subject.scope == "run":
        if subject.run_facts is None:
            msg = "verify() with scope='run' requires subject.run_facts"
            raise ValueError(msg)
        return verify_run(
            profile,
            subject.run_facts,
            registry=registry,
            scoring_policies=scoring_policies,
        )
    if subject.snapshot is None:
        msg = "verify() with scope='artifact' requires subject.snapshot"
        raise ValueError(msg)
    return verify_artifact(
        profile,
        subject.snapshot,
        input_digest=input_digest,
        base_manifest_digest=base_manifest_digest,
        protected_changes_digest=protected_changes_digest,
        protected_path_violations=subject.protected_path_violations,
        runner_env_fingerprint=runner_env_fingerprint,
        registry=registry,
        scoring_policies=scoring_policies,
        command_executor=subject.command_executor,
    )


__all__ = [
    "compute_artifact_verification_key",
    "compute_run_verification_key",
    "verify",
    "verify_artifact",
    "verify_run",
]
