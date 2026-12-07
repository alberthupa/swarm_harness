"""Module tests for DecisionEngine: bus routing and core truth-wins invariant (M5-T4)."""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, KernelScheduler, PluginRegistry
from swarm_harness.core.planes.control.decision_engine import DecisionEngine
from swarm_harness.core.planes.execution.router import MessageRouter
from swarm_harness.core.planes.execution.shared_state import SharedStateService
from swarm_harness.core.planes.execution.topology import TopologyService
from swarm_harness.plugins.decision import create_builtin_decision_plugins
from swarm_harness.plugins.topology import create_v1_topology_plugins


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
def test_decision_engine_enforces_truth_wins_invariant_at_core_and_plugin() -> None:
    registry = PluginRegistry((*create_v1_topology_plugins(), *create_builtin_decision_plugins()))
    bus = CommandBus()
    scheduler = KernelScheduler(bus, auto_phase_transitions=False)
    topo_svc = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo_svc)
    SharedStateService(bus, router)
    engine = DecisionEngine(bus, registry, scheduler=scheduler)

    # Register a minimal evaluation.completed handler for this control-plane module test
    # (full EvaluationGateway arrives in M5-T5).
    from swarm_harness.core.kernel import CommandContext, EmittedEvent, HandlerOutput

    def _stub_eval_completed(ctx: CommandContext) -> HandlerOutput:
        p = dict(ctx.envelope.params)
        p["evaluator_id"] = "eval:independent"
        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.completed", payload=p),),
            result=p,
        )

    bus.register_handler("evaluation.completed", _stub_eval_completed)

    run_id = RunId("run_dec_engine")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    eval_svc = Actor(kind=ActorKind.SERVICE, id="evaluator_service")

    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "Truth test"}))
    bus.dispatch(_env(run_id, 2, user, "topology.reconfigure", {"graph": "blackboard"}))
    bus.dispatch(_env(run_id, 3, user, "decision.switch", {"protocol": "truth_wins"}))
    bus.dispatch(
        _env(run_id, 4, ada, "candidate.publish", {"candidate_id": "cand-1", "summary": "Fix"})
    )

    # 1. Direct attempt to forge decision.result(selected="cand-1") without eval -> REJECTED!
    forged = bus.dispatch(
        _env(
            run_id,
            5,
            user,
            "decision.result",
            {"selected_candidate_id": "cand-1", "rationale": "Trust me"},
        )
    )
    assert forged.status is CommandStatus.REJECTED
    assert forged.error_code == "truth_invariant_violation"

    # 2. Request decision via plugin with no eval -> completes with accepted=False.
    req1 = bus.dispatch(_env(run_id, 6, user, "decision.request", {}))
    assert req1.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert len(proj.control.decisions) == 1
    assert proj.control.decisions[-1].accepted is False
    assert proj.control.decisions[-1].selected_candidate_id is None

    # 3. Record independent evaluation with constraints_satisfied == True -> accepted!
    bus.dispatch(
        _env(
            run_id,
            7,
            eval_svc,
            "evaluation.completed",
            {
                "eval_id": "eval_ind_1",
                "category": "artifact",
                "at_seq": proj.at_seq,
                "artifact": {
                    "scores": {"cand-1": {"composite": 0.91}},
                    "constraints_satisfied": {"cand-1": True},
                },
            },
        )
    )
    req2 = bus.dispatch(_env(run_id, 8, user, "decision.request", {}))
    assert req2.status is CommandStatus.ACCEPTED
    proj2 = bus.state_store.projections(run_id)
    assert len(proj2.control.decisions) == 2
    latest = proj2.control.decisions[-1]
    assert latest.accepted is True
    assert latest.selected_candidate_id == "cand-1"
    assert latest.verified_by_eval_id == "eval_ind_1"

    engine.close()
    scheduler.close()
