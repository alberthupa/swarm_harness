"""Hexagonal leaf adapter implementing `EvaluatorPort` and `EvaluatorConfigValidator`."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from swarmh.adapters.evaluator_deterministic.cache import BlobReportCache
from swarmh.adapters.evaluator_deterministic.clean_room import (
    CleanRoomBuildResult,
    CleanRoomSecurityError,
    build_clean_room_from_dirs,
    build_clean_room_from_snapshot,
)
from swarmh.adapters.evaluator_deterministic.runners import (
    ExecutionRunner,
    ExecutionTelemetry,
    SubprocessRunner,
)
from swarmh.core.domain import (
    DEFAULT_PROTECTED_PATHS,
    EvaluationRequest,
    EvaluationResult,
    RunId,
    SnapshotReader,
    StoragePort,
    assert_independent_evaluator,
)
from swarmh.verifier import (
    ENGINE_VERSION,
    CandidateObservation,
    CanonicalReport,
    CheckRegistry,
    CheckStatus,
    Finding,
    MetricDirection,
    RunFacts,
    Verdict,
    VerificationProfile,
    compile_profile,
    compute_artifact_verification_key,
    default_registry,
    summarize_run_progress,
    verify_run,
)

VALID_USAGES: frozenset[str] = frozenset({"checkpoints_only", "decision_only", "both"})
PRIVATE_BLOB_PREFIX = "eval_private"


def private_findings_blob_key(eval_id: str) -> str:
    return f"{PRIVATE_BLOB_PREFIX}/{eval_id}.json"


def _redact_report_for_public(
    report: CanonicalReport,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split a report into public payload (zero operator_only leakage) and private findings."""
    public_findings: list[dict[str, Any]] = []
    private_findings: list[dict[str, Any]] = []
    hidden_passed = 0
    hidden_total = 0

    for finding in report.findings:
        if finding.visibility == "operator_only":
            hidden_total += 1
            if finding.status == "pass":
                hidden_passed += 1
            private_findings.append(finding.to_dict())
        else:
            public_findings.append(finding.to_dict())

    public_dict = report.to_dict()
    public_dict["findings"] = public_findings
    if hidden_total > 0:
        public_dict["hidden_checks"] = {
            "passed": hidden_passed,
            "total": hidden_total,
        }
    return public_dict, private_findings


