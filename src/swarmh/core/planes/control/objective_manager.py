"""Control-plane ObjectiveManager and D6 intake coordinator (M5-T1, arch §7, §7.1, §11.1)."""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from swarmh.core.domain import (
    ADVICE_DEFAULT,
    ADVICE_MODES,
    TERMINAL_RUN_STATES,
    Actor,
    ActorKind,
    AdviceRequest,
    ApprovalMode,
    CommandId,
    CommandReply,
    CommandStatus,
    ConfigRevision,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    IntakeAdvice,
    IntakeAdvisorPort,
    IntakeConfig,
    ObjectiveRevision,
    PhaseId,
    PrimitiveMode,
    RunId,
    RunLifecycleState,
    parse_run_state,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    internal_command_ids,
)

_PRE_RUNNING_STATES: frozenset[RunLifecycleState] = frozenset(
    {
        RunLifecycleState.DRAFT,
        RunLifecycleState.INTAKE,
        RunLifecycleState.AWAITING_APPROVAL,
    }
)

RSI_ADVISOR_PRINCIPAL = Actor(kind=ActorKind.SERVICE, id="rsi_advisor")


def _metadata_flag(metadata: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = metadata.get(key, default)
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(raw)


def _validate_adoptions(raw: Any, advice: Mapping[str, Any] | None) -> tuple[list[Any], str | None]:
    """Check `config.propose(rsi_adoptions=...)` against the run's recorded advice (M10-T3).

    An adoption must name an item the advisor actually offered to *this* run, so the ledger
    can tell runs that reused a prior/lesson from runs that did not. `as: default` is allowed
    only for items offered in default mode (bench-promoted ones).
    """
    if not isinstance(raw, list):
        return [], "'rsi_adoptions' must be an array of objects"
    if advice is None:
        return [], "no intake advice was recorded for this run; nothing can be adopted"
    parsed = IntakeAdvice.from_dict(advice)
    out: list[Any] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return [], "each rsi_adoptions item must be an object"
        kind = str(item.get("kind", ""))
        ref_id = str(item.get("ref_id", ""))
        mode = str(item.get("as", "proposal"))
        offered = parsed.item(kind, ref_id)
        if offered is None:
            return [], f"{kind} '{ref_id}' was not offered in this run's intake advice"
        if mode not in ADVICE_MODES:
            return [], f"adoption mode must be one of {sorted(ADVICE_MODES)}, got '{mode}'"
        if mode == ADVICE_DEFAULT and offered.mode != ADVICE_DEFAULT:
            return [], f"{kind} '{ref_id}' was offered as a proposal, not as a default"
        out.append({"kind": kind, "ref_id": ref_id, "as": mode})
    return out, None


# Optional per-dimension plugin configs carried by a ConfigRevision (M6-T1).
_PLUGIN_CONFIG_KEYS: tuple[str, ...] = (
    "topology_config",
    "interaction_config",
    "decision_config",
    "control_policy_config",
)


def _switch_params(protocol: str, config: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {"protocol": protocol}
    if config:
        params["config"] = copy.deepcopy(dict(config))
    return params


def _reject(ctx: CommandContext, *, reason: str, error_code: str) -> HandlerOutput:
    return HandlerOutput(
        events=(
            EmittedEvent(
                event_type="primitive.rejected",
                payload={
                    "command_id": str(ctx.envelope.command_id),
                    "envelope_id": str(ctx.envelope.envelope_id),
                    "primitive": ctx.envelope.primitive,
                    "reason": reason,
                    "error_code": error_code,
                },
            ),
        ),
        status=CommandStatus.REJECTED,
        reason=reason,
        error_code=error_code,
    )


def _validate_agents_list(raw_agents: Any) -> str | None:
    if not isinstance(raw_agents, list) or not raw_agents:
        return "Config 'agents' must be a non-empty list of agent specifications"
    seen: set[str] = set()
    for idx, item in enumerate(raw_agents):
        if not isinstance(item, Mapping):
            return f"Config 'agents[{idx}]' must be an object"
        for req_key in ("agent_id", "harness", "model"):
            val = item.get(req_key)
            if not isinstance(val, str) or not val.strip():
                return f"Config 'agents[{idx}].{req_key}' must be a non-empty string"
        aid = str(item["agent_id"])
        if aid in seen:
            return f"Duplicate agent_id '{aid}' in config.agents"
        seen.add(aid)
    return None


_SPAWNABLE: frozenset[str] = frozenset({"healthy", "degraded"})
# Preflight checks are a control-plane action, not the proposing agent's (health.check denies
# swarm agents by design).
_PREFLIGHT_ACTOR = Actor(kind=ActorKind.POLICY, id="preflight_gate")


def _pairings(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Primary pairing followed by the spec's declared `fallbacks` (ADR 0010 §5)."""
    primary: dict[str, Any] = {"harness": str(spec["harness"]), "model": str(spec["model"])}
    if spec.get("effort") is not None:
        primary["effort"] = str(spec["effort"])
    out = [primary]
    raw = spec.get("fallbacks")
    if isinstance(raw, (list, tuple)):
        for fb in raw:
            if isinstance(fb, Mapping) and fb.get("harness") and fb.get("model"):
                entry: dict[str, Any] = {"harness": str(fb["harness"]), "model": str(fb["model"])}
                if fb.get("effort") is not None:
                    entry["effort"] = str(fb["effort"])
                out.append(entry)
    return out


@dataclass
class _AgentGate:
    spec: dict[str, Any]
    candidates: list[dict[str, Any]]
    index: int = 0
    status: str = "pending"  # pending | resolved | failed
    verdicts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _PreflightGate:
    cfg: ConfigRevision
    actor: Actor
    cause: EventId | None
    agents: dict[str, _AgentGate]
    finished: bool = False

    def all_decided(self) -> bool:
        return all(ag.status != "pending" for ag in self.agents.values())


class ObjectiveManager:
    """Manages versioned objectives, swarm configurations, and D6 intake exclusively via bus.

    Invariants (arch_summary.md §3.2, §7, §7.1, §11.1):
    - Holds zero authoritative state; all state is derived from `RunProjectionSet`.
    - All lifecycle transitions emit explicit auditable events through `CommandBus`.
    - Supports both human-gated (`supervised` / `manual`) and `autonomous` intake approval.
    """

    def __init__(
        self,
        bus: CommandBus,
        *,
        scheduler: KernelScheduler | None = None,
        auto_apply_approved_config: bool = False,
        preflight: bool = False,
        advisor: IntakeAdvisorPort | None = None,
    ) -> None:
        self._bus = bus
        self._advisor = advisor
        self._preflight = preflight
        self._gates: dict[RunId, _PreflightGate] = {}
        self._scheduler = scheduler
        self._auto_apply_approved_config = auto_apply_approved_config
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}
        self._applied_config_revisions: set[tuple[RunId, int]] = set()

        self._bus.register_handler("run.create", self._handle_run_create)
        self._bus.register_handler("objective.propose", self._handle_objective_propose)
        self._bus.register_handler("objective.amend", self._handle_objective_amend)
        self._bus.register_handler("objective.approve", self._handle_objective_approve)
        self._bus.register_handler("objective.show", self._handle_objective_show)
        self._bus.register_handler("config.propose", self._handle_config_propose)
        self._bus.register_handler("config.amend", self._handle_config_amend)
        self._bus.register_handler("config.approve", self._handle_config_approve)
        self._bus.register_handler("config.show", self._handle_config_show)
        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(
                self._on_committed_event,
                event_types=(
                    "run.created",
                    "phase.started",
                    "health.checked",
                    "workspace.initialized",
                ),
            )
        else:
            self._unsubscribe = self._bus.subscribe(self._on_committed_event)

    def close(self) -> None:
        """Detach post-commit subscription."""
        self._unsubscribe()

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _projections(self, ctx: CommandContext) -> Any:
        return (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )

    def _handle_run_create(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state is not RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Run '{ctx.envelope.run_id}' already exists (status={current_state.value})",
                error_code="run_already_exists",
            )

        approval_mode = str(ctx.envelope.params.get("approval_mode", ApprovalMode.SUPERVISED.value))
        payload: dict[str, Any] = {
            "aim": str(ctx.envelope.params["aim"]),
            "approval_mode": approval_mode,
        }
        if "working_dir" in ctx.envelope.params:
            payload["working_dir"] = str(ctx.envelope.params["working_dir"])
        if "budget" in ctx.envelope.params:
            payload["budget"] = copy.deepcopy(dict(ctx.envelope.params["budget"]))
        if "metadata" in ctx.envelope.params:
            payload["metadata"] = copy.deepcopy(dict(ctx.envelope.params["metadata"]))

        return HandlerOutput(
            events=(EmittedEvent(event_type="run.created", payload=payload),),
            result={
                "run_id": str(ctx.envelope.run_id),
                "status": RunLifecycleState.DRAFT.value,
                "aim": payload["aim"],
                "approval_mode": approval_mode,
            },
        )

    def _handle_objective_propose(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state is RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Run '{ctx.envelope.run_id}' has not been created yet",
                error_code="run_not_created",
            )
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot propose objective for run in state '{current_state.value}'",
                error_code="run_not_active",
            )

        params = ctx.envelope.params
        next_rev = len(proj.control.objectives) + 1
        payload: dict[str, Any] = {
            "revision": next_rev,
            "statement": str(params["statement"]),
            "constraints": [str(c) for c in params.get("constraints", ())],
            "success_criteria": [str(s) for s in params.get("success_criteria", ())],
            "termination_conditions": [str(t) for t in params.get("termination_conditions", ())],
        }
        events: list[EmittedEvent] = [
            EmittedEvent(event_type="objective.proposed", payload=payload)
        ]

        latest_cfg: ConfigRevision | None = proj.control.latest_config
        if latest_cfg is not None and current_state in _PRE_RUNNING_STATES:
            dim_locked = ctx.envelope.actor.kind is not ActorKind.USER and bool(
                {"objective", "config"} & set(proj.run_state.locks)
            )
            if proj.run_state.approval_mode is ApprovalMode.AUTONOMOUS and not dim_locked:
                events.append(
                    EmittedEvent(
                        event_type="objective.approved",
                        payload={
                            "revision": next_rev,
                            "approved_by": ctx.envelope.actor.id,
                            "autonomous": True,
                        },
                    )
                )
                if proj.control.approved_config_revision != latest_cfg.revision:
                    events.append(
                        EmittedEvent(
                            event_type="config.approved",
                            payload={
                                "revision": latest_cfg.revision,
                                "approved_by": ctx.envelope.actor.id,
                                "autonomous": True,
                            },
                        )
                    )
                phase_id = PhaseId(f"phase_{len(proj.control.phases) + 1}")
                events.append(
                    EmittedEvent(
                        event_type="phase.started",
                        payload={
                            "phase_id": str(phase_id),
                            "index": len(proj.control.phases) + 1,
                            "topology": latest_cfg.topology,
                            "interaction": latest_cfg.interaction,
                            "decision": latest_cfg.decision,
                            "trigger": "intake_autonomous_approved",
                        },
                        phase_id=phase_id,
                    )
                )
            else:
                events.append(
                    EmittedEvent(
                        event_type="run.awaiting_approval",
                        payload={
                            "objective_revision": next_rev,
                            "config_revision": latest_cfg.revision,
                            "reason": "Objective and config proposed; awaiting approval",
                        },
                    )
                )

        return HandlerOutput(
            events=tuple(events),
            result={"revision": next_rev, "statement": payload["statement"]},
        )

    def _handle_objective_amend(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot amend objective for run in state '{current_state.value}'",
                error_code="run_not_active",
            )
        latest: ObjectiveRevision | None = proj.control.latest_objective
        if latest is None:
            return _reject(
                ctx,
                reason="Cannot amend objective before an initial objective is proposed",
                error_code="objective_not_proposed",
            )

        params = ctx.envelope.params
        next_rev = latest.revision + 1
        payload: dict[str, Any] = {
            "revision": next_rev,
            "statement": (
                str(params["statement"])
                if params.get("statement") is not None
                else latest.statement
            ),
            "constraints": (
                [str(c) for c in params["constraints"]]
                if "constraints" in params
                else list(latest.constraints)
            ),
            "success_criteria": (
                [str(s) for s in params["success_criteria"]]
                if "success_criteria" in params
                else list(latest.success_criteria)
            ),
            "termination_conditions": (
                [str(t) for t in params["termination_conditions"]]
                if "termination_conditions" in params
                else list(latest.termination_conditions)
            ),
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="objective.amended", payload=payload),),
            result={"revision": next_rev, "statement": payload["statement"]},
        )

    def _handle_objective_approve(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot approve objective for run in state '{current_state.value}'",
                error_code="run_not_active",
            )
        latest: ObjectiveRevision | None = proj.control.latest_objective
        if latest is None:
            return _reject(
                ctx,
                reason="No proposed objective exists to approve",
                error_code="objective_not_proposed",
            )
        target_rev = int(ctx.envelope.params["revision"])
        if target_rev != latest.revision:
            return _reject(
                ctx,
                reason=(
                    f"Objective revision {target_rev} does not match latest proposed "
                    f"revision {latest.revision}"
                ),
                error_code="stale_objective_revision",
            )

        events: list[EmittedEvent] = [
            EmittedEvent(
                event_type="objective.approved",
                payload={
                    "revision": target_rev,
                    "approved_by": ctx.envelope.actor.id,
                    "autonomous": False,
                },
            )
        ]

        latest_cfg: ConfigRevision | None = proj.control.latest_config
        if (
            latest_cfg is not None
            and proj.control.approved_config_revision == latest_cfg.revision
            and current_state in _PRE_RUNNING_STATES
        ):
            phase_id = PhaseId(f"phase_{len(proj.control.phases) + 1}")
            events.append(
                EmittedEvent(
                    event_type="phase.started",
                    payload={
                        "phase_id": str(phase_id),
                        "index": len(proj.control.phases) + 1,
                        "topology": latest_cfg.topology,
                        "interaction": latest_cfg.interaction,
                        "decision": latest_cfg.decision,
                        "trigger": "intake_approved",
                    },
                    phase_id=phase_id,
                )
            )

        return HandlerOutput(
            events=tuple(events),
            result={"revision": target_rev, "approved": True},
        )

    def _handle_objective_show(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        requested = ctx.envelope.params.get("revision")
        objectives = proj.control.objectives
        selected: ObjectiveRevision | None = None
        if requested is not None:
            rev = int(requested)
            for item in objectives:
                if item.revision == rev:
                    selected = item
                    break
        elif objectives:
            selected = objectives[-1]

        return HandlerOutput(
            events=(),
            result={
                "objective": selected.to_dict() if selected is not None else None,
                "approved_revision": proj.control.approved_objective_revision,
                "history": [o.to_dict() for o in objectives],
            },
        )

    def _handle_config_propose(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state is RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Run '{ctx.envelope.run_id}' has not been created yet",
                error_code="run_not_created",
            )
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot propose config for run in state '{current_state.value}'",
                error_code="run_not_active",
            )

        params = ctx.envelope.params
        agents_err = _validate_agents_list(params.get("agents"))
        if agents_err is not None:
            return _reject(ctx, reason=agents_err, error_code="invalid_config_agents")

        next_rev = len(proj.control.configs) + 1
        payload: dict[str, Any] = {
            "revision": next_rev,
            "topology": str(params["topology"]),
            "interaction": str(params["interaction"]),
            "decision": str(params["decision"]),
            "agents": [copy.deepcopy(dict(a)) for a in params["agents"]],
        }
        if params.get("control_policy") is not None:
            payload["control_policy"] = str(params["control_policy"])
        if params.get("evaluators") is not None:
            payload["evaluators"] = [copy.deepcopy(dict(e)) for e in params["evaluators"]]
        for cfg_key in _PLUGIN_CONFIG_KEYS:
            raw_cfg = params.get(cfg_key)
            if raw_cfg is None:
                continue
            if not isinstance(raw_cfg, Mapping):
                return _reject(
                    ctx,
                    reason=f"'{cfg_key}' must be an object",
                    error_code="invalid_plugin_config",
                )
            payload[cfg_key] = copy.deepcopy(dict(raw_cfg))
        if params.get("rsi_adoptions") is not None:
            adoptions, adopt_err = _validate_adoptions(
                params["rsi_adoptions"], proj.control.rsi_advice
            )
            if adopt_err is not None:
                return _reject(ctx, reason=adopt_err, error_code="invalid_rsi_adoption")
            payload["rsi_adoptions"] = adoptions

        events: list[EmittedEvent] = [EmittedEvent(event_type="config.proposed", payload=payload)]

        latest_obj: ObjectiveRevision | None = proj.control.latest_objective
        if latest_obj is not None and current_state in _PRE_RUNNING_STATES:
            dim_locked = ctx.envelope.actor.kind is not ActorKind.USER and bool(
                {"objective", "config"} & set(proj.run_state.locks)
            )
            if proj.run_state.approval_mode is ApprovalMode.AUTONOMOUS and not dim_locked:
                if proj.control.approved_objective_revision != latest_obj.revision:
                    events.append(
                        EmittedEvent(
                            event_type="objective.approved",
                            payload={
                                "revision": latest_obj.revision,
                                "approved_by": ctx.envelope.actor.id,
                                "autonomous": True,
                            },
                        )
                    )
                events.append(
                    EmittedEvent(
                        event_type="config.approved",
                        payload={
                            "revision": next_rev,
                            "approved_by": ctx.envelope.actor.id,
                            "autonomous": True,
                        },
                    )
                )
                phase_id = PhaseId(f"phase_{len(proj.control.phases) + 1}")
                events.append(
                    EmittedEvent(
                        event_type="phase.started",
                        payload={
                            "phase_id": str(phase_id),
                            "index": len(proj.control.phases) + 1,
                            "topology": payload["topology"],
                            "interaction": payload["interaction"],
                            "decision": payload["decision"],
                            "trigger": "intake_autonomous_approved",
                        },
                        phase_id=phase_id,
                    )
                )
            else:
                events.append(
                    EmittedEvent(
                        event_type="run.awaiting_approval",
                        payload={
                            "objective_revision": latest_obj.revision,
                            "config_revision": next_rev,
                            "reason": "Objective and config proposed; awaiting approval",
                        },
                    )
                )

        return HandlerOutput(
            events=tuple(events),
            result={
                "revision": next_rev,
                "topology": payload["topology"],
                "interaction": payload["interaction"],
                "decision": payload["decision"],
            },
        )

    def _handle_config_amend(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot amend config for run in state '{current_state.value}'",
                error_code="run_not_active",
            )
        latest: ConfigRevision | None = proj.control.latest_config
        if latest is None:
            return _reject(
                ctx,
                reason="Cannot amend config before an initial config is proposed",
                error_code="config_not_proposed",
            )

        changes = ctx.envelope.params["changes"]
        if not isinstance(changes, Mapping):
            return _reject(ctx, reason="'changes' must be an object", error_code="invalid_changes")

        agents = (
            [copy.deepcopy(dict(a)) for a in changes["agents"]]
            if "agents" in changes
            else [copy.deepcopy(dict(a)) for a in latest.agents]
        )
        agents_err = _validate_agents_list(agents)
        if agents_err is not None:
            return _reject(ctx, reason=agents_err, error_code="invalid_config_agents")

        next_rev = latest.revision + 1
        payload: dict[str, Any] = {
            "revision": next_rev,
            "topology": str(changes.get("topology", latest.topology)),
            "interaction": str(changes.get("interaction", latest.interaction)),
            "decision": str(changes.get("decision", latest.decision)),
            "agents": agents,
        }
        policy = changes.get("control_policy", latest.control_policy)
        if policy is not None:
            payload["control_policy"] = str(policy)
        evaluators = changes.get("evaluators")
        if evaluators is not None:
            payload["evaluators"] = [copy.deepcopy(dict(e)) for e in evaluators]
        elif latest.evaluators:
            payload["evaluators"] = [copy.deepcopy(dict(e)) for e in latest.evaluators]
        for cfg_key in _PLUGIN_CONFIG_KEYS:
            if cfg_key in changes:
                raw_cfg = changes[cfg_key]
                if not isinstance(raw_cfg, Mapping):
                    return _reject(
                        ctx,
                        reason=f"'{cfg_key}' must be an object",
                        error_code="invalid_plugin_config",
                    )
                payload[cfg_key] = copy.deepcopy(dict(raw_cfg))
            else:
                inherited = getattr(latest, cfg_key)
                if inherited:
                    payload[cfg_key] = copy.deepcopy(dict(inherited))

        return HandlerOutput(
            events=(EmittedEvent(event_type="config.amended", payload=payload),),
            result={"revision": next_rev, "topology": payload["topology"]},
        )

    def _handle_config_approve(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current_state = parse_run_state(proj.run_state.status)
        if current_state in TERMINAL_RUN_STATES or current_state is RunLifecycleState.FINALIZING:
            return _reject(
                ctx,
                reason=f"Cannot approve config for run in state '{current_state.value}'",
                error_code="run_not_active",
            )
        latest: ConfigRevision | None = proj.control.latest_config
        if latest is None:
            return _reject(
                ctx,
                reason="No proposed config exists to approve",
                error_code="config_not_proposed",
            )
        target_rev = int(ctx.envelope.params["revision"])
        if target_rev != latest.revision:
            return _reject(
                ctx,
                reason=(
                    f"Config revision {target_rev} does not match latest proposed "
                    f"revision {latest.revision}"
                ),
                error_code="stale_config_revision",
            )

        events: list[EmittedEvent] = [
            EmittedEvent(
                event_type="config.approved",
                payload={
                    "revision": target_rev,
                    "approved_by": ctx.envelope.actor.id,
                    "autonomous": False,
                },
            )
        ]

        latest_obj: ObjectiveRevision | None = proj.control.latest_objective
        if (
            latest_obj is not None
            and proj.control.approved_objective_revision == latest_obj.revision
            and current_state in _PRE_RUNNING_STATES
        ):
            phase_id = PhaseId(f"phase_{len(proj.control.phases) + 1}")
            events.append(
                EmittedEvent(
                    event_type="phase.started",
                    payload={
                        "phase_id": str(phase_id),
                        "index": len(proj.control.phases) + 1,
                        "topology": latest.topology,
                        "interaction": latest.interaction,
                        "decision": latest.decision,
                        "trigger": "intake_approved",
                    },
                    phase_id=phase_id,
                )
            )

        return HandlerOutput(
            events=tuple(events),
            result={"revision": target_rev, "approved": True},
        )

    def _handle_config_show(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        requested = ctx.envelope.params.get("revision")
        configs = proj.control.configs
        selected: ConfigRevision | None = None
        if requested is not None:
            rev = int(requested)
            for item in configs:
                if item.revision == rev:
                    selected = item
                    break
        elif configs:
            selected = configs[-1]

        return HandlerOutput(
            events=(),
            result={
                "config": selected.to_dict() if selected is not None else None,
                "approved_revision": proj.control.approved_config_revision,
                "history": [c.to_dict() for c in configs],
            },
        )

    def start_intake(
        self,
        run_id: RunId,
        *,
        actor: Actor,
        intake_config: IntakeConfig | None = None,
        spawn_agents: bool = False,
        cause: EventId | None = None,
    ) -> tuple[Event, tuple[CommandReply, ...]]:
        """Transition a draft run into bounded intake strictly via CommandBus (D6, arch §7.1)."""
        proj = self._bus.state_store.projections(run_id)
        current_state = parse_run_state(proj.run_state.status)
        if current_state is not RunLifecycleState.DRAFT:
            msg = f"Cannot start intake for run '{run_id}' in state '{current_state.value}'"
            raise ValueError(msg)

        cfg = intake_config if intake_config is not None else IntakeConfig()
        intake_service = Actor(kind=ActorKind.SERVICE, id="intake_coordinator")
        started_event = self._bus.record_plugin_event(
            run_id,
            event_type="run.intake.started",
            payload=cfg.to_dict(),
            actor=intake_service,
            cause=cause,
        )
        self._record_advice(run_id, cause=started_event.event_id)

        replies: list[CommandReply] = []
        roles: dict[str, str] = {cfg.hub_id: "hub"}
        for agent_spec in cfg.intake_agents:
            roles[str(agent_spec["agent_id"])] = str(agent_spec.get("role", "intake"))

        env_id, cmd_id = self._next_cmd_ids(run_id, "intake_topo")
        replies.append(
            self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=run_id,
                    actor=actor,
                    mode=PrimitiveMode.COMMAND,
                    primitive="topology.reconfigure",
                    params={"graph": cfg.topology, "roles": roles},
                    cause=started_event.event_id,
                )
            )
        )

        if spawn_agents:
            for agent_spec in cfg.intake_agents:
                env_id, cmd_id = self._next_cmd_ids(run_id, "intake_spawn")
                spawn_params: dict[str, Any] = {
                    "agent_id": str(agent_spec["agent_id"]),
                    "harness": str(agent_spec["harness"]),
                    "model": str(agent_spec["model"]),
                }
                if agent_spec.get("role") is not None:
                    spawn_params["role"] = str(agent_spec["role"])
                if agent_spec.get("effort") is not None:
                    spawn_params["effort"] = str(agent_spec["effort"])
                if isinstance(agent_spec.get("options"), Mapping):
                    spawn_params["options"] = dict(agent_spec["options"])
                replies.append(
                    self._bus.dispatch(
                        Envelope(
                            envelope_id=env_id,
                            command_id=cmd_id,
                            run_id=run_id,
                            actor=actor,
                            mode=PrimitiveMode.COMMAND,
                            primitive="agent.spawn",
                            params=spawn_params,
                            cause=started_event.event_id,
                        )
                    )
                )

        return started_event, tuple(replies)

    def _record_advice(self, run_id: RunId, *, cause: EventId) -> Event | None:
        """Retrieve ledger priors/lessons for this run and record them (M10-T3, arch §13.5).

        Advice is recorded, never applied: it lands in `ControlProjection.rsi_advice` for the
        intake agent, which may adopt items in `config.propose(rsi_adoptions=...)`. A run
        created with `metadata.rsi = false` is a cold start and gets no advice. A failing
        ledger must not block intake: the failure is recorded instead.
        """
        if self._advisor is None:
            return None
        existing_events = self._bus.event_log.events(run_id)
        if any(e.type == "rsi.advice.recorded" for e in existing_events):
            return None
        created = next((e for e in existing_events if e.type == "run.created"), None)
        if created is None:
            return None
        raw_meta = created.payload.get("metadata")
        metadata: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
        if not _metadata_flag(metadata, "rsi", True):
            return None
        aim = str(created.payload.get("aim", ""))
        explicit = metadata.get("task_category")
        raw_options = metadata.get("rsi_options")
        options = (
            tuple(str(o) for o in raw_options) if isinstance(raw_options, (list, tuple)) else ()
        )
        try:
            seed = int(metadata.get("seed", 0) or 0)
        except (TypeError, ValueError):
            seed = 0
        payload: dict[str, Any]
        try:
            advice = self._advisor.advise(
                AdviceRequest(
                    run_id=run_id,
                    aim=aim,
                    task_category=str(explicit) if explicit is not None else None,
                    seed=seed,
                    options=options,
                )
            )
            payload = {"task_category": advice.task_category, "advice": advice.to_dict()}
        except Exception as exc:  # the ledger is advisory; intake goes on without it
            payload = {
                "task_category": str(explicit) if explicit is not None else "general",
                "error": f"{type(exc).__name__}: {exc}",
            }
        return self._bus.record_plugin_event(
            run_id,
            event_type="rsi.advice.recorded",
            payload=payload,
            actor=RSI_ADVISOR_PRINCIPAL,
            cause=cause,
        )

    def apply_approved_config(
        self,
        run_id: RunId,
        *,
        actor: Actor,
        cause: EventId | None = None,
        spawn_agents: bool = True,
    ) -> tuple[CommandReply, ...]:
        """Materialize an approved ConfigRevision strictly through CommandBus primitives."""
        proj = self._bus.state_store.projections(run_id)
        current_state = parse_run_state(proj.run_state.status)
        if current_state not in {
            RunLifecycleState.RUNNING,
            RunLifecycleState.EVALUATING,
            RunLifecycleState.DECIDING,
        }:
            return ()
        approved_rev = proj.control.approved_config_revision
        if approved_rev is None:
            return ()
        cfg: ConfigRevision | None = None
        for item in proj.control.configs:
            if item.revision == approved_rev:
                cfg = item
                break
        if cfg is None:
            return ()

        key = (run_id, cfg.revision)
        if key in self._applied_config_revisions:
            return ()
        self._applied_config_revisions.add(key)

        replies: list[CommandReply] = []

        # 1. Configure topology.
        roles = {
            str(a["agent_id"]): str(a["role"]) for a in cfg.agents if a.get("role") is not None
        }
        topo_params: dict[str, Any] = {"graph": cfg.topology}
        if cfg.topology_config:
            for tkey, value in cfg.topology_config.items():
                if tkey == "graph":
                    continue
                topo_params[str(tkey)] = copy.deepcopy(value)
        if roles:
            merged_roles = (
                dict(topo_params.get("roles", {}))
                if isinstance(topo_params.get("roles"), Mapping)
                else {}
            )
            merged_roles.update(roles)
            topo_params["roles"] = merged_roles
        env_id, cmd_id = self._next_cmd_ids(run_id, "cfg_topo")
        replies.append(
            self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=run_id,
                    actor=actor,
                    mode=PrimitiveMode.COMMAND,
                    primitive="topology.reconfigure",
                    params=topo_params,
                    cause=cause,
                )
            )
        )

        # 2. Configure evaluators if declared.
        if cfg.evaluators:
            env_id, cmd_id = self._next_cmd_ids(run_id, "cfg_eval")
            replies.append(
                self._bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=run_id,
                        actor=actor,
                        mode=PrimitiveMode.COMMAND,
                        primitive="evaluation.configure",
                        params={"evaluators": [copy.deepcopy(dict(e)) for e in cfg.evaluators]},
                        cause=cause,
                    )
                )
            )

        # 3. Switch decision protocol.
        env_id, cmd_id = self._next_cmd_ids(run_id, "cfg_dec")
        replies.append(
            self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=run_id,
                    actor=actor,
                    mode=PrimitiveMode.COMMAND,
                    primitive="decision.switch",
                    params=_switch_params(cfg.decision, cfg.decision_config),
                    cause=cause,
                )
            )
        )

        # 3b. Layer 2 `workspace_mode: "isolated_forest"` — auto-initialize git forest before
        #     spawning agents so isolated per-agent worktrees can be attached cleanly.
        workspace_mode = (
            str(cfg.control_policy_config.get("workspace_mode", "")).strip()
            if isinstance(cfg.control_policy_config, Mapping)
            else ""
        )
        if (
            workspace_mode == "isolated_forest"
            and proj.workspace.base_sha is None
            and proj.run_state.working_dir
        ):
            replies.append(
                self._dispatch(
                    run_id,
                    "cfg_ws_init",
                    "workspace.init",
                    {"source": proj.run_state.working_dir},
                    actor,
                    cause,
                )
            )

        # 4. Spawn configured agents before activating interaction so directives reach them.
        #    With preflight enabled, spawning waits for health verdicts (ADR 0010 §5).
        if spawn_agents and self._preflight:
            self._start_preflight_gate(run_id, cfg, actor=actor, cause=cause)
            return tuple(replies)
        if spawn_agents:
            existing_agents = set(self._bus.state_store.projections(run_id).roster.agents.keys())
            for agent_spec in cfg.agents:
                if str(agent_spec["agent_id"]) in existing_agents:
                    continue
                replies.append(self._spawn_agent(run_id, agent_spec, actor=actor, cause=cause))
            if (
                workspace_mode == "isolated_forest"
                and self._bus.state_store.projections(run_id).workspace.base_sha is not None
            ):
                for agent_spec in cfg.agents:
                    replies.append(
                        self._dispatch(
                            run_id,
                            "cfg_ws_iso",
                            "workspace.isolate",
                            {"agent_id": str(agent_spec["agent_id"])},
                            actor,
                            cause,
                        )
                    )

        # 5. Switch interaction protocol.
        replies.append(self._switch_interaction(run_id, cfg, actor=actor, cause=cause))
        return tuple(replies)

    def _spawn_agent(
        self,
        run_id: RunId,
        agent_spec: Mapping[str, Any],
        *,
        actor: Actor,
        cause: EventId | None,
    ) -> CommandReply:
        spawn_params: dict[str, Any] = {
            "agent_id": str(agent_spec["agent_id"]),
            "harness": str(agent_spec["harness"]),
            "model": str(agent_spec["model"]),
        }
        if agent_spec.get("role") is not None:
            spawn_params["role"] = str(agent_spec["role"])
        if agent_spec.get("effort") is not None:
            spawn_params["effort"] = str(agent_spec["effort"])
        if isinstance(agent_spec.get("options"), Mapping):
            spawn_params["options"] = copy.deepcopy(dict(agent_spec["options"]))
        return self._dispatch(run_id, "cfg_spawn", "agent.spawn", spawn_params, actor, cause)

    def _switch_interaction(
        self,
        run_id: RunId,
        cfg: ConfigRevision,
        *,
        actor: Actor,
        cause: EventId | None,
    ) -> CommandReply:
        return self._dispatch(
            run_id,
            "cfg_int",
            "interaction.switch",
            _switch_params(cfg.interaction, cfg.interaction_config),
            actor,
            cause,
        )

    def _dispatch(
        self,
        run_id: RunId,
        prefix: str,
        primitive: str,
        params: Mapping[str, Any],
        actor: Actor,
        cause: EventId | None,
    ) -> CommandReply:
        env_id, cmd_id = self._next_cmd_ids(run_id, prefix)
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=actor,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=dict(params),
                cause=cause,
            )
        )

    # --- preflight gate (M6-T2, ADR 0010 §5) ------------------------------------------------

    def preflight_gate_state(self, run_id: RunId) -> Mapping[str, Any] | None:
        """Read-only snapshot of the in-memory preflight gate for `run_id` (diagnostics/tests)."""
        gate = self._gates.get(run_id)
        if gate is None:
            return None
        return {
            "config_revision": gate.cfg.revision,
            "finished": gate.finished,
            "agents": {
                aid: {
                    "status": ag.status,
                    "candidate_index": ag.index,
                    "pairing": dict(ag.candidates[ag.index]),
                    "verdicts": list(ag.verdicts),
                }
                for aid, ag in sorted(gate.agents.items())
            },
        }

    def restore(self, run_id: RunId) -> dict[str, Any]:
        """Rebuild in-memory config/gate state after a daemon restart (M6-T5, ADR 0013).

        No commands are dispatched here: an unfinished preflight gate is rebuilt by folding the
        `health.checked` verdicts already recorded. `resume_preflight_gate` continues it live.
        """
        result: dict[str, Any] = {"preflight_gate": None}
        events = self._bus.event_log.events(run_id)
        if any(e.type == "run.terminated" for e in events):
            return result
        proj = self._bus.state_store.projections(run_id)
        approved_rev = proj.control.approved_config_revision
        cfg = next((c for c in proj.control.configs if c.revision == approved_rev), None)
        triggers = [
            e
            for e in events
            if e.type == "phase.started"
            and str(e.payload.get("trigger", ""))
            in {"intake_approved", "intake_autonomous_approved"}
        ]
        if cfg is None or not triggers or not self._preflight:
            return result
        start = triggers[-1]
        if any(
            e.seq > start.seq and e.type in {"interaction.switched", "run.paused"} for e in events
        ):
            return result
        spawned_before = {
            str(e.payload["agent_id"])
            for e in events
            if e.type == "agent.spawned" and e.seq < start.seq
        }
        agents = {
            str(spec["agent_id"]): _AgentGate(
                spec=copy.deepcopy(dict(spec)), candidates=_pairings(spec)
            )
            for spec in cfg.agents
            if str(spec["agent_id"]) not in spawned_before
        }
        gate = _PreflightGate(cfg=cfg, actor=start.actor, cause=start.event_id, agents=agents)
        for ev in events:
            if ev.seq <= start.seq or ev.type != "health.checked":
                continue
            aid = str(ev.payload.get("agent_id", ""))
            ag = gate.agents.get(aid)
            if ag is None or ag.status != "pending":
                continue
            pairing = ag.candidates[ag.index]
            if (str(ev.payload["harness"]), str(ev.payload["model"])) != (
                str(pairing["harness"]),
                str(pairing["model"]),
            ):
                continue
            verdict = str(ev.payload["verdict"])
            ag.verdicts.append(
                {"pairing": dict(pairing), "verdict": verdict, "check_id": ev.payload["check_id"]}
            )
            if verdict in _SPAWNABLE:
                ag.status = "resolved"
            elif ag.index + 1 < len(ag.candidates):
                ag.index += 1
            else:
                ag.status = "failed"
        self._gates[run_id] = gate
        result["preflight_gate"] = "restored"
        return result

    def resume_preflight_gate(self, run_id: RunId) -> None:
        """Continue a restored gate: finish it, or request checks that were never requested."""
        gate = self._gates.get(run_id)
        if gate is None or gate.finished:
            return
        if gate.all_decided():
            self._finish_gate(run_id, gate)
            return
        outstanding: set[tuple[str, str, str]] = set()
        done: set[str] = set()
        events = self._bus.event_log.events(run_id)
        for ev in events:
            if ev.type == "health.checked":
                done.add(str(ev.payload["check_id"]))
        for ev in events:
            if ev.type == "health.check.requested" and str(ev.payload["check_id"]) not in done:
                outstanding.add(
                    (
                        str(ev.payload.get("agent_id", "")),
                        str(ev.payload["harness"]),
                        str(ev.payload["model"]),
                    )
                )
        for aid in sorted(gate.agents):
            ag = gate.agents[aid]
            if ag.status != "pending":
                continue
            pairing = ag.candidates[ag.index]
            if (aid, str(pairing["harness"]), str(pairing["model"])) not in outstanding:
                self._request_check(run_id, gate, aid)

    def _start_preflight_gate(
        self,
        run_id: RunId,
        cfg: ConfigRevision,
        *,
        actor: Actor,
        cause: EventId | None,
    ) -> None:
        existing_agents = set(self._bus.state_store.projections(run_id).roster.agents.keys())
        agents: dict[str, _AgentGate] = {}
        for spec in cfg.agents:
            aid = str(spec["agent_id"])
            if aid in existing_agents:
                continue
            agents[aid] = _AgentGate(spec=copy.deepcopy(dict(spec)), candidates=_pairings(spec))
        gate = _PreflightGate(cfg=cfg, actor=actor, cause=cause, agents=agents)
        # Register the full gate before dispatching any check: with a synchronous (non-scheduler)
        # bus a verdict can arrive while this loop is still running.
        self._gates[run_id] = gate
        if not agents:
            self._finish_gate(run_id, gate)
            return
        for aid in sorted(agents):
            self._request_check(run_id, gate, aid)

    def _request_check(self, run_id: RunId, gate: _PreflightGate, agent_id: str) -> None:
        ag = gate.agents[agent_id]
        pairing = ag.candidates[ag.index]
        params: dict[str, Any] = {
            "harness": str(pairing["harness"]),
            "model": str(pairing["model"]),
            "agent_id": agent_id,
        }
        options = ag.spec.get("options")
        if isinstance(options, Mapping):
            if options.get("cwd") is not None:
                params["working_dir"] = str(options["cwd"])
            params["options"] = copy.deepcopy(dict(options))
        if pairing.get("effort") is not None:
            params["effort"] = str(pairing["effort"])
        reply = self._dispatch(
            run_id, "cfg_health", "health.check", params, _PREFLIGHT_ACTOR, gate.cause
        )
        if reply.status is not CommandStatus.ACCEPTED:
            ag.verdicts.append({"pairing": dict(pairing), "verdict": "check_rejected"})
            self._advance_agent(run_id, gate, agent_id)

    def _on_health_checked(self, event: Event) -> None:
        gate = self._gates.get(event.run_id)
        if gate is None or gate.finished:
            return
        agent_id = event.payload.get("agent_id")
        if agent_id is None or str(agent_id) not in gate.agents:
            return
        ag = gate.agents[str(agent_id)]
        if ag.status != "pending":
            return
        pairing = ag.candidates[ag.index]
        if (str(event.payload["harness"]), str(event.payload["model"])) != (
            str(pairing["harness"]),
            str(pairing["model"]),
        ):
            return
        verdict = str(event.payload["verdict"])
        ag.verdicts.append(
            {"pairing": dict(pairing), "verdict": verdict, "check_id": event.payload["check_id"]}
        )
        if verdict in _SPAWNABLE:
            ag.status = "resolved"
            if gate.all_decided():
                self._finish_gate(event.run_id, gate)
            return
        self._advance_agent(event.run_id, gate, str(agent_id))

    def _advance_agent(self, run_id: RunId, gate: _PreflightGate, agent_id: str) -> None:
        ag = gate.agents[agent_id]
        if ag.index + 1 < len(ag.candidates):
            ag.index += 1
            self._request_check(run_id, gate, agent_id)
            return
        ag.status = "failed"
        if gate.all_decided():
            self._finish_gate(run_id, gate)

    def _finish_gate(self, run_id: RunId, gate: _PreflightGate) -> None:
        if gate.finished:
            return
        gate.finished = True
        failed = sorted(aid for aid, ag in gate.agents.items() if ag.status == "failed")
        if failed:
            detail = "; ".join(
                f"{aid}: "
                + ", ".join(
                    f"{v['pairing']['harness']}/{v['pairing']['model']}={v['verdict']}"
                    for v in gate.agents[aid].verdicts
                )
                for aid in failed
            )
            reason = f"preflight_unhealthy: no healthy pairing for {failed} ({detail})"
            self._dispatch(
                run_id,
                "cfg_escalate",
                "escalate",
                {
                    "reason": reason,
                    "severity": "critical",
                    "options": ["provide_healthy_pairing", "amend_config", "abort"],
                },
                gate.actor,
                gate.cause,
            )
            self._dispatch(
                run_id, "cfg_pause", "run.pause", {"reason": reason}, gate.actor, gate.cause
            )
            return
        for aid in sorted(gate.agents):
            ag = gate.agents[aid]
            chosen = ag.candidates[ag.index]
            spec = {k: v for k, v in ag.spec.items() if k != "fallbacks"}
            spec["harness"] = str(chosen["harness"])
            spec["model"] = str(chosen["model"])
            if chosen.get("effort") is not None:
                spec["effort"] = str(chosen["effort"])
            elif ag.index > 0:
                spec.pop("effort", None)
            self._spawn_agent(run_id, spec, actor=gate.actor, cause=gate.cause)
        self._switch_interaction(run_id, gate.cfg, actor=gate.actor, cause=gate.cause)

    def _on_workspace_initialized(self, event: Event) -> None:
        proj = self._bus.state_store.projections(event.run_id)
        approved_rev = proj.control.approved_config_revision
        if approved_rev is None:
            return
        cfg = next((c for c in proj.control.configs if c.revision == approved_rev), None)
        if cfg is None:
            return
        workspace_mode = (
            str(cfg.control_policy_config.get("workspace_mode", "")).strip()
            if isinstance(cfg.control_policy_config, Mapping)
            else ""
        )
        if workspace_mode != "isolated_forest":
            return
        actor = Actor(kind=ActorKind.USER, id="user")
        existing_views = set(proj.workspace.views)
        for agent_spec in cfg.agents:
            aid = str(agent_spec["agent_id"])
            if aid in existing_views:
                continue
            self._dispatch(
                event.run_id,
                "cfg_ws_iso",
                "workspace.isolate",
                {"agent_id": aid},
                actor,
                event.event_id,
            )

    def _on_committed_event(self, event: Event) -> None:
        if event.type == "run.created":
            self._record_advice(event.run_id, cause=event.event_id)
            return
        if event.type == "health.checked":
            self._on_health_checked(event)
            return
        if event.type == "workspace.initialized":
            self._on_workspace_initialized(event)
            return
        if not self._auto_apply_approved_config:
            return
        if event.type != "phase.started":
            return
        trigger = str(event.payload.get("trigger", ""))
        if trigger not in {"intake_approved", "intake_autonomous_approved"}:
            return
        self.apply_approved_config(
            event.run_id,
            actor=event.actor,
            cause=event.event_id,
            spawn_agents=True,
        )


__all__ = ["ObjectiveManager"]
