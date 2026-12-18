"""Unit tests for profile validation, compilation, version pinning, and CheckRegistry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from swarmh.verifier import (
    ENGINE_VERSION,
    CheckRegistry,
    CheckSpec,
    Finding,
    ProfileValidationError,
    Subject,
    compile_profile,
    default_registry,
)

pytestmark = pytest.mark.unit


def _valid_profile_dict() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "id": "submission",
        "version": 1,
        "allowed_paths": ["output/result.json"],
        "run_checks": [
            {"id": "participation", "kind": "count.min", "field": "publishers", "min": 2},
        ],
        "artifact_checks": [
            {
                "id": "title",
                "kind": "json.nonempty_string",
                "path": "output/result.json",
                "key": "title",
            },
            {
                "id": "items",
                "kind": "json.array_length",
                "path": "output/result.json",
                "key": "items",
                "length": 3,
            },
        ],
    }


def test_compile_profile_pins_defaults_versions_and_digest() -> None:
    raw = _valid_profile_dict()
    profile = compile_profile(raw)
    assert profile.schema_version == 1
    assert profile.id == "submission"
    assert profile.version == 1
    assert profile.engine_version == ENGINE_VERSION
    assert set(profile.check_versions.keys()) == {
        "count.min",
        "json.nonempty_string",
        "json.array_length",
    }
    assert [c.id for c in profile.artifact_checks] == ["items", "title"]
    assert len(profile.spec_digest) == 64

    # Re-ordering checks produces the exact same canonical spec_digest.
    raw_reordered = _valid_profile_dict()
    raw_reordered["artifact_checks"] = list(reversed(raw_reordered["artifact_checks"]))
    assert compile_profile(raw_reordered).spec_digest == profile.spec_digest


def test_compile_profile_accepts_checks_alias_and_run_only() -> None:
    artifact_only = compile_profile(
        {
            "id": "answer",
            "version": 1,
            "allowed_paths": ["result.json"],
            "checks": [
                {"id": "format", "kind": "json.valid", "path": "result.json"},
                {"id": "answer", "kind": "json.has_key", "path": "result.json", "key": "answer"},
            ],
        }
    )
    assert len(artifact_only.artifact_checks) == 2
    assert artifact_only.run_checks == ()

    run_only = compile_profile(
        {
            "id": "run_health",
            "version": 1,
            "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 1}],
        }
    )
    assert len(run_only.run_checks) == 1
    assert run_only.artifact_checks == ()


@pytest.mark.parametrize(
    ("mutator", "expected_code"),
    [
        (lambda d: d.update(schema_version=99), "unsupported_schema_version"),
        (lambda d: d.update(id="  "), "invalid_profile_id"),
        (lambda d: d.update(version=0), "invalid_profile_version"),
        (lambda d: d.update(run_checks=[], artifact_checks=[]), "empty_profile"),
        (
            lambda d: d["artifact_checks"].append(
                {"id": "title", "kind": "json.valid", "path": "output/result.json"}
            ),
            "duplicate_check_id",
        ),
        (
            lambda d: d["artifact_checks"].append(
                {"id": "x", "kind": "nonexistent.check", "path": "output/result.json"}
            ),
            "unknown_check_kind",
        ),
        (
            lambda d: d["artifact_checks"].append(
                {"id": "wrong_scope", "kind": "run.min_publishers", "min": 1}
            ),
            "check_scope_mismatch",
        ),
        (
            lambda d: d["artifact_checks"].append(
                {"id": "outside", "kind": "file.exists", "path": "secret.json"}
            ),
            "undeclared_check_path",
        ),
        (
            lambda d: d.update(allowed_paths=["../escape.json"]),
            "invalid_path_pattern",
        ),
        (
            lambda d: d.update(allowed_paths=["tests/**"], protected_paths=["tests/**"]),
            "path_policy_overlap",
        ),
        (
            lambda d: d.update(scoring={"policy": "unknown_policy"}),
            "unknown_scoring_policy",
        ),
        (
            lambda d: d.update(limits={"timeout_seconds": -5}),
            "invalid_limit_value",
        ),
    ],
)
def test_compile_profile_rejects_malformed_inputs(mutator: Any, expected_code: str) -> None:
    raw = _valid_profile_dict()
    mutator(raw)
    with pytest.raises(ProfileValidationError) as exc_info:
        compile_profile(raw)
    assert exc_info.value.code == expected_code


def test_compile_profile_rejects_candidate_editable_script() -> None:
    raw: dict[str, Any] = {
        "id": "script_sec",
        "version": 1,
        "allowed_paths": ["scripts/**"],
        "protected_paths": ["eval/**"],
        "artifact_checks": [
            {"id": "score", "kind": "script.run", "script": "scripts/grade.py"},
        ],
    }
    with pytest.raises(ProfileValidationError) as exc_info:
        compile_profile(raw)
    assert exc_info.value.code == "script_in_allowed_paths"

    # Script in protected_paths is accepted.
    raw["artifact_checks"][0]["script"] = "eval/grade.py"
    compiled = compile_profile(raw)
    assert compiled.artifact_checks[0].params["script"] == "eval/grade.py"


def test_custom_check_registration_works_without_touching_engine() -> None:
    class AlwaysPassCustomCheck:
        kind = "custom.ping"
        version = "0.1.0"
        scope = "artifact"

        def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
            return {"tag": str(params.get("tag", "ok"))}

        def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
            del subject
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="pass",
                code="pong",
                message="custom ok",
                evidence={"tag": spec.params["tag"]},
                visibility=spec.visibility,
            )

    reg: CheckRegistry = default_registry()
    reg.register(AlwaysPassCustomCheck())  # type: ignore[arg-type]
    assert reg.has("custom.ping")
    profile = compile_profile(
        {
            "id": "custom",
            "version": 1,
            "artifact_checks": [{"id": "c1", "kind": "custom.ping", "tag": "alpha"}],
        },
        registry=reg,
    )
    assert profile.check_versions["custom.ping"] == "0.1.0"
