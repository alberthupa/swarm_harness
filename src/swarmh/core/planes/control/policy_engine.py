"""Control-plane ControlPolicyEngine: runs control policies strictly via CommandBus (M5-T3)."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    Done,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PluginError,
    PluginInterface,
    PluginKind,
    Primitive,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    RunProjectionSet,
    parse_agent_state,
)
from swarmh.core.kernel import (
    CommandBus,
    KernelScheduler,
    PluginRegistry,
    ReadOnlyPluginContext,
    internal_command_ids,
    validate_plugin_effects,
)


def _build_policy_state_view(proj: RunProjectionSet) -> dict[str, Any]:
    active_agents = sorted(
        aid
        for aid, rec in proj.roster.agents.items()
        if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
    )
    latest_dec = proj.control.latest_decision
    return {
        "run_id": str(proj.run_id),
        "at_seq": proj.at_seq,
        "aim": proj.run_state.aim,
        "status": proj.run_state.status,
        "approval_mode": proj.run_state.approval_mode.value,
        "current_phase_id": (
            str(proj.run_state.current_phase_id)
            if proj.run_state.current_phase_id is not None
            else None
        ),
        "topology": proj.topology.graph,
        "interaction_protocol": proj.run_state.interaction_protocol,
        "decision_protocol": proj.run_state.decision_protocol,
        "selected_candidate_id": proj.run_state.selected_candidate_id,
        "active_agents": active_agents,
        "roster": {
            aid: {
                "harness": rec.harness,
                "model": rec.model,
                "effort": rec.effort,
                "cwd": (str(rec.options["cwd"]) if rec.options.get("cwd") is not None else None),
                "status": rec.status,
                "health": rec.health,
                "limit_fallbacks": (
                    list(rec.capability_descriptor.limits.fallbacks)
                    if rec.capability_descriptor is not None
                    else None
                ),
            }
            for aid, rec in sorted(proj.roster.agents.items())
        },
        "pairing_health": {
            key: str(proj.health.results[cid]["verdict"])
            for key, cid in sorted(proj.health.latest_by_pairing.items())
            if cid in proj.health.results
        },
        "candidates": {cid: rec.to_dict() for cid, rec in proj.candidates.candidates.items()},
        "phases": [p.to_dict() for p in proj.control.phases],
        "decisions": [d.to_dict() for d in proj.control.decisions],
        "latest_decision_accepted": latest_dec.accepted if latest_dec is not None else False,
        "approved_objective_revision": proj.control.approved_objective_revision,
        "evaluators": [dict(e) for e in proj.evaluation.evaluators],
        "evaluations": {k: dict(v) for k, v in proj.evaluation.results.items()},
        "latest_eval_id": proj.evaluation.latest_eval_id,
        "checkpoints": {k: dict(v) for k, v in proj.evaluation.checkpoints.items()},
        "pending_checkpoints": {k: dict(v) for k, v in proj.evaluation.pending_checkpoints.items()},
        "latest_checkpoint_id": proj.evaluation.latest_checkpoint_id,
        "workspace_trees": {
            tid: rec.get("head_sha") for tid, rec in sorted(proj.workspace.trees.items())
        },
        "budget": proj.budget.to_dict(),
    }


@dataclass(frozen=True, slots=True)
class PolicyDispatchRecord:
    """Audit record of one proposed primitive dispatched by ControlPolicyEngine."""

    policy_id: str
    primitive: str
    params: Mapping[str, Any]
    reply: CommandReply
    suppressed_by_cooldown: bool = False


class ControlPolicyEngine:
    """Runs active CONTROL_POLICY plugins, routing every proposal strictly through CommandBus.

    Invariants (arch_summary.md §3.2, §9, §11.3):
    - Control policy plugins receive a deep-frozen `ReadOnlyPluginContext` and may ONLY emit
      `ProposedPrimitive` effects (plus `Done` on deactivate). Any other effect is rejected.
    - Policy NEVER mutates state directly; every proposal is submitted as a `PROPOSAL` envelope
      through `CommandBus`, subject to `AuthorityGuard` (approval modes, locks, budget).
    - Anti-thrash cooldowns (`cooldown_seqs`) are enforced by the engine/guard, not the plugin.
    """

    def __init__(
        self,
        bus: CommandBus,
        plugin_registry: PluginRegistry,
        *,
        scheduler: KernelScheduler | None = None,
        cooldown_seqs: int = 0,
        auto_activate_from_config: bool = True,
    ) -> None:
        self._bus = bus
        self._registry = plugin_registry
        self._scheduler = scheduler
        self._cooldown_seqs = max(0, int(cooldown_seqs))
        self._auto_activate_from_config = auto_activate_from_config

        self._active_plugins: dict[RunId, PluginInterface] = {}
        self._active_configs: dict[RunId, dict[str, Any]] = {}
        self._last_proposal_seq: dict[tuple[RunId, str], int] = {}
        self._dispatch_history: dict[RunId, list[PolicyDispatchRecord]] = {}
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}

        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(self._on_event)
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    def close(self) -> None:
        """Detach event subscription."""
        self._unsubscribe()

    def active_plugin(self, run_id: RunId) -> PluginInterface | None:
        return self._active_plugins.get(run_id)

    def dispatch_history(self, run_id: RunId) -> tuple[PolicyDispatchRecord, ...]:
        return tuple(self._dispatch_history.get(run_id, ()))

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
            state=_build_policy_state_view(proj),
        )

    def activate_policy(
        self,
        run_id: RunId,
        policy_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> PluginInterface:
        """Activate a registered CONTROL_POLICY plugin for `run_id`."""
        plugin = self._registry.require(PluginKind.CONTROL_POLICY, policy_id)
        prev = self._active_plugins.get(run_id)
        if prev is not None:
            deact_effects = validate_plugin_effects(prev.on_deactivate(self._make_context(run_id)))
            self._assert_policy_effects_only(prev, deact_effects, allow_done=True)

        cfg = dict(config) if config is not None else {}
        self._active_plugins[run_id] = plugin
        self._active_configs[run_id] = cfg
        act_effects = validate_plugin_effects(plugin.on_activate(self._make_context(run_id), cfg))
        self._assert_policy_effects_only(plugin, act_effects, allow_done=False)
        self._dispatch_proposals(run_id, plugin, act_effects, cause=None)
        return plugin

    def restore(self, run_id: RunId) -> str | None:
        """Re-activate the control policy after a restart and warm-replay its inputs (ADR 0013).

        Effects are discarded: they were proposed (and committed or rejected) before the crash.
        Replaying rebuilds per-run bookkeeping such as phase-script progress and ladder rungs.
        """
        events = self._bus.event_log.events(run_id)
        if any(e.type == "run.terminated" for e in events):
            return None
        proj = self._bus.state_store.projections(run_id)
        policy_id = proj.control.control_policy
        if policy_id is None:
            return None
        plugin = self._registry.get(PluginKind.CONTROL_POLICY, policy_id)
        if plugin is None:
            return None
        started = [e.seq for e in events if e.type == "phase.started"]
        if not started:
            return None
        cfg = dict(proj.control.control_policy_config)
        self._active_plugins[run_id] = plugin
        self._active_configs[run_id] = cfg
        ctx = self._make_context(run_id)
        validate_plugin_effects(plugin.on_activate(ctx, cfg))
        for ev in events:
            if ev.seq <= started[0] or ev.type in {
                "primitive.rejected",
                "primitive.pending_approval",
            }:
                continue
            validate_plugin_effects(plugin.on_event(ctx, ev))
        return plugin.id

    def _assert_policy_effects_only(
        self,
        plugin: PluginInterface,
        effects: tuple[Any, ...],
        *,
        allow_done: bool,
    ) -> None:
        for eff in effects:
            if isinstance(eff, ProposedPrimitive):
                continue
            if allow_done and isinstance(eff, Done):
                continue
            msg = (
                f"Control policy plugin '{plugin.id}' returned forbidden effect "
                f"'{type(eff).__name__}' (only ProposedPrimitive is allowed)"
            )
            raise PluginError(msg)

    def _dispatch_proposals(
        self,
        run_id: RunId,
        plugin: PluginInterface,
        effects: tuple[Any, ...],
        *,
        cause: EventId | None,
    ) -> tuple[CommandReply, ...]:
        policy_actor = Actor(kind=ActorKind.POLICY, id=f"policy:{plugin.id}")
        replies: list[CommandReply] = []
        current_seq = self._bus.state_store.projections(run_id).at_seq

        for eff in effects:
            if not isinstance(eff, ProposedPrimitive):
                continue
            prim_name = eff.primitive.name
            last_seq = self._last_proposal_seq.get((run_id, prim_name))
            if (
                self._cooldown_seqs > 0
                and last_seq is not None
                and (current_seq - last_seq) < self._cooldown_seqs
            ):
                continue

            self._last_proposal_seq[(run_id, prim_name)] = current_seq
            env_id, cmd_id = self._next_cmd_ids(run_id, "pol")
            reply = self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=run_id,
                    actor=policy_actor,
                    mode=PrimitiveMode.PROPOSAL,
                    primitive=prim_name,
                    params=dict(eff.primitive.params),
                    cause=eff.cause or cause,
                    justification=eff.justification,
                )
            )
            self._dispatch_history.setdefault(run_id, []).append(
                PolicyDispatchRecord(
                    policy_id=plugin.id,
                    primitive=prim_name,
                    params=dict(eff.primitive.params),
                    reply=reply,
                )
            )
            replies.append(reply)

        return tuple(replies)

    def submit_agent_proposal(
        self,
        run_id: RunId,
        *,
        agent_id: str,
        primitive: Primitive,
        justification: str | None = None,
        cause: EventId | None = None,
    ) -> CommandReply:
        """Route a swarm agent's control proposal through CommandBus under AuthorityGuard."""
        agent_actor = Actor(kind=ActorKind.SWARM_AGENT, id=agent_id)
        env_id, cmd_id = self._next_cmd_ids(run_id, "agprop")
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=agent_actor,
                mode=PrimitiveMode.PROPOSAL,
                primitive=primitive.name,
                params=dict(primitive.params),
                cause=cause,
                justification=justification,
            )
        )

    def _on_event(self, event: Event) -> None:
        run_id = event.run_id
        if event.type == "run.terminated":
            prev = self._active_plugins.pop(run_id, None)
            self._active_configs.pop(run_id, None)
            if prev is not None:
                validate_plugin_effects(prev.on_deactivate(self._make_context(run_id)))
            return

        if (
            self._auto_activate_from_config
            and event.type == "phase.started"
            and run_id not in self._active_plugins
        ):
            proj = self._bus.state_store.projections(run_id)
            policy_id = proj.control.control_policy
            if policy_id is not None and self._registry.get(PluginKind.CONTROL_POLICY, policy_id):
                self.activate_policy(run_id, policy_id, proj.control.control_policy_config)

        active = self._active_plugins.get(run_id)
        if active is None:
            return

        # Ignore bus rejection / pending bookkeeping events to avoid recursive feedback loops.
        if event.type in {"primitive.rejected", "primitive.pending_approval"}:
            return

        ctx = self._make_context(run_id)
        effects = validate_plugin_effects(active.on_event(ctx, event))
        self._assert_policy_effects_only(active, effects, allow_done=False)
        self._dispatch_proposals(run_id, active, effects, cause=event.event_id)


__all__ = ["ControlPolicyEngine", "PolicyDispatchRecord"]
