"""Table-driven module tests for MessageRouter topology enforcement (M4-T3, arch §10.3)."""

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
    TopologyOperation,
    TrustLease,
    TrustReconciliationReport,
)
from swarm_harness.core.kernel import CommandBus, PluginRegistry
from swarm_harness.core.planes.execution import AgentManager, MessageRouter, TopologyService
from swarm_harness.plugins.topology import create_v1_topology_plugins


class _SimpleFakeDriver:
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
        spec = SessionSpawnSpec(
            run_id=request.run_id,
            agent_id=request.agent_id,
            harness="fake",
            argv=argv,
            resolved_settings=resolved,
            capability_descriptor=self._desc,
        )
        return ResolvedLaunchPlan(
            spawn_spec=spec,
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


def _setup_swarm(
    topology: str,
    *,
    roles: dict[str, str] | None = None,
) -> tuple[CommandBus, FakeSessionAdapter, AgentManager, MessageRouter, RunId]:
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=InMemoryStorageAdapter())
    manager = AgentManager(bus, sessions, drivers={"fake": _SimpleFakeDriver()})
    topo_service = TopologyService(
        bus, plugin_registry=PluginRegistry(create_v1_topology_plugins())
    )
    router = MessageRouter(bus, topo_service)
    run_id = RunId(f"run_router_{topology}")
    user = Actor(kind=ActorKind.USER, id="albert")

    bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_0"),
            command_id=CommandId("cmd_0"),
            run_id=run_id,
            actor=user,
            mode=PrimitiveMode.COMMAND,
            primitive="run.create",
            params={"aim": f"Router matrix test ({topology})"},
        )
    )
    bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_1"),
            command_id=CommandId("cmd_1"),
            run_id=run_id,
            actor=user,
            mode=PrimitiveMode.COMMAND,
            primitive="agents.expand",
            params={
                "agents": [
                    {"agent_id": "lead", "harness": "fake", "model": "fake-model-default"},
                    {"agent_id": "ada", "harness": "fake", "model": "fake-model-default"},
                    {"agent_id": "bo", "harness": "fake", "model": "fake-model-default"},
                ]
            },
        )
    )
    reconfig_params: dict[str, object] = {"graph": topology}
    if roles is not None:
        reconfig_params["roles"] = roles
    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_2"),
            command_id=CommandId("cmd_2"),
            run_id=run_id,
            actor=user,
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params=reconfig_params,
        )
    )
    assert reply.status is CommandStatus.ACCEPTED
    return bus, sessions, manager, router, run_id


@pytest.mark.module
@pytest.mark.parametrize(
    ("topology", "roles", "sender", "to", "expected_allowed", "expected_recipients"),
    [
        # Isolated: all DMs and broadcasts blocked
        ("isolated", None, "ada", "bo", False, ()),
        ("isolated", None, "lead", "*", False, ()),
        # Star: hub <-> spoke allowed; spoke <-> spoke blocked; hub-only broadcast
        ("star", {"lead": "hub", "ada": "spoke", "bo": "spoke"}, "lead", "ada", True, ("ada",)),
        ("star", {"lead": "hub", "ada": "spoke", "bo": "spoke"}, "ada", "lead", True, ("lead",)),
        ("star", {"lead": "hub", "ada": "spoke", "bo": "spoke"}, "ada", "bo", False, ()),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "lead",
            "*",
            True,
            ("ada", "bo"),
        ),
        ("star", {"lead": "hub", "ada": "spoke", "bo": "spoke"}, "ada", "*", False, ()),
        # Mesh: any <-> any + broadcast allowed
        ("mesh", None, "ada", "bo", True, ("bo",)),
        ("mesh", None, "bo", "*", True, ("ada", "lead")),
        # Blackboard: private DMs & broadcasts blocked
        ("blackboard", None, "ada", "bo", False, ()),
        ("blackboard", None, "lead", "*", False, ()),
    ],
)
def test_message_send_enforcement_matrix_for_v1_topologies(
    topology: str,
    roles: dict[str, str] | None,
    sender: str,
    to: str,
    expected_allowed: bool,
    expected_recipients: tuple[str, ...],
) -> None:
    bus, sessions, manager, _router, run_id = _setup_swarm(topology, roles=roles)
    payload_text = f"secret-{topology}-{sender}-to-{to}"

    reply = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_msg"),
            command_id=CommandId("cmd_msg"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.SWARM_AGENT, id=sender),
            mode=PrimitiveMode.COMMAND,
            primitive="message.send",
            params={"to": to, "body": payload_text, "channel": "coord"},
        )
    )

    if expected_allowed:
        assert reply.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in reply.events] == ["message.sent"]
        assert tuple(reply.result["delivered_to"]) == expected_recipients
        for aid in ("lead", "ada", "bo"):
            sid = manager.session_id_for(run_id, aid)
            assert sid is not None
            transcript = sessions.read(sid)
            if aid in expected_recipients:
                assert payload_text in transcript
            else:
                assert payload_text not in transcript
    else:
        assert reply.status is CommandStatus.REJECTED
        assert reply.reason is not None and reply.reason != ""
        assert [ev.type for ev in reply.events] == ["message.denied", "primitive.rejected"]
        # Denied messages are logged in the event log AND NEVER delivered to any session!
        logged_denials = [ev for ev in bus.event_log.events(run_id) if ev.type == "message.denied"]
        assert len(logged_denials) == 1
        assert logged_denials[0].payload["from_id"] == sender
        assert logged_denials[0].payload["to"] == to
        assert logged_denials[0].payload["topology"] == topology
        for aid in ("lead", "ada", "bo"):
            sid = manager.session_id_for(run_id, aid)
            assert sid is not None
            assert payload_text not in sessions.read(sid)


