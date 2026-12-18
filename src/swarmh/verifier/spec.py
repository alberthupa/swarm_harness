"""Verification profile validation, default normalization, version pinning, and spec_digest."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.canonical import ENGINE_VERSION, sha256_canonical
from swarmh.verifier.checks._helpers import (
    matches_any_pattern,
    normalize_pattern,
    normalize_rel_path,
)
from swarmh.verifier.model import CheckScope, CheckSpec, VerificationProfile, Visibility
from swarmh.verifier.ports import ScoringPolicy
from swarmh.verifier.registry import CheckRegistry, default_registry
from swarmh.verifier.scoring import default_scoring_policies

SUPPORTED_SCHEMA_VERSIONS: frozenset[int] = frozenset({1})
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "tests/**",
    "tests/*",
    "eval/**",
    "eval/*",
    "benchmarks/**",
    "benchmarks/*",
)
DEFAULT_LIMITS: dict[str, int | float] = {
    "max_files": 256,
    "max_file_bytes": 2 * 1024 * 1024,
    "max_total_bytes": 32 * 1024 * 1024,
    "timeout_seconds": 30.0,
}
_VALID_VISIBILITIES: frozenset[str] = frozenset({"public", "operator_only"})


class ProfileValidationError(ValueError):
    """Structured error raised when a raw verification profile fails validation."""

    def __init__(self, message: str, *, code: str = "invalid_profile", field: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.field = field


def _validate_patterns(raw: Any, *, field: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ProfileValidationError(
            f"Profile field '{field}' must be a list of relative path patterns",
            code="invalid_path_list",
            field=field,
        )
    out: list[str] = []
    for idx, item in enumerate(raw):
        try:
            norm = normalize_pattern(item)
        except ValueError as exc:
            raise ProfileValidationError(
                f"Invalid pattern in {field}[{idx}]: {exc}",
                code="invalid_path_pattern",
                field=f"{field}[{idx}]",
            ) from exc
        if norm not in out:
            out.append(norm)
    return tuple(sorted(out))


def _validate_limits(raw: Any) -> dict[str, int | float]:
    limits = dict(DEFAULT_LIMITS)
    if raw is None:
        return limits
    if not isinstance(raw, Mapping):
        raise ProfileValidationError(
            "Profile field 'limits' must be an object",
            code="invalid_limits",
            field="limits",
        )
    allowed_keys = set(DEFAULT_LIMITS.keys())
    unknown = sorted(str(k) for k in raw if str(k) not in allowed_keys)
    if unknown:
        raise ProfileValidationError(
            f"Unknown limit keys: {unknown}",
            code="unknown_limit_key",
            field="limits",
        )
    for key in ("max_files", "max_file_bytes", "max_total_bytes"):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise ProfileValidationError(
                    f"Limit '{key}' must be a positive integer",
                    code="invalid_limit_value",
                    field=f"limits.{key}",
                )
            limits[key] = val
    if "timeout_seconds" in raw and raw["timeout_seconds"] is not None:
        tval = raw["timeout_seconds"]
        if (
            isinstance(tval, bool)
            or not isinstance(tval, (int, float))
            or not math.isfinite(float(tval))
            or float(tval) <= 0.0
        ):
            raise ProfileValidationError(
                "Limit 'timeout_seconds' must be a positive finite number",
                code="invalid_limit_value",
                field="limits.timeout_seconds",
            )
        limits["timeout_seconds"] = float(tval)
    return limits


def _compile_check_list(
    raw_checks: Any,
    *,
    field: str,
    expected_scope: CheckScope,
    registry: CheckRegistry,
    seen_ids: set[str],
    allowed_paths: tuple[str, ...],
    protected_paths: tuple[str, ...],
    check_versions: dict[str, str],
) -> tuple[CheckSpec, ...]:
    if raw_checks is None:
        return ()
    if not isinstance(raw_checks, (list, tuple)):
        raise ProfileValidationError(
            f"Profile field '{field}' must be a list of check objects",
            code="invalid_checks",
            field=field,
        )
    compiled: list[CheckSpec] = []
    for idx, item in enumerate(raw_checks):
        item_field = f"{field}[{idx}]"
        if not isinstance(item, Mapping):
            raise ProfileValidationError(
                f"{item_field} must be an object",
                code="invalid_check",
                field=item_field,
            )
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ProfileValidationError(
                f"{item_field} missing non-empty string 'id'",
                code="invalid_check_id",
                field=f"{item_field}.id",
            )
        cid = raw_id.strip()
        if cid in seen_ids:
            raise ProfileValidationError(
                f"Duplicate check id '{cid}'",
                code="duplicate_check_id",
                field=f"{item_field}.id",
            )
        seen_ids.add(cid)

        raw_kind = item.get("kind")
        if not isinstance(raw_kind, str) or not raw_kind.strip():
            raise ProfileValidationError(
                f"{item_field} missing non-empty string 'kind'",
                code="invalid_check_kind",
                field=f"{item_field}.kind",
            )
        kind = raw_kind.strip()
        handler = registry.get(kind)
        if handler is None:
            raise ProfileValidationError(
                f"Unknown check kind '{kind}'",
                code="unknown_check_kind",
                field=f"{item_field}.kind",
            )
        if handler.scope != expected_scope:
            raise ProfileValidationError(
                f"Check '{cid}' of kind '{kind}' has scope '{handler.scope}', "
                f"expected '{expected_scope}' in '{field}'",
                code="check_scope_mismatch",
                field=f"{item_field}.kind",
            )

        required = bool(item.get("required", True))
        raw_weight = item.get("weight_bps", 0)
        if isinstance(raw_weight, bool) or not isinstance(raw_weight, int) or raw_weight < 0:
            raise ProfileValidationError(
                f"{item_field}.weight_bps must be a non-negative integer",
                code="invalid_weight",
                field=f"{item_field}.weight_bps",
            )
        raw_vis = str(item.get("visibility", "public"))
        if raw_vis not in _VALID_VISIBILITIES:
            raise ProfileValidationError(
                f"{item_field}.visibility must be one of {sorted(_VALID_VISIBILITIES)}",
                code="invalid_visibility",
                field=f"{item_field}.visibility",
            )
        vis: Visibility = "operator_only" if raw_vis == "operator_only" else "public"

        # Support both nested `params: {...}` and ergonomic flat check fields (e.g. `path`, `key`).
        reserved_keys = {"id", "kind", "params", "required", "weight_bps", "visibility"}
        if "params" in item and item["params"] is not None:
            if not isinstance(item["params"], Mapping):
                raise ProfileValidationError(
                    f"{item_field}.params must be an object",
                    code="invalid_check_params",
                    field=f"{item_field}.params",
                )
            raw_params: dict[str, Any] = dict(item["params"])
            for k, v in item.items():
                if k not in reserved_keys and k not in raw_params:
                    raw_params[str(k)] = v
        else:
            raw_params = {str(k): v for k, v in item.items() if k not in reserved_keys}

        try:
            validated_params = dict(handler.validate_params(raw_params))
        except (TypeError, ValueError) as exc:
            raise ProfileValidationError(
                f"Invalid parameters for check '{cid}' ({kind}): {exc}",
                code="invalid_check_params",
                field=f"{item_field}.params",
            ) from exc

        # Enforce path declarations for artifact checks.
        if expected_scope == "artifact":
            if "path" in validated_params and isinstance(validated_params["path"], str):
                target_path = normalize_rel_path(validated_params["path"])
                if allowed_paths and not matches_any_pattern(target_path, allowed_paths):
                    raise ProfileValidationError(
                        f"Check '{cid}' targets path '{target_path}' outside allowed_paths",
                        code="undeclared_check_path",
                        field=f"{item_field}.path",
                    )
            if kind == "script.run":
                script_path = normalize_rel_path(str(validated_params["script"]))
                # Security invariant: candidates must never be able to modify the verifier script.
                if (
                    allowed_paths
                    and matches_any_pattern(script_path, allowed_paths)
                    and not matches_any_pattern(script_path, protected_paths)
                ):
                    raise ProfileValidationError(
                        f"Trusted script '{script_path}' in check '{cid}' must not be "
                        "candidate-editable (put in protected_paths or outside allowed_paths)",
                        code="script_in_allowed_paths",
                        field=f"{item_field}.script",
                    )

        check_versions[kind] = handler.version
        compiled.append(
            CheckSpec(
                id=cid,
                kind=kind,
                params=validated_params,
                required=required,
                weight_bps=raw_weight,
                visibility=vis,
            )
        )
    return tuple(sorted(compiled, key=lambda c: c.id))


def compile_profile(
    raw: Mapping[str, Any],
    *,
    registry: CheckRegistry | None = None,
    scoring_policies: Mapping[str, ScoringPolicy] | None = None,
) -> VerificationProfile:
    """Validate, normalize, pin versions, and hash a raw verification profile dict."""
    if not isinstance(raw, Mapping):
        raise ProfileValidationError("Profile must be an object", code="invalid_profile")

    reg = registry if registry is not None else default_registry()
    policies = scoring_policies if scoring_policies is not None else default_scoring_policies()

    raw_schema = raw.get("schema_version", 1)
    if (
        isinstance(raw_schema, bool)
        or not isinstance(raw_schema, int)
        or raw_schema not in SUPPORTED_SCHEMA_VERSIONS
    ):
        raise ProfileValidationError(
            f"Unsupported profile schema_version: {raw_schema!r}",
            code="unsupported_schema_version",
            field="schema_version",
        )

    raw_id = raw.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ProfileValidationError(
            "Profile requires non-empty string 'id'",
            code="invalid_profile_id",
            field="id",
        )
    profile_id = raw_id.strip()

    raw_version = raw.get("version")
    if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise ProfileValidationError(
            "Profile requires positive integer 'version'",
            code="invalid_profile_version",
            field="version",
        )

    allowed_paths = _validate_patterns(raw.get("allowed_paths"), field="allowed_paths")
    raw_protected = raw.get("protected_paths")
    protected_paths = (
        _validate_patterns(raw_protected, field="protected_paths")
        if raw_protected is not None
        else DEFAULT_PROTECTED_PATHS
    )

    # Reject exact overlap between allowed_paths and protected_paths.
    overlap = sorted(set(allowed_paths) & set(protected_paths))
    if overlap:
        raise ProfileValidationError(
            f"allowed_paths and protected_paths overlap on {overlap}",
            code="path_policy_overlap",
            field="allowed_paths",
        )

    limits = _validate_limits(raw.get("limits"))

    raw_scoring = raw.get("scoring") or {"policy": "all_required"}
    if not isinstance(raw_scoring, Mapping):
        raise ProfileValidationError(
            "Profile field 'scoring' must be an object",
            code="invalid_scoring",
            field="scoring",
        )
    policy_name = str(raw_scoring.get("policy", "all_required"))
    policy = policies.get(policy_name)
    if policy is None:
        raise ProfileValidationError(
            f"Unknown scoring policy '{policy_name}' (known: {sorted(policies.keys())})",
            code="unknown_scoring_policy",
            field="scoring.policy",
        )
    try:
        validated_scoring = dict(policy.validate_config(raw_scoring))
    except (TypeError, ValueError) as exc:
        raise ProfileValidationError(
            f"Invalid scoring configuration: {exc}",
            code="invalid_scoring",
            field="scoring",
        ) from exc

    # Support both `artifact_checks` and ergonomic alias `checks`.
    if "artifact_checks" in raw and "checks" in raw:
        raise ProfileValidationError(
            "Specify either 'artifact_checks' or 'checks', not both",
            code="ambiguous_checks_field",
            field="artifact_checks",
        )
    raw_artifact_checks = (
        raw.get("artifact_checks") if "artifact_checks" in raw else raw.get("checks")
    )
    raw_run_checks = raw.get("run_checks")

    seen_ids: set[str] = set()
    check_versions: dict[str, str] = {}
    run_checks = _compile_check_list(
        raw_run_checks,
        field="run_checks",
        expected_scope="run",
        registry=reg,
        seen_ids=seen_ids,
        allowed_paths=allowed_paths,
        protected_paths=protected_paths,
        check_versions=check_versions,
    )
    artifact_checks = _compile_check_list(
        raw_artifact_checks,
        field="artifact_checks" if "artifact_checks" in raw else "checks",
        expected_scope="artifact",
        registry=reg,
        seen_ids=seen_ids,
        allowed_paths=allowed_paths,
        protected_paths=protected_paths,
        check_versions=check_versions,
    )

    if not run_checks and not artifact_checks:
        raise ProfileValidationError(
            "Profile must define at least one check in 'run_checks' or 'artifact_checks'",
            code="empty_profile",
            field="artifact_checks",
        )

    # Validate optional pinned engine_version if caller specified one.
    if raw.get("engine_version") is not None and str(raw["engine_version"]) != ENGINE_VERSION:
        raise ProfileValidationError(
            f"Requested engine_version '{raw['engine_version']}' does not match installed "
            f"engine '{ENGINE_VERSION}'",
            code="engine_version_mismatch",
            field="engine_version",
        )

    draft = VerificationProfile(
        schema_version=raw_schema,
        id=profile_id,
        version=raw_version,
        allowed_paths=allowed_paths,
        protected_paths=protected_paths,
        run_checks=run_checks,
        artifact_checks=artifact_checks,
        scoring=validated_scoring,
        limits=limits,
        engine_version=ENGINE_VERSION,
        check_versions=check_versions,
        spec_digest="",
    )
    digest = sha256_canonical(draft.to_canonical_payload())
    return VerificationProfile(
        schema_version=draft.schema_version,
        id=draft.id,
        version=draft.version,
        allowed_paths=draft.allowed_paths,
        protected_paths=draft.protected_paths,
        run_checks=draft.run_checks,
        artifact_checks=draft.artifact_checks,
        scoring=draft.scoring,
        limits=draft.limits,
        engine_version=draft.engine_version,
        check_versions=draft.check_versions,
        spec_digest=digest,
    )


__all__ = [
    "DEFAULT_LIMITS",
    "DEFAULT_PROTECTED_PATHS",
    "SUPPORTED_SCHEMA_VERSIONS",
    "ProfileValidationError",
    "compile_profile",
]
