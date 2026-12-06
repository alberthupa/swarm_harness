"""Module tests for SharedStateService (blackboard, hypotheses, candidates, provenance) (M4-T4)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from swarm_harness.adapters.session_fake import (
    FakeSessionAdapter,
    default_fake_capability_descriptor,
)
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EventId,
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
from swarm_harness.core.kernel import CommandBus, PluginRegistry, ReplayEngine, load_projection_set
from swarm_harness.core.planes.execution import (
    AgentManager,
    MessageRouter,
    SharedStateService,
    TopologyService,
)
from swarm_harness.plugins.topology import create_v1_topology_plugins


class _StubDriver:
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
            lease_id=f"l_{agent_id}",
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
    *,
    cause: EventId | None = None,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{cmd_id}"),
        command_id=CommandId(cmd_id),
        run_id=run_id,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
        cause=cause,
    )


@pytest.mark.module
def test_shared_state_blackboard_hypotheses_candidates_provenance_and_replay(
    tmp_path: Path,
) -> None:
    storage = SqliteStorageAdapter(tmp_path / "shared_store")
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=storage)
    AgentManager(bus, sessions, drivers={"fake": _StubDriver()})
    topo = TopologyService(bus, plugin_registry=PluginRegistry(create_v1_topology_plugins()))
    router = MessageRouter(bus, topo)
    shared = SharedStateService(bus, router)

    run_id = RunId("run_shared_1")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")

    try:
        bus.dispatch(_cmd(run_id, "c0", user, "run.create", {"aim": "Optimize parser"}))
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
                    ]
                },
            )
        )
        bus.dispatch(_cmd(run_id, "c2", user, "topology.reconfigure", {"graph": "blackboard"}))

        # 1. Blackboard post + read + claim with provenance
        post_reply = bus.dispatch(
            _cmd(
                run_id,
                "c3",
                ada,
                "blackboard.post",
                {"topic": "design", "body": "Use zero-copy byte slicing", "tags": ["perf"]},
            )
        )
        assert post_reply.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in post_reply.events] == ["blackboard.posted"]
        post_ev = post_reply.events[0]
        assert post_ev.actor == ada

        read_reply = bus.dispatch(_cmd(run_id, "c4", bo, "blackboard.read", {"topic": "design"}))
        assert read_reply.status is CommandStatus.ACCEPTED
        assert read_reply.events == ()
        assert read_reply.result["count"] == 1
        assert read_reply.result["posts"][0]["author_id"] == "ada"
        assert read_reply.result["posts"][0]["author_kind"] == "swarm_agent"

        claim_reply = bus.dispatch(
            _cmd(
                run_id,
                "c5",
                bo,
                "blackboard.claim",
                {"item_id": "task_bench", "note": "Building micro-benchmark"},
                cause=post_ev.event_id,
            )
        )
        assert claim_reply.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in claim_reply.events] == ["blackboard.claimed"]
        assert claim_reply.events[0].cause == post_ev.event_id

        # Second agent attempting to steal claimed item is rejected.
        dup_claim = bus.dispatch(
            _cmd(run_id, "c6", ada, "blackboard.claim", {"item_id": "task_bench"})
        )
        assert dup_claim.status is CommandStatus.REJECTED
        assert dup_claim.error_code == "item_already_claimed"

        # 2. Hypotheses lifecycle: add -> dismiss -> reopen with provenance history
        h_add = bus.dispatch(
            _cmd(
                run_id,
                "c7",
                ada,
                "hypothesis.add",
                {
                    "hypothesis_id": "H1",
                    "statement": "SIMD UTF-8 scan gives 3x throughput",
                    "evidence": ["profile_flamegraph.svg"],
                },
            )
        )
        assert h_add.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in h_add.events] == ["hypothesis.added"]
        h_add_ev = h_add.events[0]

        h_dis = bus.dispatch(
            _cmd(
                run_id,
                "c8",
                bo,
                "hypothesis.dismiss",
                {"hypothesis_id": "H1", "reason": "No SIMD intrinsics in pure Python"},
                cause=h_add_ev.event_id,
            )
        )
        assert h_dis.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in h_dis.events] == ["hypothesis.dismissed"]
        assert shared.hypotheses(run_id)["H1"].status == "dismissed"

        h_reopen = bus.dispatch(
            _cmd(
                run_id,
                "c9",
                ada,
                "hypothesis.reopen",
                {"hypothesis_id": "H1", "reason": "Cython/memoryview path is viable"},
                cause=h_dis.events[0].event_id,
            )
        )
        assert h_reopen.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in h_reopen.events] == ["hypothesis.reopened"]

        hyp = shared.hypotheses(run_id)["H1"]
        assert hyp.status == "open"
        assert hyp.author_id == "ada"
        assert [h["action"] for h in hyp.history] == ["opened", "dismissed", "reopened"]
        assert hyp.history[1]["actor_id"] == "bo"
        assert hyp.history[1]["cause"] == str(h_add_ev.event_id)
        assert hyp.history[2]["actor_id"] == "ada"
        assert hyp.history[2]["cause"] == str(h_dis.events[0].event_id)

        # 3. Candidates: publish rev 1 -> object rev 1 -> publish rev 2 -> approve rev 2
        c_pub1 = bus.dispatch(
            _cmd(
                run_id,
                "c10",
                ada,
                "candidate.publish",
                {
                    "candidate_id": "cand-1",
                    "summary": "Zero-copy slice parser v1",
                    "tree_commit": "aaa111",
                },
            )
        )
        assert c_pub1.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in c_pub1.events] == ["candidate.published"]
        assert c_pub1.result["revision"] == 1

        c_obj = bus.dispatch(
            _cmd(
                run_id,
                "c11",
                bo,
                "candidate.object",
                {"candidate_id": "cand-1", "revision": 1, "reason": "Fails on escaped quotes"},
                cause=c_pub1.events[0].event_id,
            )
        )
        assert c_obj.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in c_obj.events] == ["candidate.objected"]

        c_pub2 = bus.dispatch(
            _cmd(
                run_id,
                "c12",
                ada,
                "candidate.publish",
                {
                    "candidate_id": "cand-1",
                    "summary": "Zero-copy slice parser v2 with escape fix",
                    "tree_commit": "bbb222",
                },
                cause=c_obj.events[0].event_id,
            )
        )
        assert c_pub2.status is CommandStatus.ACCEPTED
        assert c_pub2.result["revision"] == 2

        c_app = bus.dispatch(
            _cmd(
                run_id,
                "c13",
                bo,
                "candidate.approve",
                {"candidate_id": "cand-1", "revision": 2, "note": "Verified escape edge cases"},
                cause=c_pub2.events[0].event_id,
            )
        )
        assert c_app.status is CommandStatus.ACCEPTED
        assert [ev.type for ev in c_app.events] == ["candidate.approved"]

        cand = shared.candidates(run_id)["cand-1"]
        assert cand.author_id == "ada"
        assert cand.current_revision == 2
        assert len(cand.revisions) == 2
        assert cand.revisions[1]["tree_commit"] == "bbb222"
        assert len(cand.objections) == 1
        assert cand.approvals["bo"]["revision"] == 2

        # 4. SQLite persistence & full deterministic replay match live projections identically!
        persisted = load_projection_set(storage, run_id)
        assert persisted is not None
        replayed = ReplayEngine(storage).replay(run_id).projections
        assert persisted == replayed
        assert replayed.shared_state.hypotheses["H1"].status == "open"
        assert len(replayed.shared_state.posts) == 1
        assert replayed.candidates.candidates["cand-1"].current_revision == 2
    finally:
        storage.close()


@pytest.mark.module
def test_shared_state_enforces_topology_router_denials() -> None:
    sessions = FakeSessionAdapter()
    bus = CommandBus()
    AgentManager(bus, sessions, drivers={"fake": _StubDriver()})
    topo = TopologyService(bus, plugin_registry=PluginRegistry(create_v1_topology_plugins()))
    router = MessageRouter(bus, topo)
    shared = SharedStateService(bus, router)

    run_id = RunId("run_shared_iso")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")

    bus.dispatch(_cmd(run_id, "c0", user, "run.create", {"aim": "Isolated shared-state check"}))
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
                ]
            },
        )
    )
    bus.dispatch(_cmd(run_id, "c2", user, "topology.reconfigure", {"graph": "isolated"}))

    # User posts task info AND private notes; isolated agent may only read task info, never post.
    bus.dispatch(_cmd(run_id, "c3", user, "blackboard.post", {"topic": "task", "body": "Aim spec"}))
    bus.dispatch(
        _cmd(run_id, "c4", user, "blackboard.post", {"topic": "secret", "body": "Hidden note"})
    )

    denied_post = bus.dispatch(
        _cmd(run_id, "c5", ada, "blackboard.post", {"topic": "general", "body": "Leak"})
    )
    assert denied_post.status is CommandStatus.REJECTED
    assert [ev.type for ev in denied_post.events] == [
        "topology.access_denied",
        "primitive.rejected",
    ]

    # Unfiltered read by isolated agent returns ONLY the allowed "task" post!
    read_iso = bus.dispatch(_cmd(run_id, "c6", ada, "blackboard.read", {}))
    assert read_iso.status is CommandStatus.ACCEPTED
    assert [p["topic"] for p in read_iso.result["posts"]] == ["task"]

    # Isolated agent cannot read/approve peer candidate or dismiss peer hypothesis.
    bus.dispatch(
        _cmd(
            run_id,
            "c7",
            ada,
            "candidate.publish",
            {"candidate_id": "cand-a", "summary": "Ada draft"},
        )
    )
    denied_approve = bus.dispatch(
        _cmd(run_id, "c8", bo, "candidate.approve", {"candidate_id": "cand-a", "revision": 1})
    )
    assert denied_approve.status is CommandStatus.REJECTED
    assert denied_approve.events[0].type == "topology.access_denied"
    assert shared.candidates(run_id)["cand-a"].approvals == {}

    bus.dispatch(
        _cmd(
            run_id,
            "c9",
            ada,
            "hypothesis.add",
            {"hypothesis_id": "H-ada", "statement": "Ada hypothesis"},
        )
    )
    denied_dismiss = bus.dispatch(
        _cmd(
            run_id,
            "c10",
            bo,
            "hypothesis.dismiss",
            {"hypothesis_id": "H-ada", "reason": "Attempted interference"},
        )
    )
    assert denied_dismiss.status is CommandStatus.REJECTED
    assert denied_dismiss.events[0].type == "topology.access_denied"
    assert shared.hypotheses(run_id)["H-ada"].status == "open"
