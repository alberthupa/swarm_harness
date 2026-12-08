"""Bus-level enforcement matrix for the M9 topologies: hierarchy, linear, sparse, hybrid (M9-T1).

Every row goes through `topology.reconfigure` on the command bus, then through the
`MessageRouter` (message delivery + shared-state access), mirroring arch_summary.md §10.3.
A replay row proves the declarative topology inputs survive the event log.
"""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
    TopologyOperation,
)
from swarm_harness.core.kernel import CommandBus, PluginRegistry
from swarm_harness.core.kernel.projections import fold_events
from swarm_harness.core.planes.execution import AgentManager, MessageRouter, TopologyService
from swarm_harness.plugins.topology import create_all_topology_plugins
from tests.module.test_message_router import _SimpleFakeDriver

AGENTS = ("lead", "ada", "bo", "cy")
USER = Actor(kind=ActorKind.USER, id="albert")

# Hierarchy: lead -> {ada, bo}; ada -> cy.
HIERARCHY: dict[str, Any] = {
    "graph": "hierarchy",
    "parents": {"ada": "lead", "bo": "lead", "cy": "ada"},
}
# Linear: stage 0 = lead, stage 1 = ada + bo, stage 2 = cy.
LINEAR: dict[str, Any] = {
    "graph": "linear",
    "stages": [["lead"], ["ada", "bo"], ["cy"]],
}
# Sparse: explicit directed edges only.
SPARSE: dict[str, Any] = {
    "graph": "sparse",
    "edges": [
        {"from": "lead", "to": "ada"},
        {"from": "ada", "to": "bo"},
        {"from": "bo", "to": "lead"},
    ],
}
# Hybrid: a star subgraph (lead hub, ada spoke) overlaid with a mesh subgraph (bo, cy) and one
# bridge edge ada -> bo between the subgraphs.
HYBRID: dict[str, Any] = {
    "graph": "hybrid",
    "subgraphs": [
        {"graph": "star", "agents": ["lead", "ada"], "hub": "lead"},
        {"graph": "mesh", "agents": ["bo", "cy"]},
    ],
    "edges": [{"from": "ada", "to": "bo"}],
}


def _cmd(
    run_id: RunId, n: int, primitive: str, params: dict[str, Any], actor: Actor = USER
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{n}"),
        command_id=CommandId(f"cmd_{n}"),
        run_id=run_id,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


def _setup(
    topology: dict[str, Any],
) -> tuple[CommandBus, FakeSessionAdapter, AgentManager, MessageRouter, TopologyService, RunId]:
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=InMemoryStorageAdapter())
    manager = AgentManager(bus, sessions, drivers={"fake": _SimpleFakeDriver()})
    topo = TopologyService(bus, plugin_registry=PluginRegistry(create_all_topology_plugins()))
    router = MessageRouter(bus, topo)
    run_id = RunId(f"run_matrix_{topology['graph']}")
    bus.dispatch(_cmd(run_id, 0, "run.create", {"aim": "M9 topology matrix"}))
    bus.dispatch(
        _cmd(
            run_id,
            1,
            "agents.expand",
            {
                "agents": [
                    {"agent_id": a, "harness": "fake", "model": "fake-model-default"}
                    for a in AGENTS
                ]
            },
        )
    )
    reply = bus.dispatch(_cmd(run_id, 2, "topology.reconfigure", dict(topology)))
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    return bus, sessions, manager, router, topo, run_id


