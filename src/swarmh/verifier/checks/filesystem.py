"""Pure filesystem/file-level check handlers (`file.*`)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.canonical import sha256_bytes
from swarmh.verifier.checks._helpers import (
    read_snapshot_bytes,
    require_int,
    require_rel_path,
    require_snapshot,
)
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class FileExistsCheck:
    kind: str = "file.exists"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"path": require_rel_path(params)}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        snap_or_err = require_snapshot(subject, spec)
        if isinstance(snap_or_err, Finding):
            return snap_or_err
        rel_path = str(spec.params["path"])
        if snap_or_err.exists(rel_path):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="pass",
                code="file_exists",
                message=f"File '{rel_path}' exists",
                evidence={"path": rel_path},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="fail",
            code="missing_file",
            message=f"Required file '{rel_path}' is missing",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )


class FileNonEmptyCheck:
    kind: str = "file.non_empty"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"path": require_rel_path(params)}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        snap_or_err = require_snapshot(subject, spec)
        if isinstance(snap_or_err, Finding):
            return snap_or_err
        rel_path = str(spec.params["path"])
        size = snap_or_err.stat_size(rel_path)
        if size is None or not snap_or_err.exists(rel_path):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_file",
                message=f"Required file '{rel_path}' is missing",
                evidence={"path": rel_path},
                visibility=spec.visibility,
            )
        if size <= 0:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="empty_file",
                message=f"File '{rel_path}' is empty",
                evidence={"path": rel_path, "size": size},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="file_non_empty",
            message=f"File '{rel_path}' is non-empty ({size} bytes)",
            evidence={"path": rel_path, "size": size},
            visibility=spec.visibility,
        )


class FileMaxBytesCheck:
    kind: str = "file.max_bytes"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "path": require_rel_path(params),
            "max_bytes": require_int(params, "max_bytes", min_value=0),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        snap_or_err = require_snapshot(subject, spec)
        if isinstance(snap_or_err, Finding):
            return snap_or_err
        rel_path = str(spec.params["path"])
        max_bytes = int(spec.params["max_bytes"])
        size = snap_or_err.stat_size(rel_path)
        if size is None or not snap_or_err.exists(rel_path):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_file",
                message=f"Required file '{rel_path}' is missing",
                evidence={"path": rel_path},
                visibility=spec.visibility,
            )
        if size > max_bytes:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="exceeds_max_bytes",
                message=f"File '{rel_path}' is {size} bytes, exceeding max {max_bytes}",
                evidence={"path": rel_path, "actual_bytes": size, "max_bytes": max_bytes},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="within_max_bytes",
            message=f"File '{rel_path}' is within max_bytes ({size}/{max_bytes})",
            evidence={"path": rel_path, "actual_bytes": size, "max_bytes": max_bytes},
            visibility=spec.visibility,
        )


class FileHashMatchCheck:
    kind: str = "file.hash_match"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        rel_path = require_rel_path(params)
        raw_sha = params.get("sha256")
        if not isinstance(raw_sha, str) or not _HEX_SHA256_RE.match(raw_sha.strip().lower()):
            msg = "Check parameter 'sha256' must be a 64-character hex SHA-256 digest"
            raise ValueError(msg)
        return {"path": rel_path, "sha256": raw_sha.strip().lower()}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        expected = str(spec.params["sha256"])
        data_or_err = read_snapshot_bytes(subject, spec, rel_path)
        if isinstance(data_or_err, Finding):
            return data_or_err
        actual = sha256_bytes(data_or_err)
        if actual != expected:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="hash_mismatch",
                message=f"SHA-256 mismatch for '{rel_path}'",
                evidence={"path": rel_path, "expected_sha256": expected, "actual_sha256": actual},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="hash_matched",
            message=f"SHA-256 matched for '{rel_path}'",
            evidence={"path": rel_path, "sha256": actual},
            visibility=spec.visibility,
        )


FILESYSTEM_CHECKS = (
    FileExistsCheck(),
    FileNonEmptyCheck(),
    FileMaxBytesCheck(),
    FileHashMatchCheck(),
)

__all__ = [
    "FILESYSTEM_CHECKS",
    "FileExistsCheck",
    "FileHashMatchCheck",
    "FileMaxBytesCheck",
    "FileNonEmptyCheck",
]
