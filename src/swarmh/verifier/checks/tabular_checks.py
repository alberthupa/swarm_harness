"""Pure tabular / CSV check handlers (`csv.*`)."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.checks._helpers import (
    MAX_EVIDENCE_ITEMS,
    optional_finite_float,
    optional_int,
    read_snapshot_text,
    require_nonempty_str,
    require_rel_path,
)
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject


def _parse_csv(
    subject: Subject,
    spec: CheckSpec,
    rel_path: str,
    *,
    delimiter: str = ",",
) -> tuple[list[str], list[list[str]]] | Finding:
    text_or_err = read_snapshot_text(subject, spec, rel_path)
    if isinstance(text_or_err, Finding):
        return text_or_err
    reader = csv.reader(io.StringIO(text_or_err), delimiter=delimiter)
    rows = list(reader)
    if not rows:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="empty_csv",
            message=f"CSV file '{rel_path}' is empty",
            evidence={"path": rel_path},
            visibility=spec.visibility,
        )
    return rows[0], rows[1:]


def _delimiter_param(params: Mapping[str, Any]) -> str:
    raw = params.get("delimiter", ",")
    if not isinstance(raw, str) or len(raw) != 1:
        msg = "CSV parameter 'delimiter' must be a single character"
        raise ValueError(msg)
    return raw


class CsvHeadersCheck:
    kind: str = "csv.headers"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        rel_path = require_rel_path(params)
        raw_headers = params.get("headers")
        if (
            not isinstance(raw_headers, (list, tuple))
            or not raw_headers
            or not all(isinstance(h, str) and h.strip() for h in raw_headers)
        ):
            msg = "csv.headers requires a non-empty list of column header strings"
            raise ValueError(msg)
        return {
            "path": rel_path,
            "headers": [str(h) for h in raw_headers],
            "exact": bool(params.get("exact", True)),
            "delimiter": _delimiter_param(params),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        expected = [str(h) for h in spec.params["headers"]]
        exact = bool(spec.params.get("exact", True))
        parsed = _parse_csv(
            subject, spec, rel_path, delimiter=str(spec.params.get("delimiter", ","))
        )
        if isinstance(parsed, Finding):
            return parsed
        headers, _ = parsed
        if exact:
            if headers != expected:
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="headers_mismatch",
                    message=f"CSV '{rel_path}' headers do not match expected columns",
                    evidence={
                        "path": rel_path,
                        "expected": expected[:MAX_EVIDENCE_ITEMS],
                        "actual": headers[:MAX_EVIDENCE_ITEMS],
                    },
                    visibility=spec.visibility,
                )
        else:
            missing = [h for h in expected if h not in headers]
            if missing:
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="missing_headers",
                    message=f"CSV '{rel_path}' is missing columns: {', '.join(missing[:5])}",
                    evidence={"path": rel_path, "missing": missing[:MAX_EVIDENCE_ITEMS]},
                    visibility=spec.visibility,
                )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="headers_ok",
            message=f"CSV '{rel_path}' headers match expected schema",
            evidence={"path": rel_path, "column_count": len(headers)},
            visibility=spec.visibility,
        )


class CsvRowCountCheck:
    kind: str = "csv.row_count"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {
            "path": require_rel_path(params),
            "delimiter": _delimiter_param(params),
        }
        exact = optional_int(params, "exact", min_value=0)
        min_r = optional_int(params, "min", min_value=0)
        max_r = optional_int(params, "max", min_value=0)
        if exact is None and min_r is None and max_r is None:
            msg = "csv.row_count requires at least one of 'exact', 'min', 'max'"
            raise ValueError(msg)
        if exact is not None:
            out["exact"] = exact
        if min_r is not None:
            out["min"] = min_r
        if max_r is not None:
            out["max"] = max_r
        if min_r is not None and max_r is not None and min_r > max_r:
            msg = "min cannot exceed max"
            raise ValueError(msg)
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        parsed = _parse_csv(
            subject, spec, rel_path, delimiter=str(spec.params.get("delimiter", ","))
        )
        if isinstance(parsed, Finding):
            return parsed
        _, rows = parsed
        count = len(rows)
        exact = spec.params.get("exact")
        min_r = spec.params.get("min")
        max_r = spec.params.get("max")
        if exact is not None and count != int(exact):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="row_count_mismatch",
                message=f"CSV '{rel_path}' has {count} data rows, expected {int(exact)}",
                evidence={"path": rel_path, "actual": count, "expected": int(exact)},
                visibility=spec.visibility,
            )
        if min_r is not None and count < int(min_r):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="row_count_below_min",
                message=f"CSV '{rel_path}' has {count} data rows, minimum is {int(min_r)}",
                evidence={"path": rel_path, "actual": count, "min": int(min_r)},
                visibility=spec.visibility,
            )
        if max_r is not None and count > int(max_r):
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="row_count_above_max",
                message=f"CSV '{rel_path}' has {count} data rows, maximum is {int(max_r)}",
                evidence={"path": rel_path, "actual": count, "max": int(max_r)},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="row_count_ok",
            message=f"CSV '{rel_path}' row count ({count}) satisfies constraint",
            evidence={"path": rel_path, "actual": count},
            visibility=spec.visibility,
        )


class CsvUniqueColumnCheck:
    kind: str = "csv.unique_column"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {
            "path": require_rel_path(params),
            "column": require_nonempty_str(params, "column"),
            "delimiter": _delimiter_param(params),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        column = str(spec.params["column"])
        parsed = _parse_csv(
            subject, spec, rel_path, delimiter=str(spec.params.get("delimiter", ","))
        )
        if isinstance(parsed, Finding):
            return parsed
        headers, rows = parsed
        if column not in headers:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_column",
                message=f"CSV '{rel_path}' has no column '{column}'",
                evidence={"path": rel_path, "column": column},
                visibility=spec.visibility,
            )
        col_idx = headers.index(column)
        seen: set[str] = set()
        duplicate_rows: list[int] = []
        for row_num, row in enumerate(rows, start=2):
            val = row[col_idx] if col_idx < len(row) else ""
            if val in seen:
                if len(duplicate_rows) < MAX_EVIDENCE_ITEMS:
                    duplicate_rows.append(row_num)
            else:
                seen.add(val)
        if duplicate_rows:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="duplicate_values",
                message=f"Column '{column}' in '{rel_path}' contains duplicate values",
                evidence={
                    "path": rel_path,
                    "column": column,
                    "duplicate_rows": duplicate_rows,
                },
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="column_unique",
            message=f"Column '{column}' in '{rel_path}' has unique values across {len(rows)} rows",
            evidence={"path": rel_path, "column": column, "row_count": len(rows)},
            visibility=spec.visibility,
        )


class CsvNoNullsCheck:
    """Ensure selected (or all) columns in a CSV contain no empty/NaN/null values."""

    kind: str = "csv.no_nulls"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {
            "path": require_rel_path(params),
            "delimiter": _delimiter_param(params),
        }
        raw_cols = params.get("columns")
        if raw_cols is not None:
            if not isinstance(raw_cols, (list, tuple)) or not all(
                isinstance(c, str) and c.strip() for c in raw_cols
            ):
                msg = "csv.no_nulls parameter 'columns' must be a list of column names"
                raise ValueError(msg)
            out["columns"] = [str(c) for c in raw_cols]
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        parsed = _parse_csv(
            subject, spec, rel_path, delimiter=str(spec.params.get("delimiter", ","))
        )
        if isinstance(parsed, Finding):
            return parsed
        headers, rows = parsed
        target_cols = (
            [str(c) for c in spec.params["columns"]] if "columns" in spec.params else list(headers)
        )
        missing = [c for c in target_cols if c not in headers]
        if missing:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_column",
                message=f"CSV '{rel_path}' missing columns: {', '.join(missing[:5])}",
                evidence={"path": rel_path, "missing_columns": missing[:MAX_EVIDENCE_ITEMS]},
                visibility=spec.visibility,
            )
        col_indices = [(c, headers.index(c)) for c in target_cols]
        null_tokens = frozenset({"", "na", "nan", "null", "none", "inf", "-inf"})
        bad_cells: list[dict[str, Any]] = []
        for row_num, row in enumerate(rows, start=2):
            for col_name, idx in col_indices:
                val = row[idx].strip() if idx < len(row) else ""
                if val.lower() in null_tokens and len(bad_cells) < MAX_EVIDENCE_ITEMS:
                    bad_cells.append({"row": row_num, "column": col_name})
        if bad_cells:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="null_values_found",
                message=f"CSV '{rel_path}' contains missing/null values",
                evidence={"path": rel_path, "null_cells": bad_cells},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="no_nulls",
            message=f"CSV '{rel_path}' has no null/NaN values in checked columns",
            evidence={"path": rel_path, "row_count": len(rows)},
            visibility=spec.visibility,
        )


class CsvNumericRangeCheck:
    """Validate that all values in a CSV column are finite numbers within optional [min, max]."""

    kind: str = "csv.numeric_range"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        out: dict[str, Any] = {
            "path": require_rel_path(params),
            "column": require_nonempty_str(params, "column"),
            "delimiter": _delimiter_param(params),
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
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        column = str(spec.params["column"])
        parsed = _parse_csv(
            subject, spec, rel_path, delimiter=str(spec.params.get("delimiter", ","))
        )
        if isinstance(parsed, Finding):
            return parsed
        headers, rows = parsed
        if column not in headers:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_column",
                message=f"CSV '{rel_path}' has no column '{column}'",
                evidence={"path": rel_path, "column": column},
                visibility=spec.visibility,
            )
        col_idx = headers.index(column)
        min_v = spec.params.get("min")
        max_v = spec.params.get("max")
        invalid_rows: list[dict[str, Any]] = []
        for row_num, row in enumerate(rows, start=2):
            raw_cell = row[col_idx].strip() if col_idx < len(row) else ""
            try:
                num = float(raw_cell)
            except ValueError:
                if len(invalid_rows) < MAX_EVIDENCE_ITEMS:
                    invalid_rows.append({"row": row_num, "reason": "not_numeric"})
                continue
            if not math.isfinite(num):
                if len(invalid_rows) < MAX_EVIDENCE_ITEMS:
                    invalid_rows.append({"row": row_num, "reason": "non_finite"})
                continue
            if min_v is not None and num < float(min_v):
                if len(invalid_rows) < MAX_EVIDENCE_ITEMS:
                    invalid_rows.append({"row": row_num, "value": num, "reason": "below_min"})
            elif (
                max_v is not None and num > float(max_v) and len(invalid_rows) < MAX_EVIDENCE_ITEMS
            ):
                invalid_rows.append({"row": row_num, "value": num, "reason": "above_max"})
        if invalid_rows:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="numeric_range_violation",
                message=f"Column '{column}' in '{rel_path}' has out-of-range or non-numeric values",
                evidence={"path": rel_path, "column": column, "violations": invalid_rows},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="numeric_range_ok",
            message=f"Column '{column}' in '{rel_path}' is finite and within bounds",
            evidence={"path": rel_path, "column": column, "row_count": len(rows)},
            visibility=spec.visibility,
        )


TABULAR_CHECKS = (
    CsvHeadersCheck(),
    CsvRowCountCheck(),
    CsvUniqueColumnCheck(),
    CsvNoNullsCheck(),
    CsvNumericRangeCheck(),
)

__all__ = [
    "TABULAR_CHECKS",
    "CsvHeadersCheck",
    "CsvNoNullsCheck",
    "CsvNumericRangeCheck",
    "CsvRowCountCheck",
    "CsvUniqueColumnCheck",
]