MESSAGE_ROWS = [
    # Hierarchy: parent <-> child only.
    (HIERARCHY, "lead", "ada", True),
    (HIERARCHY, "ada", "lead", True),
    (HIERARCHY, "ada", "cy", True),
    (HIERARCHY, "cy", "ada", True),
    (HIERARCHY, "lead", "cy", False),  # grandparent: not a direct edge
    (HIERARCHY, "ada", "bo", False),  # siblings
    # Linear: stage i -> i+1 only.
    (LINEAR, "lead", "ada", True),
    (LINEAR, "lead", "bo", True),
    (LINEAR, "bo", "cy", True),
    (LINEAR, "ada", "lead", False),  # backwards
    (LINEAR, "lead", "cy", False),  # skips a stage
    (LINEAR, "ada", "bo", False),  # same stage
    # Sparse: explicit directed edges.
    (SPARSE, "lead", "ada", True),
    (SPARSE, "bo", "lead", True),
    (SPARSE, "ada", "lead", False),  # reverse of a directed edge
    (SPARSE, "lead", "cy", False),
    # Hybrid: per-subgraph overlay + bridge edge.
    (HYBRID, "lead", "ada", True),  # star hub -> spoke
    (HYBRID, "bo", "cy", True),  # mesh subgraph
    (HYBRID, "ada", "bo", True),  # bridge edge
    (HYBRID, "bo", "ada", False),  # bridge is directed
    (HYBRID, "lead", "cy", False),  # different subgraphs, no bridge
]


@pytest.mark.module
@pytest.mark.parametrize(
    ("topology", "sender", "to", "allowed"),
    MESSAGE_ROWS,
    ids=[f"{r[0]['graph']}-{r[1]}->{r[2]}" for r in MESSAGE_ROWS],
)
def test_message_send_matrix_for_m9_topologies(
    topology: dict[str, Any], sender: str, to: str, allowed: bool
) -> None:
    bus, sessions, manager, _router, _topo, run_id = _setup(topology)
    text = f"secret-{topology['graph']}-{sender}-{to}"
    reply = bus.dispatch(
        _cmd(
            run_id,
            10,
            "message.send",
            {"to": to, "body": text},
            actor=Actor(kind=ActorKind.SWARM_AGENT, id=sender),
        )
    )
    if allowed:
        assert reply.status is CommandStatus.ACCEPTED, reply.reason
        assert tuple(reply.result["delivered_to"]) == (to,)
    else:
        assert reply.status is CommandStatus.REJECTED
        assert [ev.type for ev in reply.events] == ["message.denied", "primitive.rejected"]
    for aid in AGENTS:
        sid = manager.session_id_for(run_id, aid)
        assert sid is not None
        assert (text in sessions.read(sid)) is (allowed and aid == to)


Op = TopologyOperation
ACCESS_ROWS = [
    # Hierarchy: scoped subtree boards; parent reads children; hypotheses aggregate upward.
    (HIERARCHY, "lead", Op.BLACKBOARD_POST, "subtree:ada", None, True),
    (HIERARCHY, "lead", Op.BLACKBOARD_POST, "subtree:cy", None, True),  # descendant
    (HIERARCHY, "ada", Op.BLACKBOARD_POST, "subtree:lead", None, False),
    (HIERARCHY, "ada", Op.BLACKBOARD_POST, "subtree:bo", None, False),
    (HIERARCHY, "lead", Op.CANDIDATE_READ, None, "cy", True),
    (HIERARCHY, "cy", Op.CANDIDATE_READ, None, "lead", False),
    (HIERARCHY, "lead", Op.HYPOTHESIS_DISMISS, None, "ada", True),
    (HIERARCHY, "bo", Op.HYPOTHESIS_DISMISS, None, "ada", False),
    # Linear: stage i writes its board, i+1 reads it; predecessor candidate only.
    (LINEAR, "ada", Op.BLACKBOARD_POST, "stage:1", None, True),
    (LINEAR, "ada", Op.BLACKBOARD_POST, "stage:2", None, False),
    (LINEAR, "cy", Op.BLACKBOARD_READ, "stage:1", None, True),
    (LINEAR, "cy", Op.BLACKBOARD_READ, "stage:0", None, False),
    (LINEAR, "cy", Op.CANDIDATE_READ, None, "bo", True),
    (LINEAR, "cy", Op.CANDIDATE_READ, None, "lead", False),
    (LINEAR, "ada", Op.CANDIDATE_READ, None, "cy", False),
    (LINEAR, "cy", Op.HYPOTHESIS_REOPEN, None, "lead", True),  # passed forward
    (LINEAR, "lead", Op.HYPOTHESIS_REOPEN, None, "cy", False),
    # Sparse: edge-scoped boards, neighbours only.
    (SPARSE, "lead", Op.BLACKBOARD_POST, "edge:lead:ada", None, True),
    (SPARSE, "cy", Op.BLACKBOARD_POST, "edge:lead:ada", None, False),
    (SPARSE, "ada", Op.CANDIDATE_READ, None, "lead", True),
    (SPARSE, "lead", Op.CANDIDATE_READ, None, "cy", False),
    (SPARSE, "bo", Op.HYPOTHESIS_DISMISS, None, "ada", True),
    (SPARSE, "cy", Op.HYPOTHESIS_DISMISS, None, "ada", False),
    # Hybrid: scoped by subgraph.
    (HYBRID, "bo", Op.BLACKBOARD_POST, "shared", None, True),  # mesh member
    (HYBRID, "ada", Op.BLACKBOARD_POST, "shared", None, False),  # star spoke outside its slice
    (HYBRID, "lead", Op.CANDIDATE_READ, None, "ada", True),  # star hub
    (HYBRID, "ada", Op.CANDIDATE_READ, None, "lead", False),
    (HYBRID, "cy", Op.CANDIDATE_READ, None, "bo", True),
]