class DeterministicVerifierAdapter:
    """`EvaluatorPort` + `EvaluatorConfigValidator` wrapping the pure `swarmh.verifier` engine."""

    def __init__(
        self,
        *,
        evaluator_id: str = "eval:deterministic",
        snapshot_reader: SnapshotReader | None = None,
        storage: StoragePort | None = None,
        runner: ExecutionRunner | None = None,
        registry: CheckRegistry | None = None,
        default_profile: VerificationProfile | Mapping[str, Any] | None = None,
        trusted_scripts_dir: str | Path | None = None,
        enable_cache: bool = True,
    ) -> None:
        self._evaluator_id = evaluator_id
        self._snapshot_reader = snapshot_reader
        self._storage = storage
        self._registry = registry if registry is not None else default_registry()
        self._runner: ExecutionRunner = runner if runner is not None else SubprocessRunner()
        self._cache = BlobReportCache(storage) if enable_cache else None
        self._trusted_scripts_dir = (
            Path(trusted_scripts_dir).resolve() if trusted_scripts_dir is not None else None
        )
        self._default_profile: VerificationProfile | None = None
        if isinstance(default_profile, VerificationProfile):
            self._default_profile = default_profile
        elif isinstance(default_profile, Mapping):
            self._default_profile = compile_profile(default_profile, registry=self._registry)

    @property
    def evaluator_id(self) -> str:
        return self._evaluator_id

    @property
    def version(self) -> str:
        return ENGINE_VERSION

    # ------------------------------------------------------------------ EvaluatorConfigValidator

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate & pin a deterministic evaluator entry from `evaluation.configure`."""
        usage_raw = config.get("usage")
        if not isinstance(usage_raw, str) or usage_raw not in VALID_USAGES:
            msg = (
                f"Deterministic evaluator '{self._evaluator_id}' requires explicit 'usage' in "
                f"{sorted(VALID_USAGES)}"
            )
            raise ValueError(msg)

        raw_profile = config.get("profile")
        if not isinstance(raw_profile, Mapping):
            msg = f"Deterministic evaluator '{self._evaluator_id}' requires a 'profile' object"
            raise ValueError(msg)

        compiled = compile_profile(raw_profile, registry=self._registry)
        if usage_raw in {"decision_only", "both"} and not compiled.artifact_checks:
            msg = (
                f"Deterministic evaluator with usage='{usage_raw}' requires at least one "
                "artifact check"
            )
            raise ValueError(msg)

        normalized = dict(config)
        normalized["evaluator_id"] = str(config.get("evaluator_id") or self._evaluator_id)
        normalized["usage"] = usage_raw
        normalized["engine_version"] = compiled.engine_version
        normalized["spec_digest"] = compiled.spec_digest
        normalized["profile"] = compiled.to_dict()
        return normalized

    # ------------------------------------------------------------------ helpers

    def _resolve_profile(self, request: EvaluationRequest) -> VerificationProfile:
        binding = request.metadata.get("deterministic_binding")
        raw_profile: Any = None
        if isinstance(binding, Mapping):
            raw_profile = binding.get("profile")
        if raw_profile is None:
            raw_profile = request.metadata.get("profile")

        if isinstance(raw_profile, VerificationProfile):
            return raw_profile
        if isinstance(raw_profile, Mapping):
            if "spec_digest" in raw_profile and "engine_version" in raw_profile:
                return VerificationProfile.from_dict(raw_profile)
            return compile_profile(raw_profile, registry=self._registry)
        if self._default_profile is not None:
            return self._default_profile
        msg = "No verification profile supplied in request metadata or adapter defaults"
        raise ValueError(msg)

    def _check_producer_firewall(
        self,
        effective_eval_id: str,
        request: EvaluationRequest,
    ) -> None:
        all_producers: dict[str, str] = dict(request.candidate_authors)
        binding = request.metadata.get("deterministic_binding")
        if isinstance(binding, Mapping):
            targets = binding.get("targets")
            if isinstance(targets, Mapping):
                for cid, tinfo in targets.items():
                    if isinstance(tinfo, Mapping):
                        pub = tinfo.get("published_by")
                        if isinstance(pub, str) and pub.strip():
                            all_producers[f"{cid}:publisher"] = pub.strip()
        assert_independent_evaluator(effective_eval_id, all_producers)
        assert_independent_evaluator(self._evaluator_id, all_producers)

    def _persist_private_findings(
        self,
        run_id: RunId,
        eval_id: str,
        private_by_subject: Mapping[str, list[dict[str, Any]]],
    ) -> None:
        if not private_by_subject or self._storage is None:
            return
        payload = json.dumps(
            {"eval_id": eval_id, "subjects": dict(sorted(private_by_subject.items()))},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self._storage.save_blob(run_id, private_findings_blob_key(eval_id), payload)

    def _evaluate_run_scope(
        self,
        profile: VerificationProfile,
        request: EvaluationRequest,
        effective_eval_id: str,
    ) -> EvaluationResult:
        binding = request.metadata.get("deterministic_binding")
        raw_facts: Mapping[str, Any] = {}
        if isinstance(binding, Mapping) and isinstance(binding.get("run_facts"), Mapping):
            raw_facts = binding["run_facts"]
        elif isinstance(request.metadata.get("run_facts"), Mapping):
            raw_facts = request.metadata["run_facts"]
        facts = RunFacts.from_dict(raw_facts)
        report = verify_run(profile, facts, registry=self._registry)
        pub_report, priv_findings = _redact_report_for_public(report)
        if priv_findings:
            self._persist_private_findings(
                request.run_id,
                str(request.eval_id),
                {"__run__": priv_findings},
            )
        return EvaluationResult(
            eval_id=request.eval_id,
            run_id=request.run_id,
            at_seq=request.at_seq,
            category="process",
            artifact={},
            process={
                "run_report": pub_report,
                "verdict": report.verdict,
                "spec_digest": profile.spec_digest,
                "run_facts": facts.to_dict(),
            },
            evaluator_id=effective_eval_id,
            evaluator_version=self.version,
            criteria_revision=request.criteria_revision,
            candidate_revisions=dict(request.candidate_revisions),
            protected_path_violations={},
        )

    def _evaluate_one_candidate(
        self,
        *,
        run_id: RunId,
        cid: str,
        profile: VerificationProfile,
        request: EvaluationRequest,
        base_ref: str | None,
        cand_ref: str | None,
        allowed_paths: Sequence[str],
        protected_paths: Sequence[str],
        timeout_seconds: float,
    ) -> tuple[CanonicalReport, ExecutionTelemetry, str]:
        with tempfile.TemporaryDirectory(prefix=f"swarm_det_{cid}_") as tmp_dir:
            clean_room = Path(tmp_dir)
            build: CleanRoomBuildResult
            try:
                if (
                    self._snapshot_reader is not None
                    and base_ref is not None
                    and cand_ref is not None
                ):
                    build = build_clean_room_from_snapshot(
                        self._snapshot_reader,
                        run_id,
                        base_ref=base_ref,
                        candidate_ref=cand_ref,
                        clean_room_dir=clean_room,
                        allowed_paths=allowed_paths,
                        protected_paths=protected_paths,
                        limits=profile.limits,
                    )
                else:
                    base_dir = Path(request.base_dir) if request.base_dir is not None else None
                    cand_dir_str = request.candidate_dirs.get(cid)
                    cand_dir = Path(cand_dir_str) if cand_dir_str is not None else None
                    if base_dir is None and cand_dir is None:
                        vkey = compute_artifact_verification_key(
                            profile=profile,
                            base_manifest_digest="",
                            input_digest="unbound",
                            protected_changes_digest="",
                            runner_env_fingerprint=self._runner.env_fingerprint(),
                        )
                        incomplete = CanonicalReport(
                            schema_version=1,
                            verification_key=vkey,
                            scope="artifact",
                            spec_id=profile.id,
                            spec_version=profile.version,
                            spec_digest=profile.spec_digest,
                            input_digest="unbound",
                            verdict="incomplete",
                            score_bps=0,
                            required_passed=0,
                            required_total=sum(1 for c in profile.artifact_checks if c.required),
                            findings=(),
                            cacheable=False,
                        )
                        return (
                            incomplete,
                            ExecutionTelemetry(
                                runner=self._runner.name,
                                env_fingerprint=self._runner.env_fingerprint(),
                                elapsed_ms=0,
                                exit_code=None,
                            ),
                            "unbound",
                        )
                    build = build_clean_room_from_dirs(
                        base_dir,
                        cand_dir,
                        clean_room,
                        allowed_paths=allowed_paths,
                        protected_paths=protected_paths,
                        limits=profile.limits,
                        provenance="unpinned_workdir",
                    )
            except CleanRoomSecurityError as exc:
                fp = self._runner.env_fingerprint()
                vkey = compute_artifact_verification_key(
                    profile=profile,
                    base_manifest_digest="",
                    input_digest=f"security_error:{exc.code}",
                    protected_changes_digest="",
                    runner_env_fingerprint=fp,
                )
                err_status: CheckStatus = (
                    "fail" if exc.code in {"symlink_rejected", "path_escape"} else "error"
                )
                err_verdict: Verdict = "fail" if err_status == "fail" else "error"
                report = CanonicalReport(
                    schema_version=1,
                    verification_key=vkey,
                    scope="artifact",
                    spec_id=profile.id,
                    spec_version=profile.version,
                    spec_digest=profile.spec_digest,
                    input_digest=f"security_error:{exc.code}",
                    verdict=err_verdict,
                    score_bps=0,
                    required_passed=0,
                    required_total=sum(1 for c in profile.artifact_checks if c.required),
                    findings=(
                        Finding(
                            check_id="__clean_room__",
                            kind="clean_room",
                            status=err_status,
                            code=exc.code,
                            message=str(exc),
                            evidence={"path": exc.path} if exc.path else {},
                        ),
                    ),
                    cacheable=False,
                )
                return (
                    report,
                    ExecutionTelemetry(
                        runner=self._runner.name,
                        env_fingerprint=fp,
                        elapsed_ms=0,
                        exit_code=None,
                    ),
                    "security_rejected",
                )

            # Check persistent StoragePort report cache before launching runner.
            env_fp = self._runner.env_fingerprint()
            expected_vkey = compute_artifact_verification_key(
                profile=profile,
                base_manifest_digest=build.base_manifest_digest,
                input_digest=build.input_digest,
                protected_changes_digest=build.protected_changes_digest,
                runner_env_fingerprint=env_fp,
            )
            any_network = any(
                c.kind == "script.run" and bool(c.params.get("allow_network", False))
                for c in profile.artifact_checks
            )
            if self._cache is not None and not any_network:
                cached = self._cache.get(run_id, expected_vkey)
                if cached is not None:
                    return (
                        cached,
                        ExecutionTelemetry(
                            runner=self._runner.name,
                            env_fingerprint=env_fp,
                            elapsed_ms=0,
                            cache_hit=True,
                            exit_code=0,
                        ),
                        build.provenance,
                    )

            report, telemetry = self._runner.run(
                profile,
                clean_room,
                base_manifest_digest=build.base_manifest_digest,
                input_digest=build.input_digest,
                protected_changes_digest=build.protected_changes_digest,
                protected_path_violations=build.protected_path_violations,
                timeout_seconds=timeout_seconds,
                trusted_scripts_dir=self._trusted_scripts_dir,
            )
            if self._cache is not None:
                self._cache.put(run_id, report)
            return report, telemetry, build.provenance

    # ------------------------------------------------------------------ EvaluatorPort

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        effective_eval_id = request.evaluator_id or self._evaluator_id
        self._check_producer_firewall(effective_eval_id, request)
        profile = self._resolve_profile(request)

        binding = request.metadata.get("deterministic_binding")
        scope = (
            str(binding.get("scope", ""))
            if isinstance(binding, Mapping) and binding.get("scope") is not None
            else (
                "run" if request.category == "process" and not request.candidate_ids else "artifact"
            )
        )
        if scope == "run":
            return self._evaluate_run_scope(profile, request, effective_eval_id)

        allowed_paths = request.allowed_paths or profile.allowed_paths
        protected_paths = (
            request.protected_paths
            if request.protected_paths
            else (profile.protected_paths or DEFAULT_PROTECTED_PATHS)
        )
        profile_timeout = float(profile.limits.get("timeout_seconds", 30.0))
        timeout_s = (
            min(float(request.timeout_seconds), profile_timeout)
            if request.timeout_seconds > 0
            else profile_timeout
        )

        base_ref: str | None = None
        bound_targets: Mapping[str, Any] = {}
        if isinstance(binding, Mapping):
            raw_base = binding.get("base_sha")
            if isinstance(raw_base, str) and raw_base.strip():
                base_ref = raw_base.strip()
            if isinstance(binding.get("targets"), Mapping):
                bound_targets = binding["targets"]

        target_cids = (
            [str(c) for c in request.candidate_ids]
            if request.candidate_ids
            else sorted(bound_targets.keys())
        )

        scores: dict[str, dict[str, Any]] = {}
        constraints: dict[str, bool] = {}
        violations: dict[str, list[str]] = {}
        findings_pub: dict[str, list[dict[str, Any]]] = {}
        reports_pub: dict[str, dict[str, Any]] = {}
        verdicts: dict[str, str] = {}
        metrics_by_cid: dict[str, dict[str, float]] = {}
        input_digests: dict[str, str] = {}
        verification_keys: dict[str, str] = {}
        provenance_by_cid: dict[str, str] = {}
        telemetry_by_cid: dict[str, dict[str, Any]] = {}
        private_by_subject: dict[str, list[dict[str, Any]]] = {}
        observations: list[CandidateObservation] = []
        unresolved: list[str] = []

        for cid in target_cids:
            target_info = bound_targets.get(cid)
            cand_ref: str | None = None
            obs_rev = request.candidate_revisions.get(cid)
            if isinstance(target_info, Mapping):
                raw_commit = target_info.get("tree_commit")
                if isinstance(raw_commit, str) and raw_commit.strip():
                    cand_ref = raw_commit.strip()
                if obs_rev is None and target_info.get("revision") is not None:
                    obs_rev = int(target_info["revision"])

            report, telemetry, provenance = self._evaluate_one_candidate(
                run_id=request.run_id,
                cid=cid,
                profile=profile,
                request=request,
                base_ref=base_ref,
                cand_ref=cand_ref,
                allowed_paths=allowed_paths,
                protected_paths=protected_paths,
                timeout_seconds=timeout_s,
            )

            pub_report, priv_findings = _redact_report_for_public(report)
            if priv_findings:
                private_by_subject[cid] = priv_findings

            passed = report.verdict == "pass"
            constraints[cid] = passed
            scores[cid] = {
                **dict(report.metrics),
                "composite": report.score_bps / 10_000.0,
                "score_bps": report.score_bps,
            }
            if report.protected_path_violations:
                violations[cid] = list(report.protected_path_violations)
                unresolved.append(
                    f"Candidate '{cid}' modified protected path(s): "
                    f"{list(report.protected_path_violations)}"
                )
            findings_pub[cid] = list(pub_report["findings"])
            reports_pub[cid] = pub_report
            verdicts[cid] = report.verdict
            metrics_by_cid[cid] = dict(report.metrics)
            input_digests[cid] = report.input_digest
            verification_keys[cid] = report.verification_key
            provenance_by_cid[cid] = provenance
            telemetry_by_cid[cid] = telemetry.to_dict()
            observations.append(
                CandidateObservation(
                    subject_id=cid,
                    observed_revision=obs_rev,
                    report=None if provenance == "unbound" else report,
                    unavailable_reason=(
                        "No immutable artifact on this revision"
                        if provenance == "unbound"
                        else None
                    ),
                )
            )

        # Also evaluate run checks if present on a combined checkpoint request.
        run_report_pub: dict[str, Any] | None = None
        run_report_obj: CanonicalReport | None = None
        if (
            profile.run_checks
            and isinstance(binding, Mapping)
            and isinstance(binding.get("run_facts"), Mapping)
        ):
            facts = RunFacts.from_dict(binding["run_facts"])
            run_report_obj = verify_run(profile, facts, registry=self._registry)
            run_report_pub, run_priv = _redact_report_for_public(run_report_obj)
            if run_priv:
                private_by_subject["__run__"] = run_priv

        self._persist_private_findings(request.run_id, str(request.eval_id), private_by_subject)

        primary_metric_raw = profile.scoring.get("primary_metric")
        primary_metric = str(primary_metric_raw) if primary_metric_raw is not None else None
        dir_raw = str(profile.scoring.get("primary_metric_direction", "maximize"))
        direction: MetricDirection = "minimize" if dir_raw == "minimize" else "maximize"
        progress = summarize_run_progress(
            observations,
            run_report=run_report_obj,
            primary_metric_key=primary_metric,
            primary_metric_direction=direction,
        )

        artifact: dict[str, Any] = {
            "scores": scores,
            "confidence": 1.0,
            "constraints_satisfied": constraints,
            "unresolved_issues": unresolved,
            "protected_path_violations": violations,
            "findings": findings_pub,
            "verdicts": verdicts,
            "metrics": metrics_by_cid,
            "reports": reports_pub,
            "input_digests": input_digests,
            "verification_keys": verification_keys,
            "provenance": provenance_by_cid,
            "spec_digest": profile.spec_digest,
            "spec_id": profile.id,
            "spec_version": profile.version,
            "telemetry": telemetry_by_cid,
            "progress": progress.to_dict(),
        }
        process_payload: dict[str, Any] = {}
        if run_report_pub is not None:
            process_payload["run_report"] = run_report_pub

        return EvaluationResult(
            eval_id=request.eval_id,
            run_id=request.run_id,
            at_seq=request.at_seq,
            category=request.category,
            artifact=artifact,
            process=process_payload,
            recommended_action=None,
            evaluator_id=effective_eval_id,
            evaluator_version=self.version,
            criteria_revision=request.criteria_revision,
            candidate_revisions=dict(request.candidate_revisions),
            protected_path_violations=violations,
        )


__all__ = [
    "PRIVATE_BLOB_PREFIX",
    "VALID_USAGES",
    "DeterministicVerifierAdapter",
    "private_findings_blob_key",
]
