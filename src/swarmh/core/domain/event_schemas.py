"""Event schema definitions and backward-compatibility checker (M1-T5, arch §13.1, §16.2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.errors import EventSchemaCompatibilityError

EVENT_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class EventFieldSpec:
    """Typed specification for one field in a versioned event payload or envelope."""

    name: str
    type: str
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "required": self.required}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EventFieldSpec:
        return cls(
            name=str(data["name"]),
            type=str(data["type"]),
            required=bool(data.get("required", True)),
        )


@dataclass(frozen=True, slots=True)
class EventSchemaSpec:
    """Versioned schema contract for a single domain event type."""

    event_type: str
    schema_version: int
    fields: tuple[EventFieldSpec, ...]

    def field_map(self) -> Mapping[str, EventFieldSpec]:
        return MappingProxyType({f.name: f for f in self.fields})

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "schema_version": self.schema_version,
            "fields": [f.to_dict() for f in self.fields],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EventSchemaSpec:
        return cls(
            event_type=str(data["event_type"]),
            schema_version=int(data["schema_version"]),
            fields=tuple(EventFieldSpec.from_dict(f) for f in data.get("fields", ())),
        )


def check_schema_compatibility(
    previous: Mapping[str, EventSchemaSpec],
    current: Mapping[str, EventSchemaSpec],
) -> list[str]:
    """Return compatibility violations when comparing `current` against a golden `previous` set.

    Rules:
    - Removing an event type is breaking.
    - Decreasing schema_version is breaking.
    - At the same schema_version:
      - Removing an existing field is breaking.
      - Changing a field's type is breaking.
      - Making an optional field required or adding a new required field is breaking.
    - Adding a new optional field at the same schema_version is compatible.
    - Bumping schema_version (> previous.schema_version) explicitly permits schema evolution.
    """
    violations: list[str] = []
    for event_type, prev_spec in sorted(previous.items()):
        cur_spec = current.get(event_type)
        if cur_spec is None:
            violations.append(f"Event type '{event_type}' was removed without migration")
            continue

        if cur_spec.schema_version < prev_spec.schema_version:
            violations.append(
                f"Event '{event_type}' schema_version regressed from "
                f"{prev_spec.schema_version} to {cur_spec.schema_version}"
            )
            continue

        if cur_spec.schema_version > prev_spec.schema_version:
            # Explicit version bump acknowledges a schema change.
            continue

        prev_fields = prev_spec.field_map()
        cur_fields = cur_spec.field_map()

        for fname, pf in prev_fields.items():
            cf = cur_fields.get(fname)
            if cf is None:
                violations.append(
                    f"Event '{event_type}' v{prev_spec.schema_version} removed field '{fname}' "
                    "without bumping schema_version"
                )
                continue
            if cf.type != pf.type:
                violations.append(
                    f"Event '{event_type}' v{prev_spec.schema_version} changed field '{fname}' "
                    f"type from '{pf.type}' to '{cf.type}' without bumping schema_version"
                )
            if not pf.required and cf.required:
                violations.append(
                    f"Event '{event_type}' v{prev_spec.schema_version} tightened field '{fname}' "
                    "from optional to required without bumping schema_version"
                )

        for fname, cf in cur_fields.items():
            if fname not in prev_fields and cf.required:
                violations.append(
                    f"Event '{event_type}' v{prev_spec.schema_version} added required field "
                    f"'{fname}' without bumping schema_version"
                )

    return violations


def assert_schema_compatible(
    previous: Mapping[str, EventSchemaSpec],
    current: Mapping[str, EventSchemaSpec],
) -> None:
    """Raise EventSchemaCompatibilityError if `current` breaks `previous` without version bump."""
    violations = check_schema_compatibility(previous, current)
    if violations:
        raise EventSchemaCompatibilityError(tuple(violations))


CORE_EVENT_SCHEMAS: Mapping[str, EventSchemaSpec] = MappingProxyType(
    {
        "event.envelope": EventSchemaSpec(
            event_type="event.envelope",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("event_id", "string", required=True),
                EventFieldSpec("run_id", "string", required=True),
                EventFieldSpec("seq", "integer", required=True),
                EventFieldSpec("type", "string", required=True),
                EventFieldSpec("schema_version", "integer", required=True),
                EventFieldSpec("timestamp", "string", required=True),
                EventFieldSpec("actor", "object", required=True),
                EventFieldSpec("payload", "object", required=True),
                EventFieldSpec("phase_id", "string", required=False),
                EventFieldSpec("cause", "string", required=False),
            ),
        ),
        "primitive.applied": EventSchemaSpec(
            event_type="primitive.applied",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("envelope_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=True),
                EventFieldSpec("params", "object", required=True),
                EventFieldSpec("justification", "string", required=False),
            ),
        ),
        "primitive.rejected": EventSchemaSpec(
            event_type="primitive.rejected",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("envelope_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("error_code", "string", required=True),
            ),
        ),
        "primitive.pending_approval": EventSchemaSpec(
            event_type="primitive.pending_approval",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("envelope_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=True),
                EventFieldSpec("params", "object", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("code", "string", required=True),
                EventFieldSpec("mode", "string", required=False),
            ),
        ),
        "approval.granted": EventSchemaSpec(
            event_type="approval.granted",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=False),
                EventFieldSpec("note", "string", required=False),
                EventFieldSpec("auto", "boolean", required=False),
                EventFieldSpec("after_seconds", "number", required=False),
            ),
        ),
        "approval.denied": EventSchemaSpec(
            event_type="approval.denied",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=False),
                EventFieldSpec("reason", "string", required=True),
            ),
        ),
        "approval.executed": EventSchemaSpec(
            event_type="approval.executed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("command_id", "string", required=True),
                EventFieldSpec("executed_command_id", "string", required=True),
                EventFieldSpec("primitive", "string", required=True),
                EventFieldSpec("status", "string", required=True),
                EventFieldSpec("auto", "boolean", required=False),
            ),
        ),
        "approval.configured": EventSchemaSpec(
            event_type="approval.configured",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("approval_mode", "string", required=False),
                EventFieldSpec("auto_approve_after_seconds", "number", required=False),
                EventFieldSpec("permission_overrides", "object", required=False),
                EventFieldSpec("operator_denied_primitives", "array", required=False),
            ),
        ),
        "run.created": EventSchemaSpec(
            event_type="run.created",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("aim", "string", required=True),
                EventFieldSpec("approval_mode", "string", required=True),
            ),
        ),
        "topology.reconfigured": EventSchemaSpec(
            event_type="topology.reconfigured",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("graph", "string", required=True),
                EventFieldSpec("edges", "array", required=False),
                EventFieldSpec("roles", "object", required=False),
                EventFieldSpec("spec", "object", required=False),
            ),
        ),
        "interaction.switched": EventSchemaSpec(
            event_type="interaction.switched",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("protocol", "string", required=True),
                EventFieldSpec("preserve_competing", "boolean", required=False),
                EventFieldSpec("config", "object", required=False),
                EventFieldSpec("plugin_version", "string", required=False),
            ),
        ),
        "phase.exit_condition_met": EventSchemaSpec(
            event_type="phase.exit_condition_met",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("protocol", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("candidate_id", "string", required=False),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("hypothesis_ids", "array", required=False),
                EventFieldSpec("revision", "integer", required=False),
                EventFieldSpec("approvers", "array", required=False),
            ),
        ),
        "lock.updated": EventSchemaSpec(
            event_type="lock.updated",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("dimension", "string", required=True),
                EventFieldSpec("locked", "boolean", required=True),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "internal.signal.recorded": EventSchemaSpec(
            event_type="internal.signal.recorded",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("primitive", "string", required=True),
                EventFieldSpec("params", "object", required=True),
            ),
        ),
        "agent.spawned": EventSchemaSpec(
            event_type="agent.spawned",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("harness", "string", required=True),
                EventFieldSpec("model", "string", required=True),
                EventFieldSpec("role", "string", required=False),
                EventFieldSpec("effort", "string", required=False),
                EventFieldSpec("options", "object", required=False),
                EventFieldSpec("session_id", "string", required=False),
                EventFieldSpec("status", "string", required=False),
                EventFieldSpec("resolved_settings", "object", required=False),
                EventFieldSpec("capability_descriptor", "object", required=False),
                EventFieldSpec("pairing_fingerprint", "string", required=False),
                EventFieldSpec("health_check_id", "string", required=False),
                EventFieldSpec("health_verdict", "string", required=False),
            ),
        ),
        "agent.health.changed": EventSchemaSpec(
            event_type="agent.health.changed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("previous_state", "string", required=True),
                EventFieldSpec("new_state", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("detector", "string", required=False),
                EventFieldSpec("evidence", "object", required=False),
            ),
        ),
        "agent.nudged": EventSchemaSpec(
            event_type="agent.nudged",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("prompt", "string", required=True),
                EventFieldSpec("interrupt", "boolean", required=True),
            ),
        ),
        "run.recovered": EventSchemaSpec(
            event_type="run.recovered",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("epoch", "integer", required=True),
                EventFieldSpec("rebound_sessions", "object", required=True),
                EventFieldSpec("lost_agents", "array", required=True),
                EventFieldSpec("orphan_sessions", "array", required=False),
                EventFieldSpec("rearmed_timers", "array", required=True),
                EventFieldSpec("restored_plugins", "object", required=True),
                EventFieldSpec("pending_effects", "object", required=False),
            ),
        ),
        "limit.detected": EventSchemaSpec(
            event_type="limit.detected",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("limit_kind", "string", required=True),
                EventFieldSpec("detail", "string", required=True),
                EventFieldSpec("harness", "string", required=True),
                EventFieldSpec("model", "string", required=True),
                EventFieldSpec("pairing", "string", required=True),
                EventFieldSpec("occurrence", "integer", required=True),
                EventFieldSpec("retry_after_seconds", "number", required=False),
                EventFieldSpec("session_id", "string", required=False),
            ),
        ),
        "agent.restart.scheduled": EventSchemaSpec(
            event_type="agent.restart.scheduled",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("delay_seconds", "number", required=True),
                EventFieldSpec("reason", "string", required=True),
            ),
        ),
        "health.check.requested": EventSchemaSpec(
            event_type="health.check.requested",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("check_id", "string", required=True),
                EventFieldSpec("harness", "string", required=True),
                EventFieldSpec("model", "string", required=True),
                EventFieldSpec("working_dir", "string", required=False),
                EventFieldSpec("effort", "string", required=False),
                EventFieldSpec("options", "object", required=False),
                EventFieldSpec("agent_id", "string", required=False),
                EventFieldSpec("probe_timeout_seconds", "integer", required=False),
            ),
        ),
        "health.checked": EventSchemaSpec(
            event_type="health.checked",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("check_id", "string", required=True),
                EventFieldSpec("harness", "string", required=True),
                EventFieldSpec("model", "string", required=True),
                EventFieldSpec("working_dir", "string", required=False),
                EventFieldSpec("agent_id", "string", required=False),
                EventFieldSpec("verdict", "string", required=True),
                EventFieldSpec("items", "array", required=True),
                EventFieldSpec("probe", "object", required=False),
                EventFieldSpec("missing_capabilities", "array", required=False),
                EventFieldSpec("harness_version", "string", required=False),
                EventFieldSpec("cache_key", "string", required=True),
                EventFieldSpec("cached", "boolean", required=True),
                EventFieldSpec("cost_usd", "number", required=False),
            ),
        ),
        "pairing.replaced": EventSchemaSpec(
            event_type="pairing.replaced",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("harness", "string", required=True),
                EventFieldSpec("model", "string", required=True),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("options", "object", required=False),
                EventFieldSpec("resolved_settings", "object", required=False),
                EventFieldSpec("capability_descriptor", "object", required=False),
                EventFieldSpec("pairing_fingerprint", "string", required=False),
                EventFieldSpec("effort", "string", required=False),
                EventFieldSpec("continuation", "string", required=False),
            ),
        ),
        "agent.state.changed": EventSchemaSpec(
            event_type="agent.state.changed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("previous_state", "string", required=True),
                EventFieldSpec("state", "string", required=True),
                EventFieldSpec("session_id", "string", required=False),
                EventFieldSpec("summary", "string", required=False),
            ),
        ),
        "agent.blocked": EventSchemaSpec(
            event_type="agent.blocked",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("session_id", "string", required=False),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "agent.stalled": EventSchemaSpec(
            event_type="agent.stalled",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("previous_state", "string", required=False),
            ),
        ),
        "agent.exited": EventSchemaSpec(
            event_type="agent.exited",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("session_id", "string", required=False),
                EventFieldSpec("exit_code", "integer", required=False),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "agent.killed": EventSchemaSpec(
            event_type="agent.killed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("status", "string", required=False),
            ),
        ),
        "agent.restarted": EventSchemaSpec(
            event_type="agent.restarted",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("status", "string", required=False),
                EventFieldSpec("session_id", "string", required=False),
                EventFieldSpec("continuation", "string", required=False),
                EventFieldSpec("options", "object", required=False),
            ),
        ),
        "agent.directive.sent": EventSchemaSpec(
            event_type="agent.directive.sent",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("text", "string", required=True),
            ),
        ),
        "message.sent": EventSchemaSpec(
            event_type="message.sent",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("from_id", "string", required=True),
                EventFieldSpec("from_kind", "string", required=True),
                EventFieldSpec("to", "string", required=True),
                EventFieldSpec("recipients", "array", required=True),
                EventFieldSpec("body", "string", required=True),
                EventFieldSpec("channel", "string", required=False),
                EventFieldSpec("topology", "string", required=False),
                EventFieldSpec("topology_revision", "integer", required=False),
            ),
        ),
        "message.denied": EventSchemaSpec(
            event_type="message.denied",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("from_id", "string", required=True),
                EventFieldSpec("from_kind", "string", required=True),
                EventFieldSpec("to", "string", required=True),
                EventFieldSpec("operation", "string", required=True),
                EventFieldSpec("topology", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("code", "string", required=True),
            ),
        ),
        "topology.access_denied": EventSchemaSpec(
            event_type="topology.access_denied",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("actor_id", "string", required=True),
                EventFieldSpec("actor_kind", "string", required=True),
                EventFieldSpec("operation", "string", required=True),
                EventFieldSpec("topology", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("code", "string", required=True),
                EventFieldSpec("target", "string", required=False),
                EventFieldSpec("namespace", "string", required=False),
            ),
        ),
        "blackboard.posted": EventSchemaSpec(
            event_type="blackboard.posted",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("post_id", "string", required=True),
                EventFieldSpec("topic", "string", required=True),
                EventFieldSpec("body", "string", required=True),
                EventFieldSpec("tags", "array", required=False),
                EventFieldSpec("author_id", "string", required=True),
                EventFieldSpec("author_kind", "string", required=True),
            ),
        ),
        "blackboard.claimed": EventSchemaSpec(
            event_type="blackboard.claimed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("item_id", "string", required=True),
                EventFieldSpec("claimer_id", "string", required=True),
                EventFieldSpec("claimer_kind", "string", required=True),
                EventFieldSpec("note", "string", required=False),
            ),
        ),
        "hypothesis.added": EventSchemaSpec(
            event_type="hypothesis.added",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("hypothesis_id", "string", required=True),
                EventFieldSpec("statement", "string", required=True),
                EventFieldSpec("evidence", "array", required=False),
                EventFieldSpec("author_id", "string", required=True),
                EventFieldSpec("author_kind", "string", required=True),
            ),
        ),
        "hypothesis.dismissed": EventSchemaSpec(
            event_type="hypothesis.dismissed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("hypothesis_id", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("dismissed_by_id", "string", required=True),
                EventFieldSpec("dismissed_by_kind", "string", required=True),
            ),
        ),
        "hypothesis.reopened": EventSchemaSpec(
            event_type="hypothesis.reopened",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("hypothesis_id", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("reopened_by_id", "string", required=True),
                EventFieldSpec("reopened_by_kind", "string", required=True),
            ),
        ),
        "candidate.published": EventSchemaSpec(
            event_type="candidate.published",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("candidate_id", "string", required=True),
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("summary", "string", required=True),
                EventFieldSpec("author_id", "string", required=True),
                EventFieldSpec("author_kind", "string", required=True),
                EventFieldSpec("artifact_ref", "string", required=False),
                EventFieldSpec("tree_commit", "string", required=False),
                EventFieldSpec("tree_id", "string", required=False),
                EventFieldSpec("parent_candidate_ids", "array", required=False),
            ),
        ),
        "candidate.approved": EventSchemaSpec(
            event_type="candidate.approved",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("candidate_id", "string", required=True),
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("approver_id", "string", required=True),
                EventFieldSpec("approver_kind", "string", required=True),
                EventFieldSpec("note", "string", required=False),
            ),
        ),
        "candidate.objected": EventSchemaSpec(
            event_type="candidate.objected",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("candidate_id", "string", required=True),
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("objector_id", "string", required=True),
                EventFieldSpec("objector_kind", "string", required=True),
            ),
        ),
        "run.intake.started": EventSchemaSpec(
            event_type="run.intake.started",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("topology", "string", required=True),
                EventFieldSpec("intake_agents", "array", required=True),
                EventFieldSpec("hub_id", "string", required=False),
            ),
        ),
        "run.awaiting_approval": EventSchemaSpec(
            event_type="run.awaiting_approval",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("objective_revision", "integer", required=True),
                EventFieldSpec("config_revision", "integer", required=True),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "objective.proposed": EventSchemaSpec(
            event_type="objective.proposed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("statement", "string", required=True),
                EventFieldSpec("constraints", "array", required=False),
                EventFieldSpec("success_criteria", "array", required=False),
                EventFieldSpec("termination_conditions", "array", required=False),
            ),
        ),
        "objective.amended": EventSchemaSpec(
            event_type="objective.amended",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("statement", "string", required=True),
                EventFieldSpec("constraints", "array", required=False),
                EventFieldSpec("success_criteria", "array", required=False),
                EventFieldSpec("termination_conditions", "array", required=False),
            ),
        ),
        "objective.approved": EventSchemaSpec(
            event_type="objective.approved",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("approved_by", "string", required=True),
                EventFieldSpec("autonomous", "boolean", required=False),
            ),
        ),
        "config.proposed": EventSchemaSpec(
            event_type="config.proposed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("topology", "string", required=True),
                EventFieldSpec("interaction", "string", required=True),
                EventFieldSpec("decision", "string", required=True),
                EventFieldSpec("agents", "array", required=True),
                EventFieldSpec("control_policy", "string", required=False),
                EventFieldSpec("evaluators", "array", required=False),
                EventFieldSpec("interaction_config", "object", required=False),
                EventFieldSpec("decision_config", "object", required=False),
                EventFieldSpec("control_policy_config", "object", required=False),
                EventFieldSpec("rsi_adoptions", "array", required=False),
            ),
        ),
        "rsi.advice.recorded": EventSchemaSpec(
            event_type="rsi.advice.recorded",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("task_category", "string", required=True),
                EventFieldSpec("advice", "object", required=False),
                EventFieldSpec("error", "string", required=False),
            ),
        ),
        "config.amended": EventSchemaSpec(
            event_type="config.amended",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("topology", "string", required=True),
                EventFieldSpec("interaction", "string", required=True),
                EventFieldSpec("decision", "string", required=True),
                EventFieldSpec("agents", "array", required=True),
                EventFieldSpec("control_policy", "string", required=False),
                EventFieldSpec("evaluators", "array", required=False),
                EventFieldSpec("interaction_config", "object", required=False),
                EventFieldSpec("decision_config", "object", required=False),
                EventFieldSpec("control_policy_config", "object", required=False),
            ),
        ),
        "config.approved": EventSchemaSpec(
            event_type="config.approved",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("revision", "integer", required=True),
                EventFieldSpec("approved_by", "string", required=True),
                EventFieldSpec("autonomous", "boolean", required=False),
            ),
        ),
        "phase.started": EventSchemaSpec(
            event_type="phase.started",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("phase_id", "string", required=True),
                EventFieldSpec("index", "integer", required=False),
                EventFieldSpec("topology", "string", required=False),
                EventFieldSpec("interaction", "string", required=False),
                EventFieldSpec("decision", "string", required=False),
                EventFieldSpec("trigger", "string", required=False),
            ),
        ),
        "phase.ended": EventSchemaSpec(
            event_type="phase.ended",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("phase_id", "string", required=True),
                EventFieldSpec("trigger", "string", required=False),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "deadline.reached": EventSchemaSpec(
            event_type="deadline.reached",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("timer_id", "string", required=True),
                EventFieldSpec("kind", "string", required=True),
                EventFieldSpec("target_id", "string", required=False),
            ),
        ),
        "decision.switched": EventSchemaSpec(
            event_type="decision.switched",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("protocol", "string", required=True),
                EventFieldSpec("config", "object", required=False),
                EventFieldSpec("plugin_version", "string", required=False),
            ),
        ),
        "decision.requested": EventSchemaSpec(
            event_type="decision.requested",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("protocol", "string", required=True),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "decision.completed": EventSchemaSpec(
            event_type="decision.completed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("protocol", "string", required=True),
                EventFieldSpec("accepted", "boolean", required=True),
                EventFieldSpec("rationale", "string", required=True),
                EventFieldSpec("selected_candidate_id", "string", required=False),
                EventFieldSpec("preserved_candidate_ids", "array", required=False),
                EventFieldSpec("verified_by_eval_id", "string", required=False),
            ),
        ),
        "evaluation.configured": EventSchemaSpec(
            event_type="evaluation.configured",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(EventFieldSpec("evaluators", "array", required=True),),
        ),
        "evaluation.requested": EventSchemaSpec(
            event_type="evaluation.requested",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("category", "string", required=True),
                EventFieldSpec("evaluator_id", "string", required=True),
                EventFieldSpec("criteria_revision", "integer", required=True),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("candidate_revisions", "object", required=False),
                EventFieldSpec("candidate_authors", "object", required=False),
            ),
        ),
        "evaluation.denied": EventSchemaSpec(
            event_type="evaluation.denied",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("evaluator_id", "string", required=True),
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("code", "string", required=True),
                EventFieldSpec("candidate_id", "string", required=False),
            ),
        ),
        "evaluation.completed": EventSchemaSpec(
            event_type="evaluation.completed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("category", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("evaluator_id", "string", required=False),
                EventFieldSpec("evaluator_version", "string", required=False),
                EventFieldSpec("criteria_revision", "integer", required=False),
                EventFieldSpec("candidate_revisions", "object", required=False),
                EventFieldSpec("artifact", "object", required=False),
                EventFieldSpec("process", "object", required=False),
                EventFieldSpec("recommended_action", "string", required=False),
                EventFieldSpec("stale", "boolean", required=False),
                EventFieldSpec("spec_digest", "string", required=False),
                EventFieldSpec("binding_digest", "string", required=False),
                EventFieldSpec("protected_path_violations", "object", required=False),
            ),
        ),
        "evaluation.failed": EventSchemaSpec(
            event_type="evaluation.failed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("category", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("evaluator_id", "string", required=False),
                EventFieldSpec("evaluator_version", "string", required=False),
                EventFieldSpec("criteria_revision", "integer", required=False),
                EventFieldSpec("spec_digest", "string", required=False),
                EventFieldSpec("binding_digest", "string", required=False),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("error", "object", required=False),
            ),
        ),
        "evaluation.superseded": EventSchemaSpec(
            event_type="evaluation.superseded",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("category", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("evaluator_id", "string", required=False),
                EventFieldSpec("evaluator_version", "string", required=False),
                EventFieldSpec("criteria_revision", "integer", required=False),
                EventFieldSpec("spec_digest", "string", required=False),
                EventFieldSpec("binding_digest", "string", required=False),
                EventFieldSpec("reason", "string", required=False),
            ),
        ),
        "evaluation.checkpoint.requested": EventSchemaSpec(
            event_type="evaluation.checkpoint.requested",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("evaluator_id", "string", required=True),
                EventFieldSpec("criteria_revision", "integer", required=True),
                EventFieldSpec("through_seq", "integer", required=True),
                EventFieldSpec("spec_digest", "string", required=False),
                EventFieldSpec("binding_digest", "string", required=False),
                EventFieldSpec("phase", "string", required=False),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("candidate_revisions", "object", required=False),
                EventFieldSpec("candidate_authors", "object", required=False),
                EventFieldSpec("tree_id", "string", required=False),
                EventFieldSpec("run_facts", "object", required=False),
                EventFieldSpec("binding", "object", required=False),
                EventFieldSpec("coalesce_key", "string", required=False),
            ),
        ),
        "evaluation.checkpoint.completed": EventSchemaSpec(
            event_type="evaluation.checkpoint.completed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("eval_id", "string", required=True),
                EventFieldSpec("status", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("requested_at_seq", "integer", required=True),
                EventFieldSpec("through_seq", "integer", required=False),
                EventFieldSpec("evaluator_id", "string", required=False),
                EventFieldSpec("evaluator_version", "string", required=False),
                EventFieldSpec("criteria_revision", "integer", required=False),
                EventFieldSpec("spec_digest", "string", required=False),
                EventFieldSpec("binding_digest", "string", required=False),
                EventFieldSpec("candidate_revisions", "object", required=False),
                EventFieldSpec("checkpoint", "object", required=False),
                EventFieldSpec("error", "object", required=False),
                EventFieldSpec("telemetry", "object", required=False),
            ),
        ),
        "run.paused": EventSchemaSpec(
            event_type="run.paused",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(EventFieldSpec("reason", "string", required=False),),
        ),
        "run.resumed": EventSchemaSpec(
            event_type="run.resumed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(EventFieldSpec("reason", "string", required=False),),
        ),
        "run.escalated": EventSchemaSpec(
            event_type="run.escalated",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("reason", "string", required=True),
                EventFieldSpec("severity", "string", required=False),
                EventFieldSpec("options", "array", required=False),
            ),
        ),
        "run.finalizing": EventSchemaSpec(
            event_type="run.finalizing",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("outcome", "string", required=True),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("active_agents", "array", required=False),
            ),
        ),
        "run.report.written": EventSchemaSpec(
            event_type="run.report.written",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("report", "object", required=True),
                EventFieldSpec("report_blob_key", "string", required=False),
            ),
        ),
        "run.terminated": EventSchemaSpec(
            event_type="run.terminated",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("outcome", "string", required=True),
                EventFieldSpec("reason", "string", required=False),
                EventFieldSpec("selected_candidate_id", "string", required=False),
                EventFieldSpec("report_blob_key", "string", required=False),
            ),
        ),
        "run.forked": EventSchemaSpec(
            event_type="run.forked",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("child_run_id", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("purpose", "string", required=True),
                EventFieldSpec("config_overrides", "object", required=False),
                EventFieldSpec("budget_slice", "object", required=False),
                EventFieldSpec("apply", "array", required=False),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("bundle_path", "string", required=False),
            ),
        ),
        "run.fork.seeded": EventSchemaSpec(
            event_type="run.fork.seeded",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("parent_run_id", "string", required=True),
                EventFieldSpec("at_seq", "integer", required=True),
                EventFieldSpec("purpose", "string", required=True),
                EventFieldSpec("fork_event_id", "string", required=True),
                EventFieldSpec("budget_slice", "object", required=False),
                EventFieldSpec("candidate_ids", "array", required=False),
                EventFieldSpec("restored_trees", "array", required=False),
                EventFieldSpec("workspace_error", "string", required=False),
            ),
        ),
        "subrun.reported": EventSchemaSpec(
            event_type="subrun.reported",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("child_run_id", "string", required=True),
                EventFieldSpec("accepted", "boolean", required=True),
                EventFieldSpec("selected_candidate_id", "string", required=False),
                EventFieldSpec("rationale", "string", required=False),
                EventFieldSpec("protocol", "string", required=False),
            ),
        ),
        "diagnostic.raised": EventSchemaSpec(
            event_type="diagnostic.raised",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("diagnostic", "string", required=True),
                EventFieldSpec("kind", "string", required=True),
                EventFieldSpec("severity", "string", required=True),
                EventFieldSpec("evidence", "object", required=True),
                EventFieldSpec("subject", "string", required=False),
                EventFieldSpec("suggested_primitive", "object", required=False),
            ),
        ),
        "tree.operation.requested": EventSchemaSpec(
            event_type="tree.operation.requested",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("op", "string", required=True),
                EventFieldSpec("params", "object", required=True),
            ),
        ),
        "workspace.initialized": EventSchemaSpec(
            event_type="workspace.initialized",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("base_sha", "string", required=True),
                EventFieldSpec("backend", "string", required=True),
                EventFieldSpec("source", "string", required=True),
                EventFieldSpec("base_ref", "string", required=True),
                EventFieldSpec("run_dir", "string", required=True),
                EventFieldSpec("root", "object", required=True),
            ),
        ),
        "tree.created": EventSchemaSpec(
            event_type="tree.created",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree", "object", required=True),
            ),
        ),
        "tree.branched": EventSchemaSpec(
            event_type="tree.branched",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree", "object", required=True),
                EventFieldSpec("source_tree", "string", required=True),
            ),
        ),
        "tree.checked_out": EventSchemaSpec(
            event_type="tree.checked_out",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("ref", "string", required=True),
                EventFieldSpec("previous_commit", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
            ),
        ),
        "tree.committed": EventSchemaSpec(
            event_type="tree.committed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("previous_commit", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
                EventFieldSpec("changed", "boolean", required=True),
                EventFieldSpec("message", "string", required=False),
            ),
        ),
        "tree.merged": EventSchemaSpec(
            event_type="tree.merged",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("status", "string", required=True),
                EventFieldSpec("source_ref", "string", required=True),
                EventFieldSpec("source_commit", "string", required=True),
                EventFieldSpec("previous_commit", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
            ),
        ),
        "tree.merge_conflicted": EventSchemaSpec(
            event_type="tree.merge_conflicted",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("source_ref", "string", required=True),
                EventFieldSpec("source_commit", "string", required=True),
                EventFieldSpec("previous_commit", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
                EventFieldSpec("conflicts", "array", required=True),
            ),
        ),
        "tree.promoted": EventSchemaSpec(
            event_type="tree.promoted",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("target_ref", "string", required=True),
                EventFieldSpec("ref", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
            ),
        ),
        "workspace.bundled": EventSchemaSpec(
            event_type="workspace.bundled",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("path", "string", required=True),
                EventFieldSpec("heads", "object", required=True),
                EventFieldSpec("refs", "object", required=False),
            ),
        ),
        "tree.operation.failed": EventSchemaSpec(
            event_type="tree.operation.failed",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("op_id", "string", required=True),
                EventFieldSpec("op", "string", required=True),
                EventFieldSpec("error", "string", required=True),
                EventFieldSpec("code", "string", required=False),
            ),
        ),
        "workspace.assigned": EventSchemaSpec(
            event_type="workspace.assigned",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("agent_id", "string", required=True),
                EventFieldSpec("tree_id", "string", required=True),
                EventFieldSpec("view_path", "string", required=True),
                EventFieldSpec("commit", "string", required=True),
                EventFieldSpec("rebind", "string", required=True),
                EventFieldSpec("previous_tree_id", "string", required=False),
            ),
        ),
        "budget.updated": EventSchemaSpec(
            event_type="budget.updated",
            schema_version=EVENT_SCHEMA_VERSION,
            fields=(
                EventFieldSpec("max_tokens", "integer", required=False),
                EventFieldSpec("max_cost_usd", "number", required=False),
                EventFieldSpec("max_wall_seconds", "integer", required=False),
                EventFieldSpec("max_turns", "integer", required=False),
            ),
        ),
    }
)


__all__ = [
    "CORE_EVENT_SCHEMAS",
    "EVENT_SCHEMA_VERSION",
    "EventFieldSpec",
    "EventSchemaSpec",
    "assert_schema_compatible",
    "check_schema_compatibility",
]
