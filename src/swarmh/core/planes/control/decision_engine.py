"""Control-plane DecisionEngine: runs decision plugins & enforces truth-wins invariant (M5-T4)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    TRUTH_BASED_DECISION_PROTOCOLS,
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    DecisionResult,
    Done,
    Envelope,
    EnvelopeId,
    Event,
    PluginInterface,
    PluginKind,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    RunProjectionSet,
    configured_deterministic_decision_binding,
    find_verified_independent_evaluation,
    parse_agent_state,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    PluginRegistry,
    ReadOnlyPluginContext,
    internal_command_ids,
    validate_plugin_effects,
)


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


def _build_decision_state_view(proj: RunProjectionSet) -> dict[str, Any]:
    active_agents = sorted(
        aid
        for aid, rec in proj.roster.agents.items()
        if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
    )
    return {
        "run_id": str(proj.run_id),
        "at_seq": proj.at_seq,
        "status": proj.run_state.status,
        "topology": proj.topology.graph,
        "topology_roles": dict(proj.topology.roles),
        "topology_spec": dict(proj.topology.spec),
        "decision_protocol": proj.run_state.decision_protocol,
        "approved_objective_revision": proj.control.approved_objective_revision,
        "active_agents": active_agents,
        "roster": {aid: rec.to_dict() for aid, rec in proj.roster.agents.items()},
        "candidates": {cid: rec.to_dict() for cid, rec in proj.candidates.candidates.items()},
        "evaluations": {eid: dict(rec) for eid, rec in proj.evaluation.results.items()},
        "evaluation_requests": {eid: dict(rec) for eid, rec in proj.evaluation.requests.items()},
        "evaluators": [dict(e) for e in proj.evaluation.evaluators],
        "latest_eval_id": proj.evaluation.latest_eval_id,
        # Argument graph for argument-based selection (M9-T3).
        "posts": [p.to_dict() for p in proj.shared_state.posts],
    }


class DecisionEngine:
    """Runs active DECISION plugins and enforces the core truth-based invariant via CommandBus.

    Invariants (arch_summary.md §3.2, §9, §11.2):
    - Decision plugins receive an immutable `ReadOnlyPluginContext` and return
      `Done(DecisionResult)` (or `ProposedPrimitive` for recursive/agentic variants).
    - Results are committed strictly through `decision.result` on `CommandBus`.
    - Hard core invariant: when active protocol is truth-based (`truth_wins`, `satisficing`),
      `decision.result` with a `selected_candidate_id` is REJECTED unless an independent artifact
      evaluation for that candidate's current revision recorded `constraints_satisfied == true`.
    """

    def __init__(
        self,
        bus: CommandBus,
        plugin_registry: PluginRegistry,
        *,
        scheduler: KernelScheduler | None = None,
    ) -> None:
        self._bus = bus
        self._registry = plugin_registry
        self._scheduler = scheduler
        self._active_plugins: dict[RunId, PluginInterface] = {}
        self._active_configs: dict[RunId, dict[str, Any]] = {}
        self._last_results: dict[RunId, DecisionResult] = {}
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}

        self._bus.register_handler("decision.switch", self._handle_switch)
        self._bus.register_handler("decision.request", self._handle_request)
        self._bus.register_handler("decision.result", self._handle_result)

        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(
                self._on_event,
                event_types=(
                    "decision.switched",
                    "decision.requested",
                    "subrun.reported",
                    "run.terminated",
                ),
            )
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    def close(self) -> None:
        """Detach event subscription."""
        self._unsubscribe()

    def active_plugin(self, run_id: RunId) -> PluginInterface | None:
        return self._active_plugins.get(run_id)

    def last_result(self, run_id: RunId) -> DecisionResult | None:
        return self._last_results.get(run_id)

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _make_context(self, run_id: RunId) -> ReadOnlyPluginContext:
        proj = self._bus.state_store.projections(run_id)
        return ReadOnlyPluginContext(
            run_id=run_id,
            phase_id=proj.run_state.current_phase_id,
            clock=self._bus.clock,
            state=_build_decision_state_view(proj),
        )

    def _handle_switch(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        raw_protocol = str(params["protocol"]).strip()
        protocol = "unanimity" if raw_protocol == "consensus" else raw_protocol
        plugin = self._registry.get(PluginKind.DECISION, protocol)
        if plugin is None:
            known = sorted(self._registry.ids_by_kind(PluginKind.DECISION))
            return _reject(
                ctx,
                reason=f"Unknown decision protocol '{protocol}' (registered: {known})",
                error_code="unknown_decision_protocol",
            )
        raw_cfg = params.get("config")
        cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
        payload: dict[str, Any] = {
            "protocol": protocol,
            "plugin_version": plugin.version,
        }
        if cfg:
            payload["config"] = cfg
        return HandlerOutput(
            events=(EmittedEvent(event_type="decision.switched", payload=payload),),
            result={"protocol": protocol, "plugin_version": plugin.version, "config": cfg},
        )

    def _handle_request(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        protocol = proj.run_state.decision_protocol or "none"
        if self._registry.get(PluginKind.DECISION, protocol) is None:
            return _reject(
                ctx,
                reason=f"Active decision protocol '{protocol}' is not registered",
                error_code="unknown_decision_protocol",
            )
        payload: dict[str, Any] = {"protocol": protocol}
        if "candidate_ids" in ctx.envelope.params:
            payload["candidate_ids"] = [str(c) for c in ctx.envelope.params["candidate_ids"]]
        if ctx.envelope.params.get("reason") is not None:
            payload["reason"] = str(ctx.envelope.params["reason"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="decision.requested", payload=payload),),
            result=dict(payload),
        )

    def _handle_result(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        params = ctx.envelope.params
        protocol = proj.run_state.decision_protocol or "none"
        selected = (
            str(params["selected_candidate_id"])
            if params.get("selected_candidate_id") is not None
            else None
        )
        preserved = [str(c) for c in params.get("preserved_candidate_ids", ())]
        rationale = str(params["rationale"])
        verified_by_eval_id: str | None = None

        if selected is not None:
            cand = proj.candidates.candidates.get(selected)
            if cand is None:
                return _reject(
                    ctx,
                    reason=f"Cannot select unknown candidate '{selected}'",
                    error_code="unknown_candidate",
                )
            req_eval_id, req_spec_digest = configured_deterministic_decision_binding(
                proj.evaluation.evaluators
            )
            pub_id: str | None = None
            for rev_entry in reversed(cand.revisions):
                if int(rev_entry.get("revision", -1)) == cand.current_revision:
                    actor_info = rev_entry.get("actor")
                    if isinstance(actor_info, Mapping) and actor_info.get("id"):
                        pub_id = str(actor_info["id"])
                    break
            if protocol in TRUTH_BASED_DECISION_PROTOCOLS:
                found = find_verified_independent_evaluation(
                    selected,
                    candidate_author_id=cand.author_id,
                    candidate_revision=cand.current_revision,
                    evaluation_results=proj.evaluation.results,
                    required_criteria_revision=proj.control.approved_objective_revision,
                    evaluation_requests=proj.evaluation.requests,
                    candidate_publisher_id=pub_id,
                    required_spec_digest=req_spec_digest,
                    required_evaluator_id=req_eval_id,
                )
                if found is None:
                    return _reject(
                        ctx,
                        reason=(
                            f"Truth-based decision '{protocol}' cannot accept candidate "
                            f"'{selected}' without an independent artifact evaluation where "
                            "constraints_satisfied == true"
                        ),
                        error_code="truth_invariant_violation",
                    )
                verified_by_eval_id = found[0]
            else:
                found = find_verified_independent_evaluation(
                    selected,
                    candidate_author_id=cand.author_id,
                    candidate_revision=cand.current_revision,
                    evaluation_results=proj.evaluation.results,
                    evaluation_requests=proj.evaluation.requests,
                    candidate_publisher_id=pub_id,
                    required_spec_digest=req_spec_digest,
                    required_evaluator_id=req_eval_id,
                )
                if found is not None:
                    verified_by_eval_id = found[0]

        accepted = selected is not None
        payload: dict[str, Any] = {
            "protocol": protocol,
            "accepted": accepted,
            "rationale": rationale,
            "preserved_candidate_ids": preserved,
        }
        if selected is not None:
            payload["selected_candidate_id"] = selected
        if verified_by_eval_id is not None:
            payload["verified_by_eval_id"] = verified_by_eval_id

        return HandlerOutput(
            events=(EmittedEvent(event_type="decision.completed", payload=payload),),
            result=dict(payload),
        )

    def restore(self, run_id: RunId) -> tuple[str | None, Event | None]:
        """Re-activate the decision plugin after a restart (M6-T5, ADR 0013).

        Returns the plugin id and any `decision.requested` that never completed (a pending job
        the caller resumes with `resume_pending`).
        """
        events = self._bus.event_log.events(run_id)
        if any(e.type == "run.terminated" for e in events):
            return None, None
        switches = [e for e in events if e.type == "decision.switched"]
        plugin_id: str | None = None
        if switches:
            last = switches[-1]
            plugin = self._registry.get(PluginKind.DECISION, str(last.payload["protocol"]))
            if plugin is not None:
                raw_cfg = last.payload.get("config")
                cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
                self._active_plugins[run_id] = plugin
                self._active_configs[run_id] = cfg
                validate_plugin_effects(plugin.on_activate(self._make_context(run_id), cfg))
                plugin_id = plugin.id
        pending: Event | None = None
        for ev in events:
            if ev.type == "decision.requested":
                pending = ev
            elif ev.type == "decision.completed":
                pending = None
        return plugin_id, pending

    def resume_pending(self, event: Event) -> None:
        """Run a `decision.requested` whose result was lost in a crash."""
        self._on_event(event)

    def _on_event(self, event: Event) -> None:
        run_id = event.run_id
        if event.type == "run.terminated":
            prev = self._active_plugins.pop(run_id, None)
            self._active_configs.pop(run_id, None)
            if prev is not None:
                validate_plugin_effects(prev.on_deactivate(self._make_context(run_id)))
            return

        if event.type == "decision.switched":
            protocol = str(event.payload["protocol"])
            plugin = self._registry.get(PluginKind.DECISION, protocol)
            if plugin is None:
                return
            prev = self._active_plugins.get(run_id)
            if prev is not None:
                validate_plugin_effects(prev.on_deactivate(self._make_context(run_id)))
            raw_cfg = event.payload.get("config")
            cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
            self._active_plugins[run_id] = plugin
            self._active_configs[run_id] = cfg
            validate_plugin_effects(plugin.on_activate(self._make_context(run_id), cfg))
            return

        if event.type == "subrun.reported":
            # A decision sub-run finished (M9-T3): only the active plugin can adopt it.
            active = self._active_plugins.get(run_id)
            if active is not None:
                self._apply_effects(run_id, active, event)
            return

        if event.type != "decision.requested":
            return

        protocol = str(event.payload.get("protocol", "none"))
        plugin = self._active_plugins.get(run_id)
        if plugin is None or plugin.id != protocol:
            plugin = self._registry.get(PluginKind.DECISION, protocol)
            if plugin is None:
                return
            self._active_plugins[run_id] = plugin
            validate_plugin_effects(plugin.on_activate(self._make_context(run_id), {}))
        self._apply_effects(run_id, plugin, event)

    def _apply_effects(self, run_id: RunId, plugin: PluginInterface, event: Event) -> None:
        ctx = self._make_context(run_id)
        effects = validate_plugin_effects(plugin.on_event(ctx, event))
        decision_actor = Actor(kind=ActorKind.POLICY, id=f"decision:{plugin.id}")

        for eff in effects:
            if isinstance(eff, Done) and isinstance(eff.result, DecisionResult):
                res = eff.result
                self._last_results[run_id] = res
                env_id, cmd_id = self._next_cmd_ids(run_id, "decres")
                params: dict[str, Any] = {
                    "rationale": res.rationale or f"Decision completed by '{plugin.id}'",
                    "preserved_candidate_ids": list(res.preserved_candidate_ids),
                }
                if res.accepted and res.selected_candidate_id is not None:
                    params["selected_candidate_id"] = res.selected_candidate_id
                self._bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=run_id,
                        actor=decision_actor,
                        mode=PrimitiveMode.COMMAND,
                        primitive="decision.result",
                        params=params,
                        cause=event.event_id,
                    )
                )
            elif isinstance(eff, ProposedPrimitive):
                env_id, cmd_id = self._next_cmd_ids(run_id, "decprop")
                self._bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=run_id,
                        actor=decision_actor,
                        mode=PrimitiveMode.PROPOSAL,
                        primitive=eff.primitive.name,
                        params=dict(eff.primitive.params),
                        cause=eff.cause or event.event_id,
                        justification=eff.justification,
                    )
                )


__all__ = ["DecisionEngine"]
