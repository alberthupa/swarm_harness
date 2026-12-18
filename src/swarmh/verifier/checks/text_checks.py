"""Pure text check handlers (`text.*`)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.checks._helpers import (
    optional_int,
    read_snapshot_text,
    require_nonempty_str,
    require_rel_path,
)
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject


class TextContainsCheck:
    kind: str = "text.contains"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "path": require_rel_path(params),
            "substring": require_nonempty_str(params, "substring"),
            "case_sensitive": bool(params.get("case_sensitive", True)),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        substring = str(spec.params["substring"])
        case_sensitive = bool(spec.params.get("case_sensitive", True))
        text_or_err = read_snapshot_text(subject, spec, rel_path)
        if isinstance(text_or_err, Finding):
            return text_or_err
        haystack = text_or_err if case_sensitive else text_or_err.lower()
        needle = substring if case_sensitive else substring.lower()
        if needle not in haystack:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="substring_not_found",
                message=f"File '{rel_path}' does not contain required text",
                evidence={"path": rel_path, "substring": substring},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="substring_found",
            message=f"File '{rel_path}' contains required text",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )


class TextRegexMatchCheck:
    kind: str = "text.regex_match"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        rel_path = require_rel_path(params)
        pattern = require_nonempty_str(params, "pattern")
        try:
            re.compile(pattern)
        except re.error as exc:
            msg = f"Invalid regular expression in 'pattern': {exc}"
            raise ValueError(msg) from exc
        return {
            "path": rel_path,
            "pattern": pattern,
            "multiline": bool(params.get("multiline", True)),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        pattern = str(spec.params["pattern"])
        flags = re.MULTILINE if bool(spec.params.get("multiline", True)) else 0
        text_or_err = read_snapshot_text(subject, spec, rel_path)
        if isinstance(text_or_err, Finding):
            return text_or_err
        if re.search(pattern, text_or_err, flags=flags) is None:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="regex_not_matched",
                message=f"File '{rel_path}' did not match pattern",
                evidence={"path": rel_path, "pattern": pattern},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="regex_matched",
            message=f"File '{rel_path}' matched pattern",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )


class TextLineCountCheck:
    kind: str = "text.line_count"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {"path": require_rel_path(params)}
        min_l = optional_int(params, "min_lines", min_value=0)
        max_l = optional_int(params, "max_lines", min_value=0)
        exact = optional_int(params, "exact_lines", min_value=0)
        if min_l is None and max_l is None and exact is None:
            msg = "text.line_count requires at least one of 'min_lines', 'max_lines', 'exact_lines'"
            raise ValueError(msg)
        if min_l is not None:
            out["min_lines"] = min_l
        if max_l is not None:
            out["max_lines"] = max_l
        if exact is not None:
            out["exact_lines"] = exact
        if min_l is not None and max_l is not None and min_l > max_l:
            msg = "min_lines cannot exceed max_lines"
            raise ValueError(msg)
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        text_or_err = read_snapshot_text(subject, spec, rel_path)
        if isinstance(text_or_err, Finding):
            return text_or_err
        count = len(text_or_err.splitlines())
        exact = spec.params.get("exact_lines")
        min_l = spec.params.get("min_lines")
        max_l = spec.params.get("max_lines")
        if exact is not None and count != int(exact):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="line_count_mismatch",
                message=f"File '{rel_path}' has {count} lines, expected {int(exact)}",
                evidence={"path": rel_path, "actual": count, "expected": int(exact)},
                visibility=spec.visibility,
            )
        if min_l is not None and count < int(min_l):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="line_count_below_min",
                message=f"File '{rel_path}' has {count} lines, minimum is {int(min_l)}",
                evidence={"path": rel_path, "actual": count, "min_lines": int(min_l)},
                visibility=spec.visibility,
            )
        if max_l is not None and count > int(max_l):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="line_count_above_max",
                message=f"File '{rel_path}' has {count} lines, maximum is {int(max_l)}",
                evidence={"path": rel_path, "actual": count, "max_lines": int(max_l)},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="line_count_ok",
            message=f"File '{rel_path}' line count ({count}) satisfies constraint",
            evidence={"path": rel_path, "actual": count},
            visibility=spec.visibility,
        )


TEXT_CHECKS = (
    TextContainsCheck(),
    TextRegexMatchCheck(),
    TextLineCountCheck(),
)

__all__ = [
    "TEXT_CHECKS",
    "TextContainsCheck",
    "TextLineCountCheck",
    "TextRegexMatchCheck",
]
