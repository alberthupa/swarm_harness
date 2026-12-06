"""Pure unit tests for all nine topologies (`config -> graph`) and TopologyService (M4-T2)."""

from __future__ import annotations

import pytest

from swarm_harness.core.domain import (
    ALL_TOPOLOGIES,
    V1_ACTIVE_TOPOLOGIES,
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
    TopologyConfig,
    TopologyKind,
    TopologyOperation,
    TopologyViolationError,
    build_topology_graph,
)
from swarm_harness.core.kernel import CommandBus, PluginRegistry
from swarm_harness.core.planes.execution import TopologyService
from swarm_harness.plugins.topology import (
    create_all_topology_plugins,
    create_v1_topology_plugins,
)


@pytest.mark.unit
def test_singleton_topology() -> None:
    graph = build_topology_graph(TopologyConfig(kind=TopologyKind.SINGLETON, agents=("solo",)))
    assert graph.kind is TopologyKind.SINGLETON
    assert graph.nodes == frozenset({"solo"})
    assert graph.edges == frozenset()
    assert graph.evaluate("solo", TopologyOperation.MESSAGE_SEND, "solo").allowed is False
    assert graph.evaluate("solo", TopologyOperation.BLACKBOARD_POST, namespace="scratch").allowed
    assert graph.evaluate("solo", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="solo").allowed

    with pytest.raises(TopologyViolationError, match="at most 1 agent"):
        build_topology_graph(TopologyConfig(kind=TopologyKind.SINGLETON, agents=("a", "b")))


@pytest.mark.unit
def test_isolated_topology() -> None:
    graph = build_topology_graph(TopologyConfig(kind=TopologyKind.ISOLATED, agents=("ada", "bo")))
    assert graph.edges == frozenset()
    assert graph.can_message("ada", "bo") is False
    assert graph.evaluate("ada", TopologyOperation.MESSAGE_BROADCAST).allowed is False
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="general").allowed
        is False
    )
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_READ, namespace="task").allowed is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_READ, namespace="general").allowed
        is False
    )
    assert (
        graph.evaluate("ada", TopologyOperation.CANDIDATE_READ, target_owner="bo").allowed is False
    )
    assert (
        graph.evaluate("ada", TopologyOperation.CANDIDATE_READ, target_owner="ada").allowed is True
    )
    assert graph.evaluate("ada", TopologyOperation.HYPOTHESIS_ADD).allowed is True
    assert (
        graph.evaluate("ada", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="bo").allowed
        is False
    )


@pytest.mark.unit
def test_star_topology() -> None:
    graph = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.STAR,
            agents=("lead", "ada", "bo"),
            roles={"lead": "hub"},
            blackboard_slices={"ada": ("slice_a",)},
        )
    )
    assert graph.hub == "lead"
    assert graph.can_message("lead", "ada") is True
    assert graph.can_message("ada", "lead") is True
    assert graph.can_message("ada", "bo") is False
    assert graph.evaluate("lead", TopologyOperation.MESSAGE_BROADCAST).allowed is True
    assert graph.evaluate("ada", TopologyOperation.MESSAGE_BROADCAST).allowed is False

    # Blackboard: hub full R/W; spokes assigned slice only.
    assert (
        graph.evaluate("lead", TopologyOperation.BLACKBOARD_POST, namespace="global").allowed
        is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="slice_a").allowed
        is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="agent:ada").allowed
        is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="agent:bo").allowed
        is False
    )

    # Candidates & hypotheses: hub all, spokes own.
    assert (
        graph.evaluate("lead", TopologyOperation.CANDIDATE_READ, target_owner="ada").allowed is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.CANDIDATE_READ, target_owner="bo").allowed is False
    )
    assert (
        graph.evaluate("lead", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="ada").allowed
        is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="bo").allowed
        is False
    )

    with pytest.raises(TopologyViolationError, match="requires a hub"):
        build_topology_graph(TopologyConfig(kind=TopologyKind.STAR, agents=("ada", "bo")))


