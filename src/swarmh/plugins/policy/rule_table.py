"""Pure rule-table control policy plugin (M5-T3, arch_summary.md §9, §11.3)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)
from swarmh.plugins.policy.limits import LimitLadder
from swarmh.plugins.policy.pruning import EarlyPruningPolicy
from swarmh.plugins.policy.recovery import RecoveryLadder


def _freeze_mapping(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


@dataclass(frozen=True, slots=True)
class PolicyRule:
    """Declarative `(state, evidence) -> ProposedPrimitive` rule."""

    name: str
    event_type: str
    when: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    actions: tuple[Mapping[str, Any], ...] = ()
    once: bool = False
    justification: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "when", _freeze_mapping(self.when))
        object.__setattr__(self, "actions", tuple(_freeze_mapping(a) for a in self.actions))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PolicyRule:
        raw_actions = data.get("actions", ())
        return cls(
            name=str(data["name"]),
            event_type=str(data["event_type"]),
            when=dict(data.get("when", {})),
            actions=tuple(dict(a) for a in raw_actions),
            once=bool(data.get("once", False)),
            justification=(
                str(data["justification"]) if data.get("justification") is not None else None
            ),
        )


DEFAULT_ADAPTIVE_RULES: tuple[PolicyRule, ...] = (
    PolicyRule(
        name="explore_to_peer_review",
        event_type="phase.exit_condition_met",
        when={"interaction_protocol": "independent_exploration"},
        actions=(
            {"primitive": "topology.reconfigure", "params": {"graph": "blackboard"}},
            {"primitive": "interaction.switch", "params": {"protocol": "peer_review"}},
        ),
        once=True,
        justification="Exploration exit condition met; transition to blackboard peer review",
    ),
    PolicyRule(
        name="deliberation_to_peer_review",
        event_type="phase.exit_condition_met",
        when={"interaction_protocol": "deliberation"},
        actions=(
            {"primitive": "topology.reconfigure", "params": {"graph": "blackboard"}},
            {"primitive": "interaction.switch", "params": {"protocol": "peer_review"}},
        ),
        once=True,
        justification="Deliberation exit condition met; transition to blackboard peer review",
    ),
    PolicyRule(
        name="peer_review_to_evaluate",
        event_type="phase.exit_condition_met",
        when={"interaction_protocol": "peer_review"},
        actions=({"primitive": "evaluation.request", "params": {"category": "artifact"}},),
        once=True,
        justification="Peer review exit condition met; request independent artifact evaluation",
    ),
    PolicyRule(
        name="artifact_eval_to_decision",
        event_type="evaluation.completed",
        when={"payload_equals": {"category": "artifact"}},
        actions=({"primitive": "decision.request", "params": {"reason": "evaluation_completed"}},),
        once=False,
        justification="Independent artifact evaluation completed; run decision protocol",
    ),
    PolicyRule(
        name="accepted_decision_to_terminate",
        event_type="decision.completed",
        when={"decision_accepted": True},
        actions=(
            {
                "primitive": "run.terminate",
                "params": {
                    "outcome": "accepted",
                    "selected_candidate_id": "$selected_candidate_id",
                    "reason": "Decision protocol accepted verified candidate",
                },
            },
        ),
        once=True,
        justification="Decision protocol accepted a candidate; terminate run cleanly",
    ),
)


# Opt-in adaptive triggers for process diagnostics (M9-T4, arch §12.3): adopt the primitive the
# diagnostic suggests (`$suggested_primitive`). Not in the defaults: a run enables them by adding
# these rules to its rule_table config, and the authority guard still gates what they propose.
DIAGNOSTIC_ADAPTIVE_RULES: tuple[PolicyRule, ...] = tuple(
    PolicyRule(
        name=f"diagnostic_{kind}",
        event_type="diagnostic.raised",
        when={"payload_equals": {"diagnostic": kind}},
        actions=({"primitive": "$suggested_primitive"},),
        justification=f"Process diagnostic '{kind}' raised; apply its adaptive trigger",
    )
    for kind in (
        "premature_convergence",
        "minority_neglect",
        "stagnation",
        "excessive_communication",
    )
)

# Events emitted by checkpoints themselves: hard rule — these MUST NEVER trigger another checkpoint.
CHECKPOINT_EVENT_TYPES: frozenset[str] = frozenset(
    {"evaluation.checkpoint.requested", "evaluation.checkpoint.completed"}
)
CHECKPOINT_TRIGGER_EVENTS: frozenset[str] = frozenset(
    {"candidate.published", "candidate.approved", "tree.merged", "deadline.reached"}
)
_INTERNAL_DEADLINE_KINDS: frozenset[str] = frozenset(
    {"health_watch", "limit_retry", "approval_timeout", "budget_wall_clock"}
)


@dataclass(frozen=True, slots=True)
class CheckpointTriggerConfig:
    """Opt-in automatic checkpoint trigger settings for `RuleTableControlPolicy`."""

    enabled: bool = False
    events: tuple[str, ...] = ("candidate.published", "tree.merged", "deadline.reached")
    debounce_seconds: float = 0.0
    debounce_seqs: int = 0
    skip_unchanged: bool = True
    require_peer_approval: bool = False
    evaluator_id: str | None = None
    reason_prefix: str = "auto_checkpoint"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> CheckpointTriggerConfig:
        if not isinstance(raw, Mapping):
            return cls()
        enabled = bool(raw.get("enabled", False))
        raw_events = raw.get("events")
        if isinstance(raw_events, (list, tuple)) and raw_events:
            events = tuple(
                str(e)
                for e in raw_events
                if str(e) in CHECKPOINT_TRIGGER_EVENTS and str(e) not in CHECKPOINT_EVENT_TYPES
            )
        else:
            events = ("candidate.published", "tree.merged", "deadline.reached")
        debounce_s = max(0.0, float(raw.get("debounce_seconds", 0.0)))
        debounce_seqs = max(0, int(raw.get("debounce_seqs", 0)))
        skip_unchanged = bool(raw.get("skip_unchanged", True))
        require_peer_approval = bool(raw.get("require_peer_approval", False))
        raw_eid = raw.get("evaluator_id")
        evaluator_id = (
            str(raw_eid).strip() if isinstance(raw_eid, str) and raw_eid.strip() else None
        )
        reason_prefix = (
            str(raw.get("reason_prefix", "auto_checkpoint")).strip() or "auto_checkpoint"
        )
        return cls(
            enabled=enabled,
            events=events,
            debounce_seconds=debounce_s,
            debounce_seqs=debounce_seqs,
            skip_unchanged=skip_unchanged,
            require_peer_approval=require_peer_approval,
            evaluator_id=evaluator_id,
            reason_prefix=reason_prefix,
        )


def _find_checkpoint_evaluator(
    state: Mapping[str, Any],
    preferred_id: str | None,
) -> Mapping[str, Any] | None:
    evaluators = state.get("evaluators")
    if not isinstance(evaluators, (list, tuple)):
        return None
    for entry in evaluators:
        if not isinstance(entry, Mapping):
            continue
        usage = str(entry.get("usage", "")).strip()
        if usage not in {"checkpoints_only", "both"}:
            continue
        eid = str(entry.get("evaluator_id", "")).strip()
        if not eid:
            continue
        if preferred_id is not None and eid != preferred_id:
            continue
        return entry
    return None


def _checkpoint_state_fingerprint(
    state: Mapping[str, Any],
    eval_entry: Mapping[str, Any],
    *,
    target_candidate_id: str | None = None,
) -> tuple[Any, ...]:
    criteria_rev = int(state.get("approved_objective_revision") or 1)
    eid = str(eval_entry.get("evaluator_id", ""))
    raw_spec = eval_entry.get("spec_digest")
    if raw_spec is None and isinstance(eval_entry.get("profile"), Mapping):
        raw_spec = eval_entry["profile"].get("spec_digest")
    spec_digest = str(raw_spec or "")

    cands = state.get("candidates")
    cand_sig: list[tuple[str, int, str | None]] = []
    if isinstance(cands, Mapping):
        for cid, rec in sorted(cands.items()):
            if target_candidate_id is not None and str(cid) != target_candidate_id:
                continue
            if not isinstance(rec, Mapping):
                continue
            cur_rev = int(rec.get("current_revision", 0))
            tc = rec.get("tree_commit")
            cand_sig.append((str(cid), cur_rev, str(tc) if tc is not None else None))

    trees = state.get("workspace_trees")
    tree_sig: tuple[tuple[str, str | None], ...] = (
        tuple(
            (str(tid), str(sha) if sha is not None else None) for tid, sha in sorted(trees.items())
        )
        if isinstance(trees, Mapping)
        else ()
    )
    active_agents = state.get("active_agents")
    agent_count = len(active_agents) if isinstance(active_agents, (list, tuple)) else 0
    return (
        criteria_rev,
        eid,
        spec_digest,
        target_candidate_id,
        tuple(cand_sig),
        tree_sig,
        agent_count,
    )


def _matches_latest_checkpoint(
    state: Mapping[str, Any],
    eval_entry: Mapping[str, Any],
    event: Event,
    *,
    target_candidate_id: str | None = None,
) -> bool:
    if event.type == "tree.merged":
        return False
    latest_id = state.get("latest_checkpoint_id")
    checkpoints = state.get("checkpoints")
    if not isinstance(latest_id, str) or not isinstance(checkpoints, Mapping):
        return False
    latest = checkpoints.get(latest_id)
    if not isinstance(latest, Mapping) or latest.get("status") == "cancelled":
        return False
    criteria_rev = int(state.get("approved_objective_revision") or 1)
    if int(latest.get("criteria_revision", -1)) != criteria_rev:
        return False
    raw_spec = eval_entry.get("spec_digest")
    if raw_spec is None and isinstance(eval_entry.get("profile"), Mapping):
        raw_spec = eval_entry["profile"].get("spec_digest")
    if raw_spec is not None and str(latest.get("spec_digest", "")) != str(raw_spec):
        return False
    cands = state.get("candidates")
    cur_revs: dict[str, int] = {}
    if isinstance(cands, Mapping):
        for cid, rec in cands.items():
            if target_candidate_id is not None and str(cid) != target_candidate_id:
                continue
            if isinstance(rec, Mapping):
                cur_revs[str(cid)] = int(rec.get("current_revision", 0))
    cp_revs_raw = latest.get("candidate_revisions")
    cp_revs = (
        {str(k): int(v) for k, v in cp_revs_raw.items()} if isinstance(cp_revs_raw, Mapping) else {}
    )
    if target_candidate_id is not None:
        return (
            target_candidate_id in cur_revs
            and cp_revs.get(target_candidate_id) == cur_revs[target_candidate_id]
        )
    return cur_revs == cp_revs


def _latest_artifact_eval(state: Mapping[str, Any], event: Event) -> Mapping[str, Any] | None:
    if event.type == "evaluation.completed":
        raw_art = event.payload.get("artifact")
        if isinstance(raw_art, Mapping):
            return raw_art
    eval_results = state.get("evaluations")
    if isinstance(eval_results, Mapping) and eval_results:
        latest_id = state.get("latest_eval_id")
        if isinstance(latest_id, str):
            rec = eval_results.get(latest_id)
            if isinstance(rec, Mapping):
                art = rec.get("artifact")
                if isinstance(art, Mapping):
                    return art
    return None


def _max_composite_score(artifact: Mapping[str, Any] | None) -> float | None:
    if artifact is None:
        return None
    scores = artifact.get("scores")
    if not isinstance(scores, Mapping):
        return None
    vals: list[float] = []
    for entry in scores.values():
        if isinstance(entry, Mapping):
            raw = entry.get("composite")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                vals.append(float(raw))
        elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
            vals.append(float(entry))
    return max(vals) if vals else None


def _any_constraints_satisfied(artifact: Mapping[str, Any] | None) -> bool:
    if artifact is None:
        return False
    constraints = artifact.get("constraints_satisfied")
    if not isinstance(constraints, Mapping):
        return False
    return any(v is True for v in constraints.values())


def _rule_matches(rule: PolicyRule, state: Mapping[str, Any], event: Event) -> bool:
    if rule.event_type != "*" and rule.event_type != event.type:
        return False

    when = rule.when
    if not when:
        return True

    if "status" in when and state.get("status") != when["status"]:
        return False

    if "topology" in when and state.get("topology") != when["topology"]:
        return False

    if "decision_protocol" in when and state.get("decision_protocol") != when["decision_protocol"]:
        return False

    if "interaction_protocol" in when:
        event_proto = (
            event.payload.get("protocol")
            if event.type in {"interaction.switched", "phase.exit_condition_met"}
            else None
        )
        current_proto = event_proto or state.get("interaction_protocol")
        if current_proto != when["interaction_protocol"]:
            return False

    phases = state.get("phases", ())
    phase_count = len(phases) if isinstance(phases, (list, tuple)) else 0
    if "phase_count_eq" in when and phase_count != int(when["phase_count_eq"]):
        return False
    if "phase_count_gte" in when and phase_count < int(when["phase_count_gte"]):
        return False
    if "phase_count_lte" in when and phase_count > int(when["phase_count_lte"]):
        return False

    cands = state.get("candidates", {})
    cand_count = len(cands) if isinstance(cands, Mapping) else 0
    if "has_candidates" in when and bool(cand_count > 0) is not bool(when["has_candidates"]):
        return False
    if "min_candidates" in when and cand_count < int(when["min_candidates"]):
        return False

    artifact = _latest_artifact_eval(state, event)
    if "constraints_satisfied" in when and (
        _any_constraints_satisfied(artifact) is not bool(when["constraints_satisfied"])
    ):
        return False

    if "min_composite_score" in when:
        max_score = _max_composite_score(artifact)
        if max_score is None or max_score < float(when["min_composite_score"]):
            return False

    if "decision_accepted" in when:
        accepted_val = (
            bool(event.payload.get("accepted"))
            if event.type == "decision.completed"
            else bool(state.get("latest_decision_accepted", False))
        )
        if accepted_val is not bool(when["decision_accepted"]):
            return False

    if "recommended_action" in when:
        rec = event.payload.get("recommended_action")
        if rec != when["recommended_action"]:
            return False

    if "payload_equals" in when and isinstance(when["payload_equals"], Mapping):
        for key, expected in when["payload_equals"].items():
            if event.payload.get(key) != expected:
                return False

    if "checkpoint_metric_gte" in when and isinstance(when["checkpoint_metric_gte"], Mapping):
        cp = event.payload.get("checkpoint")
        metrics_by_cid = cp.get("metrics") if isinstance(cp, Mapping) else None
        if not isinstance(metrics_by_cid, Mapping):
            return False
        for metric_key, threshold in when["checkpoint_metric_gte"].items():
            matched = False
            for cand_metrics in metrics_by_cid.values():
                if isinstance(cand_metrics, Mapping):
                    raw_val = cand_metrics.get(metric_key)
                    if (
                        isinstance(raw_val, (int, float))
                        and not isinstance(raw_val, bool)
                        and float(raw_val) >= float(threshold)
                    ):
                        matched = True
                        break
            if not matched:
                return False

    return True


def _resolve_placeholder(
    val: Any,
    state: Mapping[str, Any],
    event: Event,
) -> tuple[bool, Any]:
    """Recursively substitute event/state `$...` placeholders in action params."""
    if val == "$selected_candidate_id":
        cand = event.payload.get("selected_candidate_id") or state.get("selected_candidate_id")
        return (True, str(cand)) if cand is not None else (False, None)
    if val == "$candidate_id":
        cand = event.payload.get("candidate_id")
        return (True, str(cand)) if cand is not None else (False, None)
    if val == "$candidate_ids":
        raw = event.payload.get("candidate_ids")
        if isinstance(raw, (list, tuple)) and raw:
            return True, [str(c) for c in raw]
        return False, None
    if val == "$task_ids":
        raw = event.payload.get("task_ids")
        if isinstance(raw, (list, tuple)) and raw:
            return True, [str(t) for t in raw]
        return False, None
    if isinstance(val, Mapping):
        nested: dict[str, Any] = {}
        for k, v in val.items():
            ok, resolved_v = _resolve_placeholder(v, state, event)
            if ok:
                nested[str(k)] = resolved_v
        return True, nested
    if isinstance(val, (list, tuple)):
        items: list[Any] = []
        for elem in val:
            ok, resolved_elem = _resolve_placeholder(elem, state, event)
            if ok:
                items.append(resolved_elem)
        return True, items
    return True, copy.deepcopy(val)


def _resolve_action_params(
    raw_params: Mapping[str, Any],
    state: Mapping[str, Any],
    event: Event,
) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for key, val in raw_params.items():
        ok, resolved_val = _resolve_placeholder(val, state, event)
        if ok:
            resolved[key] = resolved_val
    return resolved


_GENOME_TRIGGER_EVENTS: Mapping[str, tuple[str, Mapping[str, Any]]] = {
    "on_phase_exit": ("phase.exit_condition_met", {}),
    "on_stagnation": ("diagnostic.raised", {"diagnostic": "stagnation"}),
    "on_premature_convergence": ("diagnostic.raised", {"diagnostic": "premature_convergence"}),
    "on_minority_neglect": ("diagnostic.raised", {"diagnostic": "minority_neglect"}),
    "on_excessive_communication": (
        "diagnostic.raised",
        {"diagnostic": "excessive_communication"},
    ),
}


def compile_genome_transition_rules(
    transitions: Mapping[str, Any],
) -> tuple[PolicyRule, ...]:
    """Compile Layer 1 `genome_transitions` mapping into deterministic `PolicyRule`s."""
    compiled: list[PolicyRule] = []
    for state_sig, triggers in sorted(transitions.items()):
        parts = [p.strip() for p in str(state_sig).split("/")]
        if len(parts) != 3 or not isinstance(triggers, Mapping):
            continue
        src_topo, src_int, src_dec = parts
        for trigger_name, target in sorted(triggers.items()):
            if not isinstance(target, Mapping):
                continue
            trig_key = str(trigger_name).strip()
            event_info = _GENOME_TRIGGER_EVENTS.get(trig_key)
            if event_info is None:
                continue
            event_type, payload_eq = event_info
            tgt_topo = str(target.get("topology", src_topo)).strip()
            tgt_int = str(target.get("interaction", src_int)).strip()
            tgt_dec = str(target.get("decision", src_dec)).strip()
            actions: list[dict[str, Any]] = []
            if tgt_topo and tgt_topo != src_topo:
                actions.append({"primitive": "topology.reconfigure", "params": {"graph": tgt_topo}})
            if tgt_int and tgt_int != src_int:
                actions.append({"primitive": "interaction.switch", "params": {"protocol": tgt_int}})
            if tgt_dec and tgt_dec != src_dec:
                actions.append({"primitive": "decision.switch", "params": {"protocol": tgt_dec}})
            if not actions:
                continue
            when: dict[str, Any] = {
                "topology": src_topo,
                "interaction_protocol": src_int,
                "decision_protocol": src_dec,
            }
            if payload_eq:
                when["payload_equals"] = dict(payload_eq)
            compiled.append(
                PolicyRule(
                    name=f"genome:{state_sig}:{trig_key}",
                    event_type=event_type,
                    when=when,
                    actions=tuple(actions),
                    once=True,
                    justification=(
                        f"Genome Layer 1 transition ({state_sig}) on {trig_key} -> "
                        f"{tgt_topo}/{tgt_int}/{tgt_dec}"
                    ),
                )
            )
    return tuple(compiled)


def evaluate_rule_table(
    rules: Sequence[PolicyRule],
    state: Mapping[str, Any],
    event: Event,
    *,
    fired_once: set[str] | None = None,
) -> tuple[ProposedPrimitive, ...]:
    """Pure function mapping `(rules, state, event)` to proposed primitives."""
    proposals: list[ProposedPrimitive] = []
    for rule in rules:
        if rule.once and fired_once is not None and rule.name in fired_once:
            continue
        if not _rule_matches(rule, state, event):
            continue
        for action in rule.actions:
            if action.get("primitive") == "$suggested_primitive":
                suggested = event.payload.get("suggested_primitive")
                if not isinstance(suggested, Mapping) or not suggested.get("primitive"):
                    continue
                action = suggested
            elif action.get("primitive") == "$trigger_primitive":
                trig = event.payload.get("trigger_primitive")
                if not isinstance(trig, str) or not trig.strip():
                    continue
                action = {"primitive": trig.strip(), "params": action.get("params", {})}
            prim_name = str(action["primitive"])
            # Hard anti-recursion rule: checkpoint events NEVER trigger another checkpoint.
            if event.type in CHECKPOINT_EVENT_TYPES and prim_name == "evaluation.checkpoint":
                continue
            raw_params = action.get("params", {})
            params = (
                _resolve_action_params(raw_params, state, event)
                if isinstance(raw_params, Mapping)
                else {}
            )
            proposals.append(
                ProposedPrimitive(
                    primitive=Primitive(name=prim_name, params=params),
                    justification=rule.justification or f"rule:{rule.name}",
                    cause=event.event_id,
                )
            )
        if rule.once and fired_once is not None:
            fired_once.add(rule.name)
    return tuple(proposals)


class RuleTableControlPolicy:
    """Deterministic adaptive control policy driven by a declarative rule table (arch §9, §11.3)."""

    @property
    def id(self) -> str:
        return "rule_table"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.CONTROL_POLICY

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "rules": {"type": "array"},
                "recovery": {"type": "object"},
                "limits": {"type": "object"},
                "checkpoint_triggers": {"type": "object"},
            },
        }

    def __init__(self) -> None:
        self._rules_by_run: dict[RunId, tuple[PolicyRule, ...]] = {}
        self._fired_once: dict[RunId, set[str]] = {}
        self._cp_config_by_run: dict[RunId, CheckpointTriggerConfig] = {}
        self._last_cp_monotonic: dict[RunId, float] = {}
        self._last_cp_seq: dict[RunId, int] = {}
        self._last_cp_fingerprint: dict[RunId, tuple[Any, ...]] = {}
        self._recovery = RecoveryLadder()
        self._limits = LimitLadder()
        self._pruning = EarlyPruningPolicy()

    @property
    def recovery(self) -> RecoveryLadder:
        return self._recovery

    @property
    def limits(self) -> LimitLadder:
        return self._limits

    @property
    def pruning(self) -> EarlyPruningPolicy:
        return self._pruning

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._recovery.activate(ctx.run_id, config)
        self._limits.activate(ctx.run_id, config)
        self._pruning.activate(ctx.run_id, config)
        raw_transitions = config.get("genome_transitions")
        genome_rules = (
            compile_genome_transition_rules(raw_transitions)
            if isinstance(raw_transitions, Mapping)
            else ()
        )
        raw_rules = config.get("rules")
        if isinstance(raw_rules, (list, tuple)) and raw_rules:
            parsed: list[PolicyRule] = []
            for item in raw_rules:
                if isinstance(item, PolicyRule):
                    parsed.append(item)
                elif isinstance(item, Mapping):
                    parsed.append(PolicyRule.from_dict(item))
            self._rules_by_run[ctx.run_id] = (*genome_rules, *parsed)
        else:
            self._rules_by_run[ctx.run_id] = (*genome_rules, *DEFAULT_ADAPTIVE_RULES)
        self._fired_once[ctx.run_id] = set()
        raw_cp = config.get("checkpoint_triggers")
        self._cp_config_by_run[ctx.run_id] = CheckpointTriggerConfig.from_mapping(
            raw_cp if isinstance(raw_cp, Mapping) else None
        )
        self._last_cp_monotonic.pop(ctx.run_id, None)
        self._last_cp_seq.pop(ctx.run_id, None)
        self._last_cp_fingerprint.pop(ctx.run_id, None)
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        run_status = str(ctx.state.get("status", ""))
        inactive = run_status in {"paused", "terminated", "aborted"}
        if event.type == "agent.health.changed":
            return () if inactive else self._recovery.on_event(ctx, event)
        recovery_effects = (
            tuple(self._recovery.on_event(ctx, event))
            if event.type == "candidate.published" and not inactive
            else ()
        )
        limit_effects = tuple(self._limits.on_event(ctx, event))
        if self._limits.handles(event):
            return limit_effects
        policy_effects = tuple(self._on_policy_event(ctx, event))
        pruning_effects = () if inactive else self._pruning.on_event(ctx, event)
        cp_effects = () if inactive else self._maybe_checkpoint_trigger(ctx, event)
        return (*recovery_effects, *limit_effects, *policy_effects, *pruning_effects, *cp_effects)

    def _on_policy_event(self, ctx: PluginContext, event: Event) -> Effects:
        rules = self._rules_by_run.get(ctx.run_id, DEFAULT_ADAPTIVE_RULES)
        fired = self._fired_once.setdefault(ctx.run_id, set())
        return evaluate_rule_table(rules, ctx.state, event, fired_once=fired)

    def _maybe_checkpoint_trigger(
        self,
        ctx: PluginContext,
        event: Event,
    ) -> tuple[ProposedPrimitive, ...]:
        cfg = self._cp_config_by_run.get(ctx.run_id)
        if cfg is None or not cfg.enabled:
            return ()
        if event.type in CHECKPOINT_EVENT_TYPES or event.type not in cfg.events:
            return ()
        if (
            event.type == "deadline.reached"
            and str(event.payload.get("kind", "")) in _INTERNAL_DEADLINE_KINDS
        ):
            return ()
        if str(ctx.state.get("status", "")) in {"paused", "terminated", "aborted"}:
            return ()
        eval_entry = _find_checkpoint_evaluator(ctx.state, cfg.evaluator_id)
        if eval_entry is None:
            return ()
        pending = ctx.state.get("pending_checkpoints")
        if isinstance(pending, Mapping) and len(pending) > 0:
            return ()

        target_cid: str | None = None
        if event.type == "candidate.approved":
            raw_cid = str(event.payload.get("candidate_id", "")).strip()
            cands = ctx.state.get("candidates")
            cand = cands.get(raw_cid) if isinstance(cands, Mapping) and raw_cid else None
            if not isinstance(cand, Mapping):
                return ()
            approved_rev = event.payload.get("revision")
            cur_rev = int(cand.get("current_revision", -1))
            if approved_rev is not None and int(approved_rev) != cur_rev:
                return ()
            if cfg.require_peer_approval:
                approver_id = str(event.payload.get("approver_id", "")).strip()
                author_id = str(cand.get("author_id", "")).strip()
                if not approver_id or approver_id == author_id:
                    return ()
            target_cid = raw_cid

        now = ctx.clock.monotonic()
        cur_seq = int(ctx.state.get("at_seq", event.seq))
        last_ts = self._last_cp_monotonic.get(ctx.run_id)
        if (
            cfg.debounce_seconds > 0.0
            and last_ts is not None
            and (now - last_ts) < cfg.debounce_seconds
        ):
            return ()
        last_seq = self._last_cp_seq.get(ctx.run_id)
        if (
            cfg.debounce_seqs > 0
            and last_seq is not None
            and (cur_seq - last_seq) < cfg.debounce_seqs
        ):
            return ()

        fp = _checkpoint_state_fingerprint(ctx.state, eval_entry, target_candidate_id=target_cid)
        if cfg.skip_unchanged:
            if self._last_cp_fingerprint.get(ctx.run_id) == fp:
                return ()
            if _matches_latest_checkpoint(
                ctx.state, eval_entry, event, target_candidate_id=target_cid
            ):
                return ()

        self._last_cp_monotonic[ctx.run_id] = now
        self._last_cp_seq[ctx.run_id] = cur_seq
        self._last_cp_fingerprint[ctx.run_id] = fp

        params: dict[str, Any] = {}
        if cfg.evaluator_id is not None:
            params["evaluator_id"] = cfg.evaluator_id
        elif eval_entry.get("evaluator_id"):
            params["evaluator_id"] = str(eval_entry["evaluator_id"])
        if target_cid is not None:
            params["candidate_ids"] = [target_cid]

        return (
            ProposedPrimitive(
                primitive=Primitive(name="evaluation.checkpoint", params=params),
                justification=f"{cfg.reason_prefix}:{event.type}",
                cause=event.event_id,
            ),
        )

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        fired = sorted(self._fired_once.pop(ctx.run_id, set()))
        self._recovery.deactivate(ctx.run_id)
        self._limits.deactivate(ctx.run_id)
        self._pruning.deactivate(ctx.run_id)
        self._rules_by_run.pop(ctx.run_id, None)
        self._cp_config_by_run.pop(ctx.run_id, None)
        self._last_cp_monotonic.pop(ctx.run_id, None)
        self._last_cp_seq.pop(ctx.run_id, None)
        self._last_cp_fingerprint.pop(ctx.run_id, None)
        return (Done(result={"policy": self.id, "fired_once_rules": fired}),)


__all__ = [
    "CHECKPOINT_EVENT_TYPES",
    "CHECKPOINT_TRIGGER_EVENTS",
    "DEFAULT_ADAPTIVE_RULES",
    "DIAGNOSTIC_ADAPTIVE_RULES",
    "CheckpointTriggerConfig",
    "PolicyRule",
    "RuleTableControlPolicy",
    "compile_genome_transition_rules",
    "evaluate_rule_table",
]
