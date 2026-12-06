"""Module tests for InteractionProtocolEngine driving all 3 plugins via CommandBus (M4-T5)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from swarm_harness.adapters.session_fake import (
    FakeSessionAdapter,
    default_fake_capability_descriptor,
)
from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    HarnessCapabilityDescriptor,
    HarnessLaunchRequest,
    PrimitiveMode,
    ResolvedLaunchPlan,
    ResolvedLaunchSettings,
    RunId,
    SessionSpawnSpec,
    TrustLease,
    TrustReconciliationReport,
)
from swarm_harness.core.kernel import CommandBus, PluginRegistry
from swarm_harness.core.planes.execution import (
    AgentManager,
    InteractionProtocolEngine,
    MessageRouter,
    SharedStateService,
    TopologyService,
)
from swarm_harness.plugins.interaction import create_builtin_interaction_plugins
from swarm_harness.plugins.topology import create_v1_topology_plugins


class _SimpleDriver:
    def __init__(self) -> None:
        self._desc = default_fake_capability_descriptor("fake")

    @property
    def harness_id(self) -> str:
        return "fake"

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._desc

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        model = request.model or "fake-model-default"
        argv = ("fake-cli", "--model", model)
        resolved = ResolvedLaunchSettings(
            harness="fake",
            harness_version=self._desc.harness_version,
            provider="fake",
            requested_model=model,
            resolved_model=model,
            argv=argv,
        )
        return ResolvedLaunchPlan(
            spawn_spec=SessionSpawnSpec(
                run_id=request.run_id,
                agent_id=request.agent_id,
                harness="fake",
                argv=argv,
                resolved_settings=resolved,
                capability_descriptor=self._desc,
            ),
            resolved_settings=resolved,
            capability_descriptor=self._desc,
        )

    def setup_trust(self, *, run_id: RunId, agent_id: str, workspace_path: str) -> TrustLease:
        return TrustLease(
            lease_id=f"lease_{agent_id}",
            harness="fake",
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
            owner_pid=1,
        )

    def teardown_trust(self, lease: TrustLease) -> None:
        _ = lease

    def reconcile_trust(
        self, *, active_run_ids: Sequence[RunId] | None = None
    ) -> TrustReconciliationReport:
        _ = active_run_ids
        return TrustReconciliationReport()


def _cmd(
    run_id: RunId,
    cmd_id: str,
    actor: Actor,
    primitive: str,
    params: dict[str, object],
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{cmd_id}"),
        command_id=CommandId(cmd_id),
        run_id=run_id,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_interaction_engine_switches_protocols_delivers_directives_and_emits_exit_conditions() -> (
    None
):
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=InMemoryStorageAdapter())
    registry = PluginRegistry(
        (*create_v1_topology_plugins(), *create_builtin_interaction_plugins())
    )
    manager = AgentManager(bus, sessions, drivers={"fake": _SimpleDriver()})
    topo = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo)
    SharedStateService(bus, router)
    engine = InteractionProtocolEngine(bus, registry)

    run_id = RunId("run_interaction_e2e")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    cy = Actor(kind=ActorKind.SWARM_AGENT, id="cy")

    bus.dispatch(_cmd(run_id, "c0", user, "run.create", {"aim": "Speed up JSONL parser 3x"}))
    bus.dispatch(
        _cmd(
            run_id,
            "c1",
            user,
            "agents.expand",
            {
                "agents": [
                    {"agent_id": "ada", "harness": "fake", "model": "fake-model-default"},
                    {"agent_id": "bo", "harness": "fake", "model": "fake-model-default"},
                    {"agent_id": "cy", "harness": "fake", "model": "fake-model-default"},
                ]
            },
        )
    )
    bus.dispatch(_cmd(run_id, "c2", user, "topology.reconfigure", {"graph": "blackboard"}))

    # Reject unknown interaction protocol cleanly.
    bad_proto = bus.dispatch(
        _cmd(run_id, "c_bad", user, "interaction.switch", {"protocol": "telepathy"})
    )
    assert bad_proto.status is CommandStatus.REJECTED
    assert bad_proto.error_code == "unknown_interaction_protocol"

    # ------------------------------------------------------------------
    # Phase 1: independent_exploration (min_proposals=2)
    # ------------------------------------------------------------------
    sw1 = bus.dispatch(
        _cmd(
            run_id,
            "c3",
            user,
            "interaction.switch",
            {"protocol": "independent_exploration", "config": {"min_proposals": 2}},
        )
    )
    assert sw1.status is CommandStatus.ACCEPTED
    # Directives delivered to all 3 active agent sessions!
    for aid in ("ada", "bo", "cy"):
        sid = manager.session_id_for(run_id, aid)
        assert sid is not None
        assert "independent_exploration" in sessions.read(sid)

    bus.dispatch(
        _cmd(run_id, "c4", ada, "hypothesis.add", {"hypothesis_id": "H1", "statement": "mmap"})
    )
    bus.dispatch(
        _cmd(run_id, "c5", ada, "candidate.publish", {"candidate_id": "cand-a", "summary": "mmap"})
    )
    bus.dispatch(
        _cmd(run_id, "c6", bo, "hypothesis.add", {"hypothesis_id": "H2", "statement": "chunks"})
    )
    # Still only 1 candidate -> exit condition not yet met.
    assert [e for e in bus.event_log.events(run_id) if e.type == "phase.exit_condition_met"] == []

    bus.dispatch(
        _cmd(run_id, "c7", bo, "candidate.publish", {"candidate_id": "cand-b", "summary": "chunks"})
    )
    exits_after_p1 = [
        e for e in bus.event_log.events(run_id) if e.type == "phase.exit_condition_met"
    ]
    assert len(exits_after_p1) == 1
    assert exits_after_p1[0].payload["protocol"] == "independent_exploration"
    assert exits_after_p1[0].payload["candidate_ids"] == ["cand-a", "cand-b"]
    assert exits_after_p1[0].actor == Actor(
        kind=ActorKind.POLICY, id="interaction:independent_exploration"
    )
    # Proposed evaluation.request recorded.
    assert any(p.primitive.name == "evaluation.request" for p in engine.recorded_proposals(run_id))

    # ------------------------------------------------------------------
    # Phase 2: deliberation (all proposals critiqued)
    # ------------------------------------------------------------------
    sw2 = bus.dispatch(
        _cmd(
            run_id,
            "c8",
            user,
            "interaction.switch",
            {"protocol": "deliberation", "config": {"min_critiques_per_candidate": 1}},
        )
    )
    assert sw2.status is CommandStatus.ACCEPTED
    # Previous plugin deactivated cleanly.
    assert len(engine.deactivation_results(run_id)) == 1
    assert engine.deactivation_results(run_id)[0]["protocol"] == "independent_exploration"

    bus.dispatch(
        _cmd(
            run_id,
            "c9",
            bo,
            "blackboard.post",
            {"topic": "critique", "body": "cand-a needs bounds check", "tags": ["cand-a"]},
        )
    )
    bus.dispatch(
        _cmd(
            run_id,
            "c10",
            ada,
            "blackboard.post",
            {"topic": "critique", "body": "cand-b copies too much", "tags": ["cand-b"]},
        )
    )
    exits_after_p2 = [
        e for e in bus.event_log.events(run_id) if e.type == "phase.exit_condition_met"
    ]
    assert len(exits_after_p2) == 2
    assert exits_after_p2[1].payload["protocol"] == "deliberation"

    # ------------------------------------------------------------------
    # Phase 3: peer_review (quorum of non-author peers on latest revision)
    # ------------------------------------------------------------------
    sw3 = bus.dispatch(_cmd(run_id, "c11", user, "interaction.switch", {"protocol": "peer_review"}))
    assert sw3.status is CommandStatus.ACCEPTED

    # Ada publishes rev 2 -> bo and cy receive review directives.
    bus.dispatch(
        _cmd(
            run_id,
            "c12",
            ada,
            "candidate.publish",
            {"candidate_id": "cand-a", "summary": "mmap + bounds check"},
        )
    )
    bo_sid = manager.session_id_for(run_id, "bo")
    assert bo_sid is not None
    assert "rev=2" in sessions.read(bo_sid)

    # Bo approves rev 2 (1/2 peers -> not yet quorum).
    bus.dispatch(
        _cmd(run_id, "c13", bo, "candidate.approve", {"candidate_id": "cand-a", "revision": 2})
    )
    assert (
        len([e for e in bus.event_log.events(run_id) if e.type == "phase.exit_condition_met"]) == 2
    )

    # Cy approves rev 2 (2/2 peers -> quorum met!).
    bus.dispatch(
        _cmd(run_id, "c14", cy, "candidate.approve", {"candidate_id": "cand-a", "revision": 2})
    )
    exits_after_p3 = [
        e for e in bus.event_log.events(run_id) if e.type == "phase.exit_condition_met"
    ]
    assert len(exits_after_p3) == 3
    assert exits_after_p3[2].payload["protocol"] == "peer_review"
    assert exits_after_p3[2].payload["candidate_id"] == "cand-a"
    assert exits_after_p3[2].payload["revision"] == 2
    assert exits_after_p3[2].payload["approvers"] == ["bo", "cy"]
    assert any(p.primitive.name == "decision.request" for p in engine.recorded_proposals(run_id))

    # interaction.show returns active protocol & version.
    show = bus.dispatch(_cmd(run_id, "c15", user, "interaction.show", {}))
    assert show.status is CommandStatus.ACCEPTED
    assert show.result["protocol"] == "peer_review"
    assert show.result["plugin_version"] == "1.0.0"

    engine.close()