@pytest.mark.unit
def test_hierarchy_topology() -> None:
    graph = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.HIERARCHY,
            agents=("root", "mid", "leaf1", "leaf2"),
            parents={"mid": "root", "leaf1": "mid", "leaf2": "mid"},
        )
    )
    assert graph.can_message("root", "mid") is True
    assert graph.can_message("mid", "root") is True
    assert graph.can_message("mid", "leaf1") is True
    assert graph.can_message("leaf1", "leaf2") is False
    assert graph.can_message("root", "leaf1") is False

    # Parent reads descendants' candidates & hypotheses; child cannot read parent/sibling.
    assert (
        graph.evaluate("root", TopologyOperation.CANDIDATE_READ, target_owner="leaf1").allowed
        is True
    )
    assert (
        graph.evaluate("leaf1", TopologyOperation.CANDIDATE_READ, target_owner="root").allowed
        is False
    )
    assert (
        graph.evaluate("mid", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="leaf1").allowed
        is True
    )
    assert (
        graph.evaluate("leaf1", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="leaf2").allowed
        is False
    )

    # Cycles must be rejected.
    with pytest.raises(TopologyViolationError, match="cycle"):
        build_topology_graph(
            TopologyConfig(kind=TopologyKind.HIERARCHY, parents={"a": "b", "b": "a"})
        )


@pytest.mark.unit
def test_linear_topology() -> None:
    graph = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.LINEAR,
            stages=(("s0",), ("s1",), ("s2",)),
        )
    )
    assert graph.can_message("s0", "s1") is True
    assert graph.can_message("s1", "s2") is True
    assert graph.can_message("s1", "s0") is False
    assert graph.can_message("s0", "s2") is False

    assert (
        graph.evaluate("s0", TopologyOperation.BLACKBOARD_POST, namespace="stage:0").allowed is True
    )
    assert (
        graph.evaluate("s0", TopologyOperation.BLACKBOARD_POST, namespace="stage:1").allowed
        is False
    )
    assert (
        graph.evaluate("s1", TopologyOperation.BLACKBOARD_READ, namespace="stage:0").allowed is True
    )
    assert (
        graph.evaluate("s2", TopologyOperation.BLACKBOARD_READ, namespace="stage:0").allowed
        is False
    )
    assert graph.evaluate("s1", TopologyOperation.CANDIDATE_READ, target_owner="s0").allowed is True
    assert (
        graph.evaluate("s2", TopologyOperation.CANDIDATE_READ, target_owner="s0").allowed is False
    )


@pytest.mark.unit
def test_sparse_topology() -> None:
    graph = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.SPARSE,
            agents=("a", "b", "c"),
            edges=(("a", "b"), ("b", "c")),
        )
    )
    assert graph.can_message("a", "b") is True
    assert graph.can_message("b", "a") is False
    assert graph.can_message("a", "c") is False
    assert graph.evaluate("b", TopologyOperation.CANDIDATE_READ, target_owner="a").allowed is True
    assert graph.evaluate("c", TopologyOperation.CANDIDATE_READ, target_owner="a").allowed is False
    assert (
        graph.evaluate("a", TopologyOperation.BLACKBOARD_POST, namespace="edge:a:b").allowed is True
    )
    assert (
        graph.evaluate("a", TopologyOperation.BLACKBOARD_POST, namespace="edge:b:c").allowed
        is False
    )


@pytest.mark.unit
def test_mesh_topology() -> None:
    graph = build_topology_graph(TopologyConfig(kind=TopologyKind.MESH, agents=("ada", "bo", "cy")))
    assert graph.can_message("ada", "bo") is True
    assert graph.can_message("cy", "ada") is True
    assert graph.evaluate("bo", TopologyOperation.MESSAGE_BROADCAST).allowed is True
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="chat").allowed is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.CANDIDATE_READ, target_owner="cy").allowed is True
    )
    assert (
        graph.evaluate("ada", TopologyOperation.HYPOTHESIS_REOPEN, target_owner="bo").allowed
        is True
    )

    restricted = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.MESH,
            agents=("ada", "bo"),
            allow_peer_candidate_read=False,
        )
    )
    assert (
        restricted.evaluate("ada", TopologyOperation.CANDIDATE_READ, target_owner="bo").allowed
        is False
    )


@pytest.mark.unit
def test_blackboard_topology() -> None:
    graph = build_topology_graph(TopologyConfig(kind=TopologyKind.BLACKBOARD, agents=("ada", "bo")))
    assert graph.edges == frozenset()
    assert graph.can_message("ada", "bo") is False
    assert graph.evaluate("ada", TopologyOperation.MESSAGE_BROADCAST).allowed is False
    assert (
        graph.evaluate("ada", TopologyOperation.BLACKBOARD_POST, namespace="reviews").allowed
        is True
    )
    assert (
        graph.evaluate("bo", TopologyOperation.BLACKBOARD_CLAIM, namespace="tasks").allowed is True
    )
    assert (
        graph.evaluate("bo", TopologyOperation.CANDIDATE_APPROVE, target_owner="ada").allowed
        is True
    )
    assert (
        graph.evaluate("bo", TopologyOperation.HYPOTHESIS_DISMISS, target_owner="ada").allowed
        is True
    )