@pytest.mark.module
@pytest.mark.parametrize(
    ("topology", "roles", "caller", "operation", "namespace", "target_owner", "expected_allowed"),
    [
        # Isolated row (arch §10.3)
        ("isolated", None, "ada", TopologyOperation.BLACKBOARD_READ, "task", None, True),
        ("isolated", None, "ada", TopologyOperation.BLACKBOARD_READ, "general", None, False),
        ("isolated", None, "ada", TopologyOperation.BLACKBOARD_POST, "general", None, False),
        ("isolated", None, "ada", TopologyOperation.CANDIDATE_READ, None, "bo", False),
        ("isolated", None, "ada", TopologyOperation.CANDIDATE_READ, None, "ada", True),
        ("isolated", None, "ada", TopologyOperation.HYPOTHESIS_ADD, None, None, True),
        ("isolated", None, "ada", TopologyOperation.HYPOTHESIS_DISMISS, None, "bo", False),
        # Star row (arch §10.3)
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "lead",
            TopologyOperation.BLACKBOARD_POST,
            "global",
            None,
            True,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "ada",
            TopologyOperation.BLACKBOARD_POST,
            "agent:ada",
            None,
            True,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "ada",
            TopologyOperation.BLACKBOARD_POST,
            "agent:bo",
            None,
            False,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "lead",
            TopologyOperation.CANDIDATE_READ,
            None,
            "ada",
            True,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "ada",
            TopologyOperation.CANDIDATE_READ,
            None,
            "bo",
            False,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "lead",
            TopologyOperation.HYPOTHESIS_DISMISS,
            None,
            "ada",
            True,
        ),
        (
            "star",
            {"lead": "hub", "ada": "spoke", "bo": "spoke"},
            "ada",
            TopologyOperation.HYPOTHESIS_DISMISS,
            None,
            "bo",
            False,
        ),
        # Mesh row (arch §10.3)
        ("mesh", None, "ada", TopologyOperation.BLACKBOARD_POST, "shared", None, True),
        ("mesh", None, "ada", TopologyOperation.CANDIDATE_READ, None, "bo", True),
        ("mesh", None, "ada", TopologyOperation.HYPOTHESIS_REOPEN, None, "bo", True),
        # Blackboard row (arch §10.3)
        ("blackboard", None, "ada", TopologyOperation.BLACKBOARD_POST, "reviews", None, True),
        ("blackboard", None, "ada", TopologyOperation.BLACKBOARD_CLAIM, "tasks", None, True),
        ("blackboard", None, "ada", TopologyOperation.CANDIDATE_APPROVE, None, "bo", True),
        ("blackboard", None, "ada", TopologyOperation.HYPOTHESIS_DISMISS, None, "bo", True),
    ],
)
def test_router_shared_state_matrix_for_v1_topologies(
    topology: str,
    roles: dict[str, str] | None,
    caller: str,
    operation: TopologyOperation,
    namespace: str | None,
    target_owner: str | None,
    expected_allowed: bool,
) -> None:
    _bus, _sessions, _manager, router, run_id = _setup_swarm(topology, roles=roles)
    decision, graph = router.check_access(
        run_id,
        Actor(kind=ActorKind.SWARM_AGENT, id=caller),
        operation,
        namespace=namespace,
        target_owner=target_owner,
    )
    assert graph.kind.value == topology
    assert decision.allowed is expected_allowed
    if not expected_allowed:
        assert decision.reason != ""
