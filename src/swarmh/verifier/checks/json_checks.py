"""Pure JSON check handlers (`json.*`)."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.canonical import freeze_value, thaw_value
from swarmh.verifier.checks._helpers import (
    optional_finite_float,
    read_snapshot_text,
    require_int,
    require_nonempty_str,
    require_rel_path,
    truncate_text,
)
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject

_VALID_JSON_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})


def _parse_json_doc(subject: Subject, spec: CheckSpec, rel_path: str) -> Any | Finding:
    text_or_err = read_snapshot_text(subject, spec, rel_path)
    if isinstance(text_or_err, Finding):
        return text_or_err
    try:
        return json.loads(text_or_err)
    except json.JSONDecodeError as exc:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="invalid_json",
            message=f"File '{rel_path}' is not valid JSON: {truncate_text(exc.msg, 120)}",
            evidence={"path": rel_path, "line": exc.lineno, "column": exc.colno},
            visibility=spec.visibility,
        )


def _lookup_dotted_key(doc: Any, dotted_key: str) -> tuple[bool, Any]:
    """Resolve a top-level or dot-separated key path in a JSON object."""
    if not isinstance(doc, Mapping):
        return False, None
    if dotted_key in doc:
        return True, doc[dotted_key]
    current: Any = doc
    for part in dotted_key.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return False, None
    return True, current


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "object":
        return isinstance(value, Mapping)
    if expected_type == "array":
        return isinstance(value, (list, tuple))
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if expected_type == "null":
        return value is None
    return False


class JsonValidCheck:
    kind: str = "json.valid"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"path": require_rel_path(params)}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="valid_json",
            message=f"File '{rel_path}' is valid JSON",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )


class JsonHasKeyCheck:
    kind: str = "json.has_key"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "path": require_rel_path(params),
            "key": require_nonempty_str(params, "key"),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        key = str(spec.params["key"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        found, _ = _lookup_dotted_key(doc_or_err, key)
        if not found:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_key",
                message=f"JSON file '{rel_path}' is missing key '{key}'",
                evidence={"path": rel_path, "key": key},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="key_present",
            message=f"JSON file '{rel_path}' contains key '{key}'",
            evidence={"path": rel_path, "key": key},
            visibility=spec.visibility,
        )


class JsonNonEmptyStringCheck:
    kind: str = "json.nonempty_string"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "path": require_rel_path(params),
            "key": require_nonempty_str(params, "key"),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        key = str(spec.params["key"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        found, value = _lookup_dotted_key(doc_or_err, key)
        if not found:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_key",
                message=f"JSON file '{rel_path}' is missing key '{key}'",
                evidence={"path": rel_path, "key": key},
                visibility=spec.visibility,
            )
        if not isinstance(value, str) or not value.strip():
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="empty_or_non_string",
                message=f"Key '{key}' in '{rel_path}' must be a non-empty string",
                evidence={"path": rel_path, "key": key, "actual_type": type(value).__name__},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="nonempty_string",
            message=f"Key '{key}' in '{rel_path}' is a non-empty string",
            evidence={"path": rel_path, "key": key},
            visibility=spec.visibility,
        )


class JsonArrayLengthCheck:
    kind: str = "json.array_length"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {
            "path": require_rel_path(params),
            "key": require_nonempty_str(params, "key"),
        }
        has_bound = False
        if params.get("length") is not None:
            out["length"] = require_int(params, "length", min_value=0)
            has_bound = True
        if params.get("min_length") is not None:
            out["min_length"] = require_int(params, "min_length", min_value=0)
            has_bound = True
        if params.get("max_length") is not None:
            out["max_length"] = require_int(params, "max_length", min_value=0)
            has_bound = True
        if not has_bound:
            msg = "json.array_length requires at least one of 'length', 'min_length', 'max_length'"
            raise ValueError(msg)
        if (
            "min_length" in out
            and "max_length" in out
            and int(out["min_length"]) > int(out["max_length"])
        ):
            msg = "min_length cannot exceed max_length"
            raise ValueError(msg)
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        key = str(spec.params["key"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        found, value = _lookup_dotted_key(doc_or_err, key)
        if not found:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_key",
                message=f"JSON file '{rel_path}' is missing key '{key}'",
                evidence={"path": rel_path, "key": key},
                visibility=spec.visibility,
            )
        if not isinstance(value, list):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="not_an_array",
                message=f"Key '{key}' in '{rel_path}' is not an array",
                evidence={"path": rel_path, "key": key, "actual_type": type(value).__name__},
                visibility=spec.visibility,
            )
        actual = len(value)
        exact = spec.params.get("length")
        min_len = spec.params.get("min_length")
        max_len = spec.params.get("max_length")
        if exact is not None and actual != int(exact):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="length_mismatch",
                message=f"'{key}' has {actual} entries, expected {int(exact)}",
                evidence={"path": rel_path, "key": key, "expected": int(exact), "actual": actual},
                visibility=spec.visibility,
            )
        if min_len is not None and actual < int(min_len):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="length_below_min",
                message=f"'{key}' has {actual} entries, minimum is {int(min_len)}",
                evidence={"path": rel_path, "key": key, "min": int(min_len), "actual": actual},
                visibility=spec.visibility,
            )
        if max_len is not None and actual > int(max_len):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="length_above_max",
                message=f"'{key}' has {actual} entries, maximum is {int(max_len)}",
                evidence={"path": rel_path, "key": key, "max": int(max_len), "actual": actual},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="array_length_ok",
            message=f"'{key}' length ({actual}) satisfies constraint",
            evidence={"path": rel_path, "key": key, "actual": actual},
            visibility=spec.visibility,
        )


class JsonValueEqualsCheck:
    kind: str = "json.value_equals"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        if "expected" not in params:
            msg = "json.value_equals requires parameter 'expected'"
            raise ValueError(msg)
        # Ensure expected is JSON-canonical / finite.
        expected = thaw_value(freeze_value(params["expected"]))
        return {
            "path": require_rel_path(params),
            "key": require_nonempty_str(params, "key"),
            "expected": expected,
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        key = str(spec.params["key"])
        expected = thaw_value(spec.params["expected"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        found, actual = _lookup_dotted_key(doc_or_err, key)
        if not found:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_key",
                message=f"JSON file '{rel_path}' is missing key '{key}'",
                evidence={"path": rel_path, "key": key},
                visibility=spec.visibility,
            )
        # Avoid Python's True == 1 / False == 0 pitfall.
        same = (type(actual) is bool) == (type(expected) is bool) and actual == expected
        if not same:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="value_mismatch",
                message=f"Key '{key}' in '{rel_path}' did not match expected value",
                evidence={"path": rel_path, "key": key, "expected": expected, "actual": actual},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="value_matched",
            message=f"Key '{key}' in '{rel_path}' matched expected value",
            evidence={"path": rel_path, "key": key},
            visibility=spec.visibility,
        )


class JsonNumericRangeCheck:
    """Validate that a numeric JSON key lies in [min, max] and optionally export it as a metric."""

    kind: str = "json.numeric_range"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {
            "path": require_rel_path(params),
            "key": require_nonempty_str(params, "key"),
        }
        min_v = optional_finite_float(params, "min")
        max_v = optional_finite_float(params, "max")
        if min_v is not None:
            out["min"] = min_v
        if max_v is not None:
            out["max"] = max_v
        if min_v is not None and max_v is not None and min_v > max_v:
            msg = "min cannot exceed max"
            raise ValueError(msg)
        metric_name = params.get("metric_name")
        if metric_name is not None:
            if not isinstance(metric_name, str) or not metric_name.strip():
                msg = "metric_name must be a non-empty string"
                raise ValueError(msg)
            out["metric_name"] = metric_name.strip()
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        key = str(spec.params["key"])
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        found, raw_val = _lookup_dotted_key(doc_or_err, key)
        if not found:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_key",
                message=f"JSON file '{rel_path}' is missing key '{key}'",
                evidence={"path": rel_path, "key": key},
                visibility=spec.visibility,
            )
        if (
            isinstance(raw_val, bool)
            or not isinstance(raw_val, (int, float))
            or not math.isfinite(float(raw_val))
        ):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="not_a_number",
                message=f"Key '{key}' in '{rel_path}' is not a finite number",
                evidence={"path": rel_path, "key": key, "actual_type": type(raw_val).__name__},
                visibility=spec.visibility,
            )
        val = float(raw_val)
        metric_name = str(spec.params.get("metric_name") or key)
        metrics = {metric_name: val}
        min_v = spec.params.get("min")
        max_v = spec.params.get("max")
        if min_v is not None and val < float(min_v):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="value_below_min",
                message=f"Key '{key}' value {val} is below minimum {float(min_v)}",
                evidence={"path": rel_path, "key": key, "actual": val, "min": float(min_v)},
                visibility=spec.visibility,
                metrics=metrics,
            )
        if max_v is not None and val > float(max_v):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="value_above_max",
                message=f"Key '{key}' value {val} exceeds maximum {float(max_v)}",
                evidence={"path": rel_path, "key": key, "actual": val, "max": float(max_v)},
                visibility=spec.visibility,
                metrics=metrics,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="numeric_in_range",
            message=f"Key '{key}' value {val} is within bounds",
            evidence={"path": rel_path, "key": key, "actual": val},
            visibility=spec.visibility,
            metrics=metrics,
        )


class JsonSchemaSubsetCheck:
    """Validate a lightweight declarative subset of JSON Schema (type, required, properties)."""

    kind: str = "json.schema_subset"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        rel_path = require_rel_path(params)
        schema = params.get("schema")
        if not isinstance(schema, Mapping):
            msg = "json.schema_subset requires an object parameter 'schema'"
            raise ValueError(msg)
        cleaned: dict[str, Any] = {}
        root_type = schema.get("type")
        if root_type is not None:
            if not isinstance(root_type, str) or root_type not in _VALID_JSON_TYPES:
                msg = f"Unsupported schema type: {root_type!r}"
                raise ValueError(msg)
            cleaned["type"] = root_type
        required = schema.get("required")
        if required is not None:
            if not isinstance(required, (list, tuple)) or not all(
                isinstance(k, str) and k for k in required
            ):
                msg = "schema.required must be a list of non-empty strings"
                raise ValueError(msg)
            cleaned["required"] = sorted({str(k) for k in required})
        properties = schema.get("properties")
        if properties is not None:
            if not isinstance(properties, Mapping):
                msg = "schema.properties must be an object"
                raise ValueError(msg)
            clean_props: dict[str, dict[str, Any]] = {}
            for prop_name, prop_spec in sorted(properties.items()):
                if not isinstance(prop_spec, Mapping):
                    msg = f"schema.properties.{prop_name} must be an object"
                    raise ValueError(msg)
                ptype = prop_spec.get("type")
                if ptype is not None and (
                    not isinstance(ptype, str) or ptype not in _VALID_JSON_TYPES
                ):
                    msg = f"Unsupported type for property '{prop_name}': {ptype!r}"
                    raise ValueError(msg)
                clean_props[str(prop_name)] = {"type": ptype} if ptype is not None else {}
            cleaned["properties"] = clean_props
        if "additional_properties" in schema:
            cleaned["additional_properties"] = bool(schema["additional_properties"])
        return {"path": rel_path, "schema": cleaned}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        schema = spec.params["schema"]
        doc_or_err = _parse_json_doc(subject, spec, rel_path)
        if isinstance(doc_or_err, Finding):
            return doc_or_err
        root_type = schema.get("type")
        if root_type is not None and not _matches_json_type(doc_or_err, str(root_type)):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="type_mismatch",
                message=f"Root JSON value in '{rel_path}' does not match type '{root_type}'",
                evidence={"path": rel_path, "expected_type": str(root_type)},
                visibility=spec.visibility,
            )
        if isinstance(doc_or_err, Mapping):
            required = schema.get("required", ())
            missing = [str(k) for k in required if str(k) not in doc_or_err]
            if missing:
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="missing_required_keys",
                    message=f"Missing required keys in '{rel_path}': {', '.join(missing[:5])}",
                    evidence={"path": rel_path, "missing_keys": missing[:20]},
                    visibility=spec.visibility,
                )
            properties = schema.get("properties", {})
            for prop_name, prop_spec in sorted(properties.items()):
                if prop_name in doc_or_err and prop_spec.get("type") is not None:
                    expected_t = str(prop_spec["type"])
                    if not _matches_json_type(doc_or_err[prop_name], expected_t):
                        return Finding(
                            check_id=spec.id,
                            kind=self.kind,
                            status="fail",
                            code="property_type_mismatch",
                            message=(
                                f"Property '{prop_name}' in '{rel_path}' is not of type "
                                f"'{expected_t}'"
                            ),
                            evidence={
                                "path": rel_path,
                                "property": prop_name,
                                "expected_type": expected_t,
                            },
                            visibility=spec.visibility,
                        )
            if schema.get("additional_properties") is False:
                allowed_keys = set(properties.keys()) | set(required)
                extra = sorted(str(k) for k in doc_or_err if str(k) not in allowed_keys)
                if extra:
                    return Finding(
                        check_id=spec.id,
                        kind=self.kind,
                        status="fail",
                        code="unexpected_keys",
                        message=f"Unexpected keys in '{rel_path}': {', '.join(extra[:5])}",
                        evidence={"path": rel_path, "unexpected_keys": extra[:20]},
                        visibility=spec.visibility,
                    )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="schema_valid",
            message=f"JSON file '{rel_path}' satisfies schema",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )


JSON_CHECKS = (
    JsonValidCheck(),
    JsonHasKeyCheck(),
    JsonNonEmptyStringCheck(),
    JsonArrayLengthCheck(),
    JsonValueEqualsCheck(),
    JsonNumericRangeCheck(),
    JsonSchemaSubsetCheck(),
)

__all__ = [
    "JSON_CHECKS",
    "JsonArrayLengthCheck",
    "JsonHasKeyCheck",
    "JsonNonEmptyStringCheck",
    "JsonNumericRangeCheck",
    "JsonSchemaSubsetCheck",
    "JsonValidCheck",
    "JsonValueEqualsCheck",
]