@pytest.mark.unit
def test_hybrid_topology() -> None:
    graph = build_topology_graph(
        TopologyConfig(
            kind=TopologyKind.HYBRID,
            subgraphs=(
                TopologyConfig(kind=TopologyKind.MESH, agents=("a1", "a2")),
                TopologyConfig(kind=TopologyKind.BLACKBOARD, agents=("b1", "b2")),
            ),
            edges=(("a2", "b1"),),
        )
    )
    assert graph.can_message("a1", "a2") is True
    assert graph.can_message("b1", "b2") is False  # blackboard subgraph blocks DMs
    assert graph.can_message("a2", "b1") is True  # explicit bridge edge
    assert graph.can_message("a1", "b2") is False
    assert (
        graph.evaluate("b1", TopologyOperation.BLACKBOARD_POST, namespace="shared").allowed is True
    )


@pytest.mark.unit
def test_all_nine_topologies_have_plugins_and_v1_subset_is_default() -> None:
    v1_plugins = create_v1_topology_plugins()
    all_plugins = create_all_topology_plugins()
    assert {p.topology_kind for p in v1_plugins} == V1_ACTIVE_TOPOLOGIES
    assert {p.topology_kind for p in all_plugins} == ALL_TOPOLOGIES
    assert len(all_plugins) == 9


@pytest.mark.unit
def test_topology_service_reconfigure_updates_graph_via_bus() -> None:
    registry = PluginRegistry(create_v1_topology_plugins())
    bus = CommandBus()
    topo_service = TopologyService(bus, plugin_registry=registry)
    run_id = RunId("run_topo_1")

    def user_cmd(cmd_id: str, primitive: str, params: dict[str, object]) -> Envelope:
        return Envelope(
            envelope_id=EnvelopeId(f"env_{cmd_id}"),
            command_id=CommandId(cmd_id),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive=primitive,
            params=params,
        )

    # Default fail-closed topology before reconfiguration is isolated.
    assert topo_service.current_graph(run_id).kind is TopologyKind.ISOLATED

    # Reconfigure to mesh via bus.
    r1 = bus.dispatch(
        user_cmd(
            "c1",
            "topology.reconfigure",
            {"graph": "mesh", "roles": {"ada": "worker", "bo": "worker"}},
        )
    )
    assert r1.status is CommandStatus.ACCEPTED
    g1 = topo_service.current_graph(run_id)
    assert g1.kind is TopologyKind.MESH
    assert g1.revision == 1
    assert g1.can_message("ada", "bo") is True

    # Reconfigure to star via bus with hub role.
    r2 = bus.dispatch(
        user_cmd(
            "c2",
            "topology.reconfigure",
            {"graph": "star", "roles": {"lead": "hub", "ada": "spoke", "bo": "spoke"}},
        )
    )
    assert r2.status is CommandStatus.ACCEPTED
    g2 = topo_service.current_graph(run_id)
    assert g2.kind is TopologyKind.STAR
    assert g2.hub == "lead"
    assert g2.revision == 2
    assert g2.can_message("lead", "ada") is True
    assert g2.can_message("ada", "bo") is False

    # topology.show returns current graph without emitting events.
    show_reply = bus.dispatch(user_cmd("c3", "topology.show", {}))
    assert show_reply.status is CommandStatus.ACCEPTED
    assert show_reply.events == ()
    assert show_reply.result["kind"] == "star"
    assert show_reply.result["hub"] == "lead"

    # Non-v1 topology is rejected when only v1 plugins are registered.
    r3 = bus.dispatch(user_cmd("c4", "topology.reconfigure", {"graph": "linear"}))
    assert r3.status is CommandStatus.REJECTED
    assert r3.error_code == "topology_not_active"

    # Unknown topology is rejected.
    r4 = bus.dispatch(user_cmd("c5", "topology.reconfigure", {"graph": "tesseract"}))
    assert r4.status is CommandStatus.REJECTED
    assert r4.error_code == "unknown_topology"
