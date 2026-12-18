"""Standalone, pure-Python deterministic verification engine (`swarmh.verifier`).

Zero harness imports, zero filesystem/network I/O, zero wall-clock or randomness access.
"""

from __future__ import annotations

from swarmh.verifier.canonical import (
    ENGINE_VERSION,
    canonical_json_bytes,
    canonical_json_str,
    sha256_bytes,
    sha256_canonical,
)
from swarmh.verifier.engine import (
    compute_artifact_verification_key,
    compute_run_verification_key,
    verify,
    verify_artifact,
    verify_run,
)
from swarmh.verifier.model import (
    CandidateDelta,
    CandidateObservation,
    CandidateProgress,
    CanonicalReport,
    CheckScope,
    CheckSpec,
    CheckStatus,
    CommandResult,
    DeltaStatus,
    EvidenceEnvelope,
    Finding,
    MetricDirection,
    ProgressStatus,
    ProgressSummary,
    Purpose,
    RunFacts,
    Verdict,
    VerificationProfile,
    Visibility,
)
from swarmh.verifier.ports import (
    CheckHandler,
    CommandExecutor,
    InMemorySnapshotView,
    ScoringOutcome,
    ScoringPolicy,
    SnapshotView,
    Subject,
)
from swarmh.verifier.progress import summarize_run_progress
from swarmh.verifier.registry import CheckRegistry, default_registry
from swarmh.verifier.scoring import (
    MAX_SCORE_BPS,
    AllRequiredScoringPolicy,
    MetricThresholdScoringPolicy,
    WeightedThresholdScoringPolicy,
    default_scoring_policies,
)
from swarmh.verifier.spec import (
    DEFAULT_LIMITS,
    DEFAULT_PROTECTED_PATHS,
    SUPPORTED_SCHEMA_VERSIONS,
    ProfileValidationError,
    compile_profile,
)

__all__ = [
    "DEFAULT_LIMITS",
    "DEFAULT_PROTECTED_PATHS",
    "ENGINE_VERSION",
    "MAX_SCORE_BPS",
    "SUPPORTED_SCHEMA_VERSIONS",
    "AllRequiredScoringPolicy",
    "CandidateDelta",
    "CandidateObservation",
    "CandidateProgress",
    "CanonicalReport",
    "CheckHandler",
    "CheckRegistry",
    "CheckScope",
    "CheckSpec",
    "CheckStatus",
    "CommandExecutor",
    "CommandResult",
    "DeltaStatus",
    "EvidenceEnvelope",
    "Finding",
    "InMemorySnapshotView",
    "MetricDirection",
    "MetricThresholdScoringPolicy",
    "ProfileValidationError",
    "ProgressStatus",
    "ProgressSummary",
    "Purpose",
    "RunFacts",
    "ScoringOutcome",
    "ScoringPolicy",
    "SnapshotView",
    "Subject",
    "Verdict",
    "VerificationProfile",
    "Visibility",
    "WeightedThresholdScoringPolicy",
    "canonical_json_bytes",
    "canonical_json_str",
    "compile_profile",
    "compute_artifact_verification_key",
    "compute_run_verification_key",
    "default_registry",
    "default_scoring_policies",
    "sha256_bytes",
    "sha256_canonical",
    "summarize_run_progress",
    "verify",
    "verify_artifact",
    "verify_run",
]
