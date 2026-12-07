"""Module tests for LifecycleManager: termination, final report, clean shutdown (M5-T6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.harness_codex import CodexHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    FinalRunReport,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CompositeEffectDispatcher,
    KernelScheduler,
    ManualClock,
    PluginRegistry,
    ReportPersistEffectDispatcher,
    fold_events,
)
from swarm_harness.core.planes.control import (
    FINAL_REPORT_BLOB_KEY,
    DecisionEngine,
    LifecycleManager,
    ObjectiveManager,
)
from swarm_harness.core.planes.evaluation import EvaluationGateway
from swarm_harness.core.planes.execution import (
    AgentManager,
    MessageRouter,
    SharedStateService,
    TopologyService,
)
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
def test_terminate_accepted_enforces_truth_wins_stops_sessions_and_writes_report(
    tmp_path: Path,
) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
    )
    session_port = FakeSessionAdapter()
    clock = ManualClock()
    registry = PluginRegistry((*create_v1_topology_plugins(), *create_builtin_decision_plugins()))
    bus = CommandBus(storage=storage, clock=clock)
    scheduler = KernelScheduler(bus)
    agent_mgr = AgentManager(bus, session_port, drivers={"codex": driver}, attach_dispatcher=False)
    report_dispatcher = ReportPersistEffectDispatcher(storage)
    bus.set_effect_dispatcher(
        CompositeEffectDispatcher((agent_mgr.effect_dispatcher, report_dispatcher))
    )
    topo = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo)
    SharedStateService(bus, router)
    obj_mgr = ObjectiveManager(bus)
    dec_engine = DecisionEngine(bus, registry, scheduler=scheduler)
    LifecycleManager(bus)

    fake_eval = FakeEvaluatorAdapter(evaluator_id="eval:fake")
    fake_eval.set_candidate_outcome("cand-1", constraints_satisfied=True, composite=0.93)
    gateway = EvaluationGateway(bus, evaluators={"eval:fake": fake_eval}, scheduler=scheduler)

    run_id = RunId("run_term_acc")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")

    bus.dispatch(
        _env(run_id, 1, user, "run.create", {"aim": "Ship fix", "approval_mode": "autonomous"})
    )
    bus.dispatch(_env(run_id, 2, user, "objective.propose", {"statement": "Ship verified fix"}))
    bus.dispatch(
        _env(
            run_id,
            3,
            user,
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "truth_wins",
                "agents": [{"agent_id": "ada", "harness": "codex", "model": "default"}],
            },
        )
    )
    bus.dispatch(_env(run_id, 4, user, "topology.reconfigure", {"graph": "blackboard"}))
    bus.dispatch(_env(run_id, 5, user, "decision.switch", {"protocol": "truth_wins"}))
    bus.dispatch(
        _env(
            run_id,
            6,
            user,
            "agent.spawn",
            {
                "agent_id": "ada",
                "harness": "codex",
                "model": "default",
                "options": {"cwd": str(ws)},
            },
        )
    )
    assert len(session_port.list_sessions(run_id=run_id)) == 1
    assert len(agent_mgr.effect_dispatcher.active_leases) == 1

    bus.dispatch(
        _env(run_id, 7, ada, "candidate.publish", {"candidate_id": "cand-1", "summary": "Fix v1"})
    )

    # 1. Pause & resume + budget + status queries work cleanly.
    assert bus.dispatch(_env(run_id, 8, user, "run.pause", {"reason": "inspect"})).status is (
        CommandStatus.ACCEPTED
    )
    assert bus.state_store.projections(run_id).run_state.status == "paused"
    assert bus.dispatch(_env(run_id, 9, user, "run.resume", {"reason": "continue"})).status is (
        CommandStatus.ACCEPTED
    )
    assert bus.state_store.projections(run_id).run_state.status == "running"
    bus.dispatch(_env(run_id, 10, user, "budget.set", {"max_turns": 20, "max_cost_usd": 3.5}))
    bshow = bus.dispatch(_env(run_id, 11, user, "budget.show", {}))
    assert bshow.result["max_turns"] == 20
    assert bshow.result["max_cost_usd"] == 3.5

    # 2. Truth-wins hard gate blocks run.terminate(accepted) BEFORE independent evaluation!
    blocked = bus.dispatch(
        _env(
            run_id,
            12,
            user,
            "run.terminate",
            {"outcome": "accepted", "selected_candidate_id": "cand-1", "reason": "Premature"},
        )
    )
    assert blocked.status is CommandStatus.REJECTED
    assert blocked.error_code == "truth_invariant_violation"
    assert bus.state_store.projections(run_id).run_state.status == "running"

    # 3. Independent evaluation + decision unlocks run.terminate(accepted).
    bus.dispatch(_env(run_id, 13, user, "evaluation.request", {"category": "artifact"}))
    bus.dispatch(_env(run_id, 14, user, "decision.request", {}))
    term = bus.dispatch(
        _env(
            run_id,
            15,
            user,
            "run.terminate",
            {"outcome": "accepted", "reason": "Verified candidate accepted"},
        )
    )
    assert term.status is CommandStatus.ACCEPTED
    assert term.result["outcome"] == "accepted"
    assert term.result["selected_candidate_id"] == "cand-1"
    assert term.result["stopped_agents"] == ["ada"]

    # Clean shutdown: fake session stopped & removed, trust lease released, roster shows exited.
    assert session_port.list_sessions(run_id=run_id) == ()
    assert agent_mgr.effect_dispatcher.active_leases == {}
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == "terminated"
    assert proj.roster.agents["ada"].status == "exited"

    # Final report recorded in projection AND persisted as artifact blob.
    assert proj.control.final_report is not None
    report = FinalRunReport.from_dict(proj.control.final_report)
    assert report.outcome == "accepted"
    assert report.selected_candidate_id == "cand-1"
    assert report.roster_summary["ada"] == "exited"

    blob_bytes = storage.load_blob(run_id, FINAL_REPORT_BLOB_KEY)
    blob_report = json.loads(blob_bytes.decode("utf-8"))
    assert blob_report == report.to_dict()

    # Double termination is rejected.
    dup = bus.dispatch(_env(run_id, 16, user, "run.terminate", {"outcome": "aborted"}))
    assert dup.status is CommandStatus.REJECTED
    assert dup.error_code == "run_already_terminated"

    # run.status includes the final report.
    status_reply = bus.dispatch(_env(run_id, 17, user, "run.status", {}))
    assert status_reply.result["status"] == "terminated"
    assert status_reply.result["final_report"]["outcome"] == "accepted"

    # Full replay from SQLite log matches live projections identically.
    live_final = bus.state_store.projections(run_id)
    rebuilt = fold_events(run_id, storage.load_events(run_id))
    assert json.dumps(rebuilt.to_dict(), sort_keys=True) == json.dumps(
        live_final.to_dict(), sort_keys=True
    )

    gateway.close()
    dec_engine.close()
    obj_mgr.close()
    scheduler.close()
    storage.close()


@pytest.mark.module
@pytest.mark.parametrize("outcome", ["aborted", "budget_exhausted"])
def test_terminate_aborted_and_budget_exhausted_succeed_without_winner(outcome: str) -> None:
    bus = CommandBus()
    ObjectiveManager(bus)
    LifecycleManager(bus)
    run_id = RunId(f"run_term_{outcome}")
    user = Actor(kind=ActorKind.USER, id="albert")

    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": f"Test {outcome}"}))
    bus.dispatch(
        _env(run_id, 2, user, "escalate", {"reason": "Approaching limit", "severity": "warning"})
    )
    reply = bus.dispatch(
        _env(run_id, 3, user, "run.terminate", {"outcome": outcome, "reason": f"Done: {outcome}"})
    )
    assert reply.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == "terminated"
    assert proj.run_state.outcome == outcome
    assert proj.control.final_report is not None
    assert proj.control.final_report["outcome"] == outcome
    assert len(proj.control.escalations) == 1
