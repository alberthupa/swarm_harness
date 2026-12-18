"""Pure run-level fact check handlers (`run.*` and `count.min`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.verifier.checks._helpers import require_int, require_nonempty_str
from swarmh.verifier.model import CheckScope, CheckSpec, Finding, RunFacts
from swarmh.verifier.ports import Subject

_RUN_COUNT_FIELDS = frozenset({"publishers", "candidates", "hypotheses", "claims", "active_agents"})


def _lookup_count_field(facts: RunFacts, field_name: str) -> int | None:
    if field_name == "publishers":
        return facts.publishers
    if field_name == "candidates":
        return facts.candidates
    if field_name == "hypotheses":
        return facts.hypotheses
    if field_name == "claims":
        return facts.claims
    if field_name == "active_agents":
        return facts.active_agents
    extra_val = facts.extra.get(field_name)
    if isinstance(extra_val, int) and not isinstance(extra_val, bool):
        return extra_val
    return None


def _eval_min_count(
    subject: Subject,
    spec: CheckSpec,
    *,
    field_name: str,
    minimum: int,
    label: str,
) -> Finding:
    if subject.run_facts is None:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="error",
            code="missing_run_facts",
            message="Run facts were not provided for run-level check",
            visibility=spec.visibility,
        )
    actual = _lookup_count_field(subject.run_facts, field_name)
    if actual is None:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="missing_run_fact",
            message=f"Run fact '{field_name}' is unavailable",
            evidence={"field": field_name, "min": minimum},
            visibility=spec.visibility,
        )
    if actual < minimum:
        return Finding(
            check_id=spec.id,
            kind=spec.kind,
            status="fail",
            code="count_below_min",
            message=f"{actual} {label}, minimum {minimum} not met",
            evidence={"field": field_name, "actual": actual, "min": minimum},
            visibility=spec.visibility,
        )
    return Finding(
        check_id=spec.id,
        kind=spec.kind,
        status="pass",
        code="count_min_met",
        message=f"{actual} {label}, minimum {minimum} met",
        evidence={"field": field_name, "actual": actual, "min": minimum},
        visibility=spec.visibility,
    )


class _NamedMinCountCheck:
    version: str = "1.0.0"
    scope: CheckScope = "run"

    def __init__(self, *, kind: str, field_name: str, label: str) -> None:
        self._kind = kind
        self._field_name = field_name
        self._label = label

    @property
    def kind(self) -> str:
        return self._kind

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"min": require_int(params, "min", min_value=0)}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        return _eval_min_count(
            subject,
            spec,
            field_name=self._field_name,
            minimum=int(spec.params["min"]),
            label=self._label,
        )


class CountMinCheck:
    """Generic run-fact minimum check (`count.min`) supporting named count fields."""

    kind: str = "count.min"
    version: str = "1.0.0"
    scope: CheckScope = "run"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        field_name = require_nonempty_str(params, "field").strip()
        if field_name not in _RUN_COUNT_FIELDS and not field_name.replace("_", "").isalnum():
            msg = f"Invalid run fact field name: {field_name!r}"
            raise ValueError(msg)
        return {
            "field": field_name,
            "min": require_int(params, "min", min_value=0),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        field_name = str(spec.params["field"])
        return _eval_min_count(
            subject,
            spec,
            field_name=field_name,
            minimum=int(spec.params["min"]),
            label=field_name.replace("_", " "),
        )


RUN_CHECKS = (
    _NamedMinCountCheck(
        kind="run.min_publishers",
        field_name="publishers",
        label="distinct publishers",
    ),
    _NamedMinCountCheck(
        kind="run.min_candidates",
        field_name="candidates",
        label="published candidates",
    ),
    _NamedMinCountCheck(
        kind="run.min_hypotheses",
        field_name="hypotheses",
        label="hypotheses",
    ),
    _NamedMinCountCheck(
        kind="run.min_active_agents",
        field_name="active_agents",
        label="active agents",
    ),
    CountMinCheck(),
)

__all__ = ["RUN_CHECKS", "CountMinCheck"]