@pytest.mark.module
@pytest.mark.parametrize(
    ("topology", "caller", "operation", "namespace", "owner", "allowed"),
    ACCESS_ROWS,
    ids=[f"{r[0]['graph']}-{r[1]}-{r[2].value}-{r[3] or r[4]}" for r in ACCESS_ROWS],
)
def test_shared_state_matrix_for_m9_topologies(
    topology: dict[str, Any],
    caller: str,
    operation: TopologyOperation,
    namespace: str | None,
    owner: str | None,
    allowed: bool,
) -> None:
    _bus, _sessions, _manager, router, _topo, run_id = _setup(topology)
    decision, graph = router.check_access(
        run_id,
        Actor(kind=ActorKind.SWARM_AGENT, id=caller),
        operation,
        namespace=namespace,
        target_owner=owner,
    )
    assert graph.kind.value == topology["graph"]
    assert decision.allowed is allowed, decision.reason
    if not allowed:
        assert decision.reason


@pytest.mark.module
@pytest.mark.parametrize("topology", [HIERARCHY, LINEAR, SPARSE, HYBRID], ids=lambda t: t["graph"])
def test_m9_topology_inputs_survive_replay(topology: dict[str, Any]) -> None:
    """Folding the log from scratch rebuilds the identical graph (parents/stages/subgraphs)."""
    bus, _s, _m, _r, topo, run_id = _setup(topology)
    live = topo.current_graph(run_id).to_dict()
    replayed = fold_events(run_id, bus.event_log.events(run_id))
    assert topo.graph_from_projections(replayed).to_dict() == live
    assert replayed.topology.spec  # declarative inputs are recorded, not re-derived


@pytest.mark.module
@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"graph": "hierarchy", "parents": {"ada": "cy", "cy": "ada"}}, "invalid_topology_config"),
        ({"graph": "hybrid"}, "invalid_topology_config"),
        (
            {"graph": "mesh", "subgraphs": [{"graph": "star", "agents": ["ada"]}]},
            "invalid_topology_config",
        ),
        (
            {"graph": "hybrid", "subgraphs": [{"graph": "hybrid", "agents": ["ada"]}]},
            "invalid_topology_config",
        ),
    ],
)
def test_invalid_m9_topology_configs_are_rejected(params: dict[str, Any], code: str) -> None:
    bus, _s, _m, _r, _topo, run_id = _setup(SPARSE)
    reply = bus.dispatch(_cmd(run_id, 20, "topology.reconfigure", params))
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == code
