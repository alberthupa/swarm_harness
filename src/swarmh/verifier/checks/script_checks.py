"""Generic trusted ad-hoc script check handler (`script.run`) via injected `CommandExecutor`.

Keeps `swarmh.verifier` 100% pure and I/O-free: script execution is delegated to an optional
`CommandExecutor` injected by the adapter layer. Supports structured JSON stdout metrics,
exit-code validation, numeric thresholds (maximize or minimize), SHA-256 script pinning, and
explicit operator opt-in for network-enabled external scoring/leaderboard scripts.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.canonical import freeze_value, thaw_value
from swarmh.verifier.checks._helpers import (
    optional_finite_float,
    require_int,
    require_rel_path,
    truncate_text,
)
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALID_DIRECTIONS = frozenset({"maximize", "minimize"})


def _extract_json_from_stdout(stdout: str) -> Mapping[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    candidates = [text]
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and lines[-1] != text:
        candidates.append(lines[-1])
    for snippet in candidates:
        if not snippet.startswith("{"):
            continue
        try:
            parsed = json.loads(snippet)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            return parsed
    return None


def _extract_metrics(parsed: Mapping[str, Any] | None) -> dict[str, float]:
    if parsed is None:
        return {}
    metrics: dict[str, float] = {}
    raw_metrics = parsed.get("metrics")
    if isinstance(raw_metrics, Mapping):
        for key, val in sorted(raw_metrics.items()):
            if (
                not isinstance(val, bool)
                and isinstance(val, (int, float))
                and math.isfinite(float(val))
            ):
                metrics[str(key)] = float(val)
    top_score = parsed.get("score")
    if (
        not isinstance(top_score, bool)
        and isinstance(top_score, (int, float))
        and math.isfinite(float(top_score))
        and "score" not in metrics
    ):
        metrics["score"] = float(top_score)
    return metrics


class ScriptRunCheck:
    """Execute an operator-pinned trusted verification script via `CommandExecutor`."""

    kind: str = "script.run"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        script = require_rel_path(params, "script")
        out: dict[str, Any] = {
            "script": script,
            "expect_exit_code": require_int(
                {"expect_exit_code": params.get("expect_exit_code", 0)}, "expect_exit_code"
            ),
            "parse_json_stdout": bool(params.get("parse_json_stdout", True)),
            "allow_network": bool(params.get("allow_network", False)),
        }
        raw_args = params.get("args", ())
        if not isinstance(raw_args, (list, tuple)) or not all(isinstance(a, str) for a in raw_args):
            msg = "script.run parameter 'args' must be a list of strings"
            raise ValueError(msg)
        out["args"] = [str(a) for a in raw_args]

        raw_sha = params.get("expected_sha256")
        if raw_sha is not None:
            if not isinstance(raw_sha, str) or not _HEX_SHA256_RE.match(raw_sha.strip().lower()):
                msg = "script.run parameter 'expected_sha256' must be a 64-character hex SHA-256"
                raise ValueError(msg)
            out["expected_sha256"] = raw_sha.strip().lower()

        raw_metric_key = params.get("metric_key")
        if raw_metric_key is not None:
            if not isinstance(raw_metric_key, str) or not raw_metric_key.strip():
                msg = "script.run parameter 'metric_key' must be a non-empty string"
                raise ValueError(msg)
            out["metric_key"] = raw_metric_key.strip()

        direction = str(params.get("direction", "maximize"))
        if direction not in _VALID_DIRECTIONS:
            msg = f"script.run parameter 'direction' must be one of {sorted(_VALID_DIRECTIONS)}"
            raise ValueError(msg)
        out["direction"] = direction

        min_m = optional_finite_float(params, "min_metric")
        max_m = optional_finite_float(params, "max_metric")
        if min_m is not None:
            out["min_metric"] = min_m
        if max_m is not None:
            out["max_metric"] = max_m
        if min_m is not None and max_m is not None and min_m > max_m:
            msg = "min_metric cannot exceed max_metric"
            raise ValueError(msg)

        timeout_s = optional_finite_float(params, "timeout_seconds")
        if timeout_s is not None:
            if timeout_s <= 0:
                msg = "script.run parameter 'timeout_seconds' must be > 0"
                raise ValueError(msg)
            out["timeout_seconds"] = timeout_s

        raw_env = params.get("env")
        if raw_env is not None:
            if not isinstance(raw_env, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
            ):
                msg = "script.run parameter 'env' must be a string-to-string mapping"
                raise ValueError(msg)
            out["env"] = {str(k): str(v) for k, v in sorted(raw_env.items())}

        raw_passthrough = params.get("env_passthrough")
        if raw_passthrough is not None:
            if not isinstance(raw_passthrough, (list, tuple)) or not all(
                isinstance(k, str) and _ENV_VAR_NAME_RE.match(k) for k in raw_passthrough
            ):
                msg = (
                    "script.run parameter 'env_passthrough' must be a list of valid "
                    "environment variable names"
                )
                raise ValueError(msg)
            out["env_passthrough"] = sorted({str(k) for k in raw_passthrough})
        return out

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        executor = subject.command_executor
        script = str(spec.params["script"])
        if executor is None:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="error",
                code="executor_unavailable",
                message=f"Script check '{script}' requires an adapter CommandExecutor",
                evidence={"script": script},
                visibility=spec.visibility,
            )

        args = tuple(str(a) for a in spec.params.get("args", ()))
        env = {str(k): str(v) for k, v in dict(spec.params.get("env", {})).items()}
        profile_timeout = float(subject.limits.get("timeout_seconds", 30.0))
        req_timeout = spec.params.get("timeout_seconds")
        timeout_s = (
            min(float(req_timeout), profile_timeout) if req_timeout is not None else profile_timeout
        )
        expected_sha = (
            str(spec.params["expected_sha256"]) if "expected_sha256" in spec.params else None
        )
        allow_network = bool(spec.params.get("allow_network", False))
        env_passthrough = tuple(str(k) for k in spec.params.get("env_passthrough", ()))

        exec_kwargs: dict[str, Any] = {
            "expected_sha256": expected_sha,
            "allow_network": allow_network,
        }
        if env_passthrough:
            exec_kwargs["env_passthrough"] = env_passthrough
        res = executor.execute(script, args, env, timeout_s, **exec_kwargs)

        if res.timed_out:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="error",
                code="script_timeout",
                message=f"Script '{script}' timed out after {timeout_s}s",
                evidence={"script": script, "timeout_seconds": timeout_s},
                visibility=spec.visibility,
            )

        parsed: Mapping[str, Any] | None = res.parsed_json
        if parsed is None and bool(spec.params.get("parse_json_stdout", True)):
            parsed = _extract_json_from_stdout(res.stdout)

        metrics = _extract_metrics(parsed)
        evidence: dict[str, Any] = {
            "script": script,
            "exit_code": res.exit_code,
        }
        if res.script_digest:
            evidence["script_digest"] = res.script_digest
        if allow_network:
            evidence["allow_network"] = True
        if parsed is not None and isinstance(parsed.get("evidence"), Mapping):
            raw_ev = thaw_value(freeze_value(parsed["evidence"]))
            if isinstance(raw_ev, Mapping):
                evidence["script_evidence"] = dict(raw_ev)

        expect_code = int(spec.params.get("expect_exit_code", 0))
        if res.exit_code != expect_code:
            msg = (
                truncate_text(str(parsed["message"]))
                if parsed is not None and isinstance(parsed.get("message"), str)
                else f"Script '{script}' exited with code {res.exit_code}, expected {expect_code}"
            )
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="exit_code_mismatch",
                message=msg,
                evidence={**evidence, "expected_exit_code": expect_code},
                visibility=spec.visibility,
                metrics=metrics,
            )

        if parsed is not None and parsed.get("passed") is False:
            msg = (
                truncate_text(str(parsed["message"]))
                if isinstance(parsed.get("message"), str) and parsed["message"].strip()
                else f"Script '{script}' reported passed=false"
            )
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="script_reported_fail",
                message=msg,
                evidence=evidence,
                visibility=spec.visibility,
                metrics=metrics,
            )

        metric_key = spec.params.get("metric_key")
        min_metric = spec.params.get("min_metric")
        max_metric = spec.params.get("max_metric")
        if metric_key is not None:
            mkey = str(metric_key)
            if mkey not in metrics:
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="missing_metric",
                    message=f"Script '{script}' did not emit numeric metric '{mkey}'",
                    evidence={**evidence, "metric_key": mkey},
                    visibility=spec.visibility,
                    metrics=metrics,
                )
            mval = metrics[mkey]
            evidence["metric_key"] = mkey
            evidence["metric_value"] = mval
            if min_metric is not None and mval < float(min_metric):
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="metric_below_min",
                    message=f"Metric '{mkey}' ({mval}) is below minimum {float(min_metric)}",
                    evidence={**evidence, "min_metric": float(min_metric)},
                    visibility=spec.visibility,
                    metrics=metrics,
                )
            if max_metric is not None and mval > float(max_metric):
                return Finding(
                    check_id=spec.id,
                    kind=self.kind,
                    status="fail",
                    code="metric_above_max",
                    message=f"Metric '{mkey}' ({mval}) exceeds maximum {float(max_metric)}",
                    evidence={**evidence, "max_metric": float(max_metric)},
                    visibility=spec.visibility,
                    metrics=metrics,
                )

        default_msg = (
            truncate_text(str(parsed["message"]))
            if parsed is not None
            and isinstance(parsed.get("message"), str)
            and parsed["message"].strip()
            else f"Script '{script}' passed"
        )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="script_passed",
            message=default_msg,
            evidence=evidence,
            visibility=spec.visibility,
            metrics=metrics,
        )


SCRIPT_CHECKS = (ScriptRunCheck(),)

__all__ = ["SCRIPT_CHECKS", "ScriptRunCheck"]
