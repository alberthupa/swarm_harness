"""Module tests for ControlPolicyEngine: bus-only dispatch, AuthorityGuard, cooldowns (M5-T3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    AgentDirective,
    AgentId,
    CommandId,
    CommandStatus,
    Effects,
    Envelope,
    EnvelopeId,
    Event,
    PluginContext,
    PluginError,
    PluginKind,
    Primitive,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, KernelScheduler, PluginRegistry
from swarm_harness.core.planes.control.policy_engine import ControlPolicyEngine
from swarm_harness.plugins.policy import create_builtin_policy_plugins


def _env(
    run_id: RunId,
    seq: int,
    actor: Actor,
    primitive: str,
    params: dict[str, Any],
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{run_id}_{seq:04d}"),
        command_id=CommandId(f"cmd_{run_id}_{seq:04d}"),
        run_id=run_id,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_policy_engine_routes_proposals_through_bus_and_obeys_authority_guard() -> None:
    registry = PluginRegistry(create_builtin_policy_plugins())
    bus = CommandBus()
    scheduler = KernelScheduler(bus, auto_phase_transitions=False)
    engine = ControlPolicyEngine(bus, registry, scheduler=scheduler)
    user = Actor(kind=ActorKind.USER, id="albert")

    # 1. Autonomous run: policy proposals auto-apply through CommandBus.
    run_auto = RunId("run_pol_auto")
    bus.dispatch(
        _env(run_auto, 1, user, "run.create", {"aim": "Auto test", "approval_mode": "autonomous"})
    )
    engine.activate_policy(run_auto, "rule_table")
    bus.record_plugin_event(
        run_auto,
        event_type="phase.exit_condition_met",
        payload={"protocol": "independent_exploration", "reason": "done"},
        actor=Actor(kind=ActorKind.POLICY, id="interaction:independent_exploration"),
    )

    proj_auto = bus.state_store.projections(run_auto)
    assert proj_auto.topology.graph == "blackboard"
    assert proj_auto.run_state.interaction_protocol == "peer_review"
    history_auto = engine.dispatch_history(run_auto)
    assert [h.primitive for h in history_auto] == ["topology.reconfigure", "interaction.switch"]
    assert all(h.reply.status is CommandStatus.ACCEPTED for h in history_auto)

    # 2. Supervised run: structural proposals queue as PENDING_APPROVAL (AuthorityGuard enforced).
    run_sup = RunId("run_pol_sup")
    bus.dispatch(
        _env(run_sup, 1, user, "run.create", {"aim": "Sup test", "approval_mode": "supervised"})
    )
    engine.activate_policy(run_sup, "rule_table")
    bus.record_plugin_event(
        run_sup,
        event_type="phase.exit_condition_met",
        payload={"protocol": "independent_exploration", "reason": "done"},
        actor=Actor(kind=ActorKind.POLICY, id="interaction:independent_exploration"),
    )

    proj_sup = bus.state_store.projections(run_sup)
    assert proj_sup.topology.graph is None  # Did NOT mutate without approval!
    assert len(proj_sup.run_state.pending_approvals) == 2
    history_sup = engine.dispatch_history(run_sup)
    assert all(h.reply.status is CommandStatus.PENDING_APPROVAL for h in history_sup)

    # 3. Dimension lock: locked topology denies policy even in autonomous mode.
    run_lock = RunId("run_pol_lock")
    bus.dispatch(
        _env(run_lock, 1, user, "run.create", {"aim": "Lock test", "approval_mode": "autonomous"})
    )
    bus.dispatch(_env(run_lock, 2, user, "lock.set", {"dimension": "topology", "reason": "pinned"}))
    engine.activate_policy(run_lock, "rule_table")
    bus.record_plugin_event(
        run_lock,
        event_type="phase.exit_condition_met",
        payload={"protocol": "independent_exploration", "reason": "done"},
        actor=Actor(kind=ActorKind.POLICY, id="interaction:independent_exploration"),
    )
    hist_lock = engine.dispatch_history(run_lock)
    assert hist_lock[0].primitive == "topology.reconfigure"
    assert hist_lock[0].reply.status is CommandStatus.REJECTED
    assert hist_lock[0].reply.error_code == "dimension_locked"

    # 4. Hybrid agent proposal passes through CommandBus under AuthorityGuard.
    reply = engine.submit_agent_proposal(
        run_auto,
        agent_id="ada",
        primitive=Primitive(name="interaction.switch", params={"protocol": "deliberation"}),
        justification="Need deeper debate",
    )
    assert reply.status is CommandStatus.ACCEPTED
    assert bus.state_store.projections(run_auto).run_state.interaction_protocol == "deliberation"

    engine.close()
    scheduler.close()


@pytest.mark.module
def test_policy_engine_rejects_impure_non_proposal_effect_from_policy_plugin() -> None:
    class _BadPolicyPlugin:
        @property
        def id(self) -> str:
            return "bad_policy"

        @property
        def version(self) -> str:
            return "0.1.0"

        @property
        def kind(self) -> PluginKind:
            return PluginKind.CONTROL_POLICY

        @property
        def config_schema(self) -> Mapping[str, Any]:
            return {"type": "object"}

        def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
            return (AgentDirective(to=AgentId("ada"), text="Illegal direct directive"),)

        def on_event(self, ctx: PluginContext, event: Event) -> Effects:
            return ()

        def on_deactivate(self, ctx: PluginContext) -> Effects:
            return ()

    registry = PluginRegistry([_BadPolicyPlugin()])
    bus = CommandBus()
    engine = ControlPolicyEngine(bus, registry)
    with pytest.raises(PluginError, match="only ProposedPrimitive is allowed"):
        engine.activate_policy(RunId("run_bad_pol"), "bad_policy")
    engine.close()
