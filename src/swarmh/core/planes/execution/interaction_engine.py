"""Execution-plane InteractionProtocolEngine: runs active interaction plugins via bus (M4-T5)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    INTERACTION_CLOCK_TIMER_KIND,
    Actor,
    ActorKind,
    AgentDirective,
    CommandId,
    CommandStatus,
    Done,
    Effect,
    Emit,
    Envelope,
    EnvelopeId,
    Event,
    PluginInterface,
    PluginKind,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    RunProjectionSet,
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


_INTERACTION_CLOCK_TIMER_ID = "interaction_clock"


def _validate_config_against_schema(
    config: Mapping[str, Any],
    schema: Mapping[str, Any],
) -> str | None:
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return None
    for key, val in config.items():
        if key not in props:
            continue
        spec = props[key]
        if not isinstance(spec, Mapping):
            continue
        expected_type = spec.get("type")
        if expected_type == "integer":
            if isinstance(val, bool) or not isinstance(val, int):
                return f"Config field '{key}' must be an integer"
            minimum = spec.get("minimum")
            if isinstance(minimum, int) and val < minimum:
                return f"Config field '{key}' must be >= {minimum}, got {val}"
        elif expected_type == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return f"Config field '{key}' must be a number"
            exclusive_min = spec.get("exclusiveMinimum")
            if isinstance(exclusive_min, (int, float)) and val <= exclusive_min:
                return f"Config field '{key}' must be > {exclusive_min}, got {val}"
        elif expected_type == "boolean" and not isinstance(val, bool):
            return f"Config field '{key}' must be a boolean"
        elif expected_type == "string" and not isinstance(val, str):
            return f"Config field '{key}' must be a string"
    return None


def _build_plugin_state_view(proj: RunProjectionSet) -> dict[str, Any]:
    """Construct the read-only state dictionary exposed to interaction plugins."""
    active_agents = sorted(
        aid
        for aid, rec in proj.roster.agents.items()
        if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
    )
    return {
        "run_id": str(proj.run_id),
        "at_seq": proj.at_seq,
        "aim": proj.run_state.aim,
        "status": proj.run_state.status,
        "topology": proj.topology.graph,
        "topology_roles": dict(proj.topology.roles),
        "topology_spec": dict(proj.topology.spec),
        "interaction_protocol": proj.run_state.interaction_protocol,
        "decision_protocol": proj.run_state.decision_protocol,
        "active_agents": active_agents,
        "roster": {aid: rec.to_dict() for aid, rec in proj.roster.agents.items()},
        "candidates": {cid: rec.to_dict() for cid, rec in proj.candidates.candidates.items()},
        "posts": [p.to_dict() for p in proj.shared_state.posts],
        "claims": {k: v.to_dict() for k, v in proj.shared_state.claims.items()},
        "hypotheses": {k: v.to_dict() for k, v in proj.shared_state.hypotheses.items()},
        # Read-only workspace + evaluation views for protocols whose completion depends on
        # integration commits or smoke checks (blackboard collaboration, M9-T2).
        "trees": {tid: dict(t) for tid, t in proj.workspace.trees.items()},
        "workspace_initialized": proj.workspace.base_sha is not None or bool(proj.workspace.trees),
        "evaluations": {eid: dict(rec) for eid, rec in proj.evaluation.results.items()},
    }


class InteractionProtocolEngine:
    """Runs the active interaction plugin per run, translating pure Effects through CommandBus.

    Invariants (arch_summary.md §3.2, §5.1, §9, §10.4):
    - Plugins receive an immutable `ReadOnlyPluginContext` and return only `Effects`.
    - `AgentDirective` translates to `agent.send` dispatched through `CommandBus`.
    - `Emit` translates to `CommandBus.record_plugin_event(...)` (bus-only write path).
    - `ProposedPrimitive` is recorded and optionally dispatched as a `PROPOSAL` via `CommandBus`.
    """

    def __init__(
        self,
        bus: CommandBus,
        plugin_registry: PluginRegistry,
        *,
        scheduler: KernelScheduler | None = None,
        dispatch_proposals: bool = False,
    ) -> None:
        self._bus = bus
        self._registry = plugin_registry
        self._scheduler = scheduler
        self._dispatch_proposals = dispatch_proposals
        self._active_plugins: dict[RunId, PluginInterface] = {}
        self._active_configs: dict[RunId, dict[str, Any]] = {}
        self._proposals: dict[RunId, list[ProposedPrimitive]] = {}
        self._deactivation_results: dict[RunId, list[Any]] = {}
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}

        self._bus.register_handler("interaction.switch", self._handle_switch)
        self._bus.register_handler("interaction.show", self._handle_show)
        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(self._on_committed_event)
        else:
            self._unsubscribe = self._bus.subscribe(self._on_committed_event)

    def close(self) -> None:
        """Detach event subscription from CommandBus."""
        self._unsubscribe()

    def active_plugin(self, run_id: RunId) -> PluginInterface | None:
        return self._active_plugins.get(run_id)

    def recorded_proposals(self, run_id: RunId) -> tuple[ProposedPrimitive, ...]:
        return tuple(self._proposals.get(run_id, ()))

    def deactivation_results(self, run_id: RunId) -> tuple[Any, ...]:
        return tuple(self._deactivation_results.get(run_id, ()))

    def brief_for(self, run_id: RunId, agent_id: str) -> dict[str, Any]:
        """Return the live pulled phase contract for `(run_id, agent_id)` (BACKLOG-1 §C)."""
        self._bus.ensure_hydrated(run_id)
        proj = self._bus.state_store.projections(run_id)
        active_agents = sorted(
            aid
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        )
        peers = [aid for aid in active_agents if aid != agent_id]
        protocol = proj.run_state.interaction_protocol or ""
        phase = str(proj.run_state.current_phase_id or "")
        topology = proj.topology.graph

        plugin = self._active_plugins.get(run_id)
        if plugin is None and protocol:
            plugin = self._registry.get(PluginKind.INTERACTION, protocol)

        brief_payload: dict[str, Any] = {}
        brief_fn = getattr(plugin, "brief_for", None) if plugin is not None else None
        if callable(brief_fn):
            ctx = self._make_context(run_id)
            cfg = self._active_configs.get(run_id, {})
            raw = brief_fn(ctx, agent_id, cfg)
            if isinstance(raw, Mapping):
                brief_payload = dict(raw)

        default_text = "\n".join(
            [
                f"Phase: {protocol or 'active'} (topology: {topology}).",
                "Inspect current state via `run_snapshot`, contribute via MCP tools, "
                "and end your turn so peer updates arrive.",
            ]
        )
        text = str(brief_payload.get("text") or default_text).strip()
        if topology == "hierarchy":
            roots = {
                str(aid)
                for aid, role in proj.topology.roles.items()
                if role in {"root", "lead", "orchestrator", "hub"}
            }
            parents = proj.topology.spec.get("parents")
            if isinstance(parents, Mapping):
                child_ids = {str(k) for k in parents}
                for p in parents.values():
                    if isinstance(p, str) and p.strip() and p not in child_ids:
                        roots.add(p.strip())
            if agent_id not in roots:
                text = (
                    f"{text}\n"
                    "Hierarchy rules: post/claim work on topic 'task' only (do not invent custom "
                    "topics or review sibling candidates); omit tree_id when publishing without "
                    "a workspace tree."
                )

        # Layer 4 (SwarmGenome surface): apply per-interaction `brief_overrides` & `nudge_template`
        # from the active interaction config or latest approved/proposed config.
        active_cfg = self._active_configs.get(run_id) or {}
        latest_cfg = proj.control.latest_config
        cfg_int = latest_cfg.interaction_config if latest_cfg is not None else {}
        pol_cfg = proj.control.control_policy_config
        surf_cfg = pol_cfg.get("surface_config") if isinstance(pol_cfg, Mapping) else None
        raw_overrides: Mapping[str, Any] = {}
        for candidate_map in (
            surf_cfg.get("brief_overrides") if isinstance(surf_cfg, Mapping) else None,
            cfg_int.get("brief_overrides") if isinstance(cfg_int, Mapping) else None,
            active_cfg.get("brief_overrides") if isinstance(active_cfg, Mapping) else None,
        ):
            if isinstance(candidate_map, Mapping) and candidate_map:
                raw_overrides = candidate_map
        brief_override = (
            str(raw_overrides.get(protocol)).strip()
            if protocol and raw_overrides.get(protocol) not in (None, "")
            else None
        )
        if brief_override:
            text = f"{text}\n\n{brief_override}"

        nudge_template: str | None = None
        for candidate_nudge in (
            surf_cfg.get("nudge_template") if isinstance(surf_cfg, Mapping) else None,
            cfg_int.get("nudge_template") if isinstance(cfg_int, Mapping) else None,
            active_cfg.get("nudge_template") if isinstance(active_cfg, Mapping) else None,
        ):
            if isinstance(candidate_nudge, str) and candidate_nudge.strip():
                nudge_template = candidate_nudge.strip()

        required_outputs = list(brief_payload.get("required_outputs") or ())
        candidates_summary = [
            {
                "candidate_id": cid,
                "author_id": rec.author_id,
                "current_revision": rec.current_revision,
            }
            for cid, rec in sorted(proj.candidates.candidates.items())
        ]
        result: dict[str, Any] = {
            "run_id": str(run_id),
            "agent_id": agent_id,
            "at_seq": proj.at_seq,
            "phase": phase,
            "protocol": protocol,
            "topology": topology,
            "peers": peers,
            "required_outputs": required_outputs,
            "candidates": candidates_summary,
            "text": text,
        }
        if brief_override:
            result["brief_override"] = brief_override
        if nudge_template:
            result["nudge_template"] = nudge_template
        roster_rec = proj.roster.agents.get(agent_id)
        role = proj.topology.roles.get(agent_id) or (
            roster_rec.role if roster_rec is not None else None
        )
        if role:
            result["role"] = role
        parents_spec = proj.topology.spec.get("parents")
        if isinstance(parents_spec, Mapping) and parents_spec:
            parent = parents_spec.get(agent_id)
            if parent is not None:
                result["parent"] = str(parent)
            children = sorted(str(c) for c, p in parents_spec.items() if str(p) == agent_id)
            if children:
                result["children"] = children
        hub_spec = proj.topology.spec.get("hub")
        if hub_spec is not None:
            result["hub"] = str(hub_spec)
        if "pending_reviews" in brief_payload:
            result["pending_reviews"] = list(brief_payload["pending_reviews"])
        for extra_key in ("delegator", "open_tasks", "claimed_tasks", "resolved_tasks"):
            if extra_key in brief_payload:
                result[extra_key] = brief_payload[extra_key]
        return result

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _arm_interaction_clock(self, run_id: RunId, config: Mapping[str, Any]) -> None:
        """(Re)arm the periodic protocol clock when the config asks for one (arch §17.3)."""
        self._disarm_interaction_clock(run_id)
        interval = config.get("clock_interval_seconds")
        if self._scheduler is None or isinstance(interval, bool):
            return
        if not isinstance(interval, (int, float)) or interval <= 0:
            return
        self._scheduler.schedule_timer(
            run_id,
            timer_id=_INTERACTION_CLOCK_TIMER_ID,
            kind=INTERACTION_CLOCK_TIMER_KIND,
            delay_seconds=float(interval),
            interval_seconds=float(interval),
        )

    def _disarm_interaction_clock(self, run_id: RunId) -> None:
        if self._scheduler is not None:
            self._scheduler.cancel_timer(_INTERACTION_CLOCK_TIMER_ID, run_id=run_id)

    def _make_context(self, run_id: RunId) -> ReadOnlyPluginContext:
        proj = self._bus.state_store.projections(run_id)
        return ReadOnlyPluginContext(
            run_id=run_id,
            phase_id=proj.run_state.current_phase_id,
            clock=self._bus.clock,
            state=_build_plugin_state_view(proj),
        )

    def _handle_switch(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        protocol = str(params["protocol"])
        plugin = self._registry.get(PluginKind.INTERACTION, protocol)
        if plugin is None:
            known = sorted(self._registry.ids_by_kind(PluginKind.INTERACTION))
            return _reject(
                ctx,
                reason=f"Unknown interaction protocol '{protocol}' (registered: {known})",
                error_code="unknown_interaction_protocol",
            )

        raw_config = params.get("config")
        config: dict[str, Any] = dict(raw_config) if isinstance(raw_config, Mapping) else {}
        config_err = _validate_config_against_schema(config, plugin.config_schema)
        if config_err is not None:
            return _reject(ctx, reason=config_err, error_code="invalid_plugin_config")

        payload: dict[str, Any] = {
            "protocol": protocol,
            "plugin_version": plugin.version,
        }
        if "preserve_competing" in params:
            payload["preserve_competing"] = bool(params["preserve_competing"])
        if config:
            payload["config"] = config

        return HandlerOutput(
            events=(EmittedEvent(event_type="interaction.switched", payload=payload),),
            result={
                "protocol": protocol,
                "plugin_version": plugin.version,
                "config": config,
            },
        )

    def _handle_show(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        plugin = self._active_plugins.get(run_id)
        return HandlerOutput(
            events=(),
            result={
                "protocol": proj.run_state.interaction_protocol,
                "plugin_version": plugin.version if plugin is not None else None,
                "config": dict(self._active_configs.get(run_id, {})),
            },
        )

    def _apply_effects(
        self,
        run_id: RunId,
        plugin: PluginInterface,
        effects: tuple[Effect, ...],
        *,
        trigger_event: Event,
    ) -> None:
        plugin_actor = Actor(kind=ActorKind.POLICY, id=f"interaction:{plugin.id}")
        proj = self._bus.state_store.projections(run_id)
        active_agents = {
            aid
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        }

        for effect in effects:
            if isinstance(effect, AgentDirective):
                target_id = str(effect.to)
                if target_id not in active_agents:
                    continue
                rec = proj.roster.agents.get(target_id)
                is_tier_a = bool(
                    rec is not None
                    and rec.resolved_settings is not None
                    and rec.resolved_settings.mcp_enabled
                )
                text = (
                    self._render_tier_a_nudge(run_id, plugin, effect, trigger_event)
                    if is_tier_a
                    else effect.text
                )
                env_id, cmd_id = self._next_cmd_ids(run_id, "dir")
                self._bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=run_id,
                        actor=plugin_actor,
                        mode=PrimitiveMode.COMMAND,
                        primitive="agent.send",
                        params={"agent_id": target_id, "text": text},
                        cause=trigger_event.event_id,
                    )
                )
            elif isinstance(effect, Emit):
                self._bus.record_plugin_event(
                    run_id,
                    event_type=effect.event_type,
                    payload=effect.payload,
                    actor=plugin_actor,
                    cause=trigger_event.event_id,
                    phase_id=proj.run_state.current_phase_id,
                )
            elif isinstance(effect, ProposedPrimitive):
                self._proposals.setdefault(run_id, []).append(effect)
                if self._dispatch_proposals:
                    env_id, cmd_id = self._next_cmd_ids(run_id, "prop")
                    self._bus.dispatch(
                        Envelope(
                            envelope_id=env_id,
                            command_id=cmd_id,
                            run_id=run_id,
                            actor=plugin_actor,
                            mode=PrimitiveMode.PROPOSAL,
                            primitive=effect.primitive.name,
                            params=dict(effect.primitive.params),
                            cause=effect.cause or trigger_event.event_id,
                            justification=effect.justification,
                        )
                    )
            elif isinstance(effect, Done):
                self._deactivation_results.setdefault(run_id, []).append(effect.result)

    def _render_tier_a_nudge(
        self,
        run_id: RunId,
        plugin: PluginInterface,
        effect: AgentDirective,
        trigger_event: Event,
    ) -> str:
        """Concise Tier A nudge pointing MCP-enabled agents at `swarmh_brief` (BACKLOG-1 §C)."""
        del run_id
        meta = effect.metadata
        if trigger_event.type == "candidate.published":
            cid = str(trigger_event.payload.get("candidate_id") or "")
            rev = trigger_event.payload.get("revision")
            author = str(trigger_event.payload.get("author_id") or "")
            return (
                f"[interaction: {plugin.id}] New revision published: `{cid}` rev={rev} by "
                f"'{author}'. Call `swarmh_brief` or record your stance via "
                "`candidate_approve` / `candidate_object`, then end your turn."
            )
        if trigger_event.type == "candidate.objected":
            cid = str(meta.get("candidate_id") or trigger_event.payload.get("candidate_id") or "")
            rev = meta.get("revision", trigger_event.payload.get("revision"))
            objector = str(
                meta.get("objector_id")
                or trigger_event.payload.get("objector_id")
                or trigger_event.actor.id
            )
            reason = str(trigger_event.payload.get("reason") or "").strip()
            detail = f": {reason}" if reason else ""
            return (
                f"[interaction: {plugin.id}] Agent '{objector}' objected to `{cid}` rev={rev}"
                f"{detail}. Address the feedback, publish a new revision via `candidate_publish`, "
                "and end your turn."
            )
        if trigger_event.type == "blackboard.posted" and meta.get("task_posted"):
            task_id = str(meta.get("task_id") or "")
            author = str(trigger_event.payload.get("author_id") or "")
            return (
                f"[interaction: {plugin.id}] New delegated task `{task_id}` posted by "
                f"'{author}'. Call `swarmh_brief` to view open tasks, claim one with "
                "`blackboard_claim`, resolve with `candidate_publish`, then end your turn."
            )
        if meta.get("clock"):
            return (
                f"[interaction: {plugin.id}] Clock reminder: call `swarmh_brief` to check "
                "pending actions, act via MCP tools, then end your turn."
            )
        return (
            f"[interaction: {plugin.id}] Phase active: call `swarmh_brief` for your required "
            "MCP tool outputs, act, then end your turn so peer updates arrive."
        )

    def restore(self, run_id: RunId) -> str | None:
        """Re-activate the run's interaction plugin after a daemon restart (M6-T5, ADR 0013).

        Activation and the events since the last `interaction.switched` are replayed into the
        plugin to rebuild its bookkeeping; their effects are discarded because they were applied
        before the crash. The interaction clock is re-armed.
        """
        events = self._bus.event_log.events(run_id)
        if any(e.type == "run.terminated" for e in events):
            return None
        switches = [e for e in events if e.type == "interaction.switched"]
        if not switches:
            return None
        last = switches[-1]
        plugin = self._registry.get(PluginKind.INTERACTION, str(last.payload["protocol"]))
        if plugin is None:
            return None
        raw_cfg = last.payload.get("config")
        cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
        self._active_plugins[run_id] = plugin
        self._active_configs[run_id] = cfg
        ctx = self._make_context(run_id)
        validate_plugin_effects(plugin.on_activate(ctx, cfg))
        for ev in events:
            if ev.seq <= last.seq or ev.type in {
                "phase.exit_condition_met",
                "agent.directive.sent",
            }:
                continue
            validate_plugin_effects(plugin.on_event(ctx, ev))
        self._arm_interaction_clock(run_id, cfg)
        return plugin.id

    def _on_committed_event(self, event: Event) -> None:
        # Ignore self-generated directive/exit events to avoid feedback loops.
        if event.type in {"phase.exit_condition_met", "agent.directive.sent"}:
            return

        run_id = event.run_id
        if event.type == "interaction.switched":
            protocol = str(event.payload["protocol"])
            plugin = self._registry.get(PluginKind.INTERACTION, protocol)
            if plugin is None:
                return

            prev = self._active_plugins.get(run_id)
            if prev is not None:
                deact_ctx = self._make_context(run_id)
                deact_effects = validate_plugin_effects(prev.on_deactivate(deact_ctx))
                self._apply_effects(run_id, prev, deact_effects, trigger_event=event)

            raw_cfg = event.payload.get("config")
            cfg = dict(raw_cfg) if isinstance(raw_cfg, Mapping) else {}
            self._active_plugins[run_id] = plugin
            self._active_configs[run_id] = cfg

            self._arm_interaction_clock(run_id, cfg)

            act_ctx = self._make_context(run_id)
            act_effects = validate_plugin_effects(plugin.on_activate(act_ctx, cfg))
            self._apply_effects(run_id, plugin, act_effects, trigger_event=event)
            return

        if event.type == "run.terminated":
            self._disarm_interaction_clock(run_id)

        active = self._active_plugins.get(run_id)
        if active is None:
            return

        ev_ctx = self._make_context(run_id)
        ev_effects = validate_plugin_effects(active.on_event(ev_ctx, event))
        self._apply_effects(run_id, active, ev_effects, trigger_event=event)


__all__ = ["InteractionProtocolEngine"]
