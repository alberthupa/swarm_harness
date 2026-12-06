"""Module tests for Execution-plane AgentManager (M4-T1, arch §10.1, §10.6)."""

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
    AgentLifecycleState,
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
    SessionEvent,
    SessionEventKind,
    SessionSpawnSpec,
    SessionState,
    TrustLease,
    TrustReconciliationReport,
)
from swarm_harness.core.kernel import CommandBus
from swarm_harness.core.planes.execution import AgentManager


class _FakeDriver:
    def __init__(self, harness_id: str = "fake") -> None:
        self._harness_id = harness_id
        self._desc = default_fake_capability_descriptor(harness_id)

    @property
    def harness_id(self) -> str:
        return self._harness_id

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._desc

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        model = request.model or "fake-model-default"
        effort = request.effort or "medium"
        argv = ("fake-cli", "--model", model, "--effort", effort)
        resolved = ResolvedLaunchSettings(
            harness=self._harness_id,
            harness_version=self._desc.harness_version,
            provider="fake",
            requested_model=model,
            resolved_model=model,
            requested_effort=request.effort,
            resolved_effort=effort,
            permission_profile=request.permission_profile,
            argv=argv,
            flags={"model": model, "effort": effort},
            cwd=request.cwd,
        )
        spec = SessionSpawnSpec(
            run_id=request.run_id,
            agent_id=request.agent_id,
            harness=self._harness_id,
            argv=argv,
            cwd=request.cwd,
            env=request.env,
            labels=request.labels,
            resolved_settings=resolved,
            capability_descriptor=self._desc,
        )
        return ResolvedLaunchPlan(
            spawn_spec=spec,
            resolved_settings=resolved,
            capability_descriptor=self._desc,
        )

    def setup_trust(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
    ) -> TrustLease:
        return TrustLease(
            lease_id=f"lease_{run_id}_{agent_id}",
            harness=self._harness_id,
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
            owner_pid=1,
        )

    def teardown_trust(self, lease: TrustLease) -> None:
        _ = lease

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        _ = active_run_ids
        return TrustReconciliationReport()


def _user_cmd(
    run_id: RunId,
    cmd_id: str,
    primitive: str,
    params: dict[str, object],
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{cmd_id}"),
        command_id=CommandId(cmd_id),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_agent_manager_spawn_lifecycle_events_and_kill_via_session_port() -> None:
    storage = InMemoryStorageAdapter()
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=storage)
    manager = AgentManager(bus, sessions, drivers={"fake": _FakeDriver()})
    run_id = RunId("run_agm_1")

    bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Lifecycle test"}))

    # 1. Spawn via bus -> emits agent.spawned and launches session via SessionPort.
    spawn_reply = bus.dispatch(
        _user_cmd(
            run_id,
            "c2",
            "agent.spawn",
            {"agent_id": "ada", "harness": "fake", "model": "fake-model-default", "role": "worker"},
        )
    )
    assert spawn_reply.status is CommandStatus.ACCEPTED
    assert [ev.type for ev in spawn_reply.events] == ["agent.spawned"]

    active_sessions = sessions.list_sessions(run_id=run_id)
    assert len(active_sessions) == 1
    sid = active_sessions[0].session_id
    assert manager.session_id_for(run_id, "ada") == sid

    # Duplicate spawn while active is rejected.
    dup = bus.dispatch(
        _user_cmd(
            run_id,
            "c3",
            "agent.spawn",
            {"agent_id": "ada", "harness": "fake", "model": "fake-model-default"},
        )
    )
    assert dup.status is CommandStatus.REJECTED
    assert dup.error_code == "agent_already_active"
    assert len(sessions.list_sessions(run_id=run_id)) == 1

    # 2. Drive full lifecycle through SessionEvent ingestion -> observe_session on bus.
    for seq_idx, (state, expected_extra_event) in enumerate(
        [
            (SessionState.WORKING, None),
            (SessionState.BLOCKED, "agent.blocked"),
            (SessionState.IDLE, None),
            (SessionState.DONE, "agent.done"),
        ],
        start=1,
    ):
        ev_reply = manager.ingest_session_event(
            SessionEvent(
                seq=seq_idx,
                kind=SessionEventKind.STATUS,
                session_id=sid,
                run_id=run_id,
                state=state,
                blocked_kind="permission_prompt" if state is SessionState.BLOCKED else None,
            )
        )
        assert ev_reply is not None
        assert ev_reply.status is CommandStatus.ACCEPTED
        emitted_types = [e.type for e in ev_reply.events]
        assert "agent.state.changed" in emitted_types
        if expected_extra_event is not None:
            assert expected_extra_event in emitted_types

    ada = manager.get_agent(run_id, "ada")
    assert ada is not None
    assert ada.status == AgentLifecycleState.DONE.value
    assert ada.session_id == sid

    # 3. Invalid transition (done -> working) is rejected through bus without mutating state.
    bad = manager.ingest_session_event(
        SessionEvent(
            seq=5,
            kind=SessionEventKind.STATUS,
            session_id=sid,
            run_id=run_id,
            state=SessionState.WORKING,
        )
    )
    assert bad is not None
    assert bad.status is CommandStatus.REJECTED
    assert bad.error_code == "invalid_agent_transition"
    ada_after_bad = manager.get_agent(run_id, "ada")
    assert ada_after_bad is not None
    assert ada_after_bad.status == AgentLifecycleState.DONE.value

    # 4. Kill stops and removes the session via SessionPort and emits agent.killed + agent.exited.
    kill_reply = bus.dispatch(
        _user_cmd(run_id, "c4", "agent.kill", {"agent_id": "ada", "reason": "done"})
    )
    assert kill_reply.status is CommandStatus.ACCEPTED
    assert [ev.type for ev in kill_reply.events] == ["agent.killed", "agent.exited"]
    assert list(sessions.list_sessions(run_id=run_id)) == []
    ada_killed = manager.get_agent(run_id, "ada")
    assert ada_killed is not None
    assert ada_killed.status == AgentLifecycleState.EXITED.value


@pytest.mark.module
def test_agent_manager_stall_exited_restart_expand_reduce_and_send() -> None:
    sessions = FakeSessionAdapter()
    bus = CommandBus(storage=InMemoryStorageAdapter())
    manager = AgentManager(bus, sessions, drivers={"fake": _FakeDriver()})
    run_id = RunId("run_agm_2")

    bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Expand/restart/stall"}))

    # Expand roster with 2 agents via bus.
    exp = bus.dispatch(
        _user_cmd(
            run_id,
            "c2",
            "agents.expand",
            {
                "agents": [
                    {"agent_id": "ada", "harness": "fake", "model": "fake-model-default"},
                    {"agent_id": "bo", "harness": "fake", "model": "fake-model-fast"},
                ]
            },
        )
    )
    assert exp.status is CommandStatus.ACCEPTED
    assert len(sessions.list_sessions(run_id=run_id)) == 2

    # Send directive to ada via agent.send -> delivered to FakeSessionAdapter.
    send_reply = bus.dispatch(
        _user_cmd(run_id, "c3", "agent.send", {"agent_id": "ada", "text": "Analyze parser"})
    )
    assert send_reply.status is CommandStatus.ACCEPTED
    ada_sid = manager.session_id_for(run_id, "ada")
    assert ada_sid is not None
    assert "Analyze parser" in sessions.read(ada_sid)

    # Report stall -> emits agent.health.changed + agent.stalled.
    stall_reply = manager.report_stall(run_id, "ada", reason="no progress for 5m")
    assert stall_reply.status is CommandStatus.ACCEPTED
    assert [e.type for e in stall_reply.events] == ["agent.health.changed", "agent.stalled"]
    ada_stalled = manager.get_agent(run_id, "ada")
    assert ada_stalled is not None
    assert ada_stalled.health == "stalled"

    # Observe unexpected exit with exit_code=137 -> emits agent.exited with exit_code.
    exit_reply = manager.ingest_session_event(
        SessionEvent(
            seq=1,
            kind=SessionEventKind.FINISHED,
            session_id=ada_sid,
            run_id=run_id,
            state=SessionState.EXITED,
            exit_code=137,
            reason="oom",
        )
    )
    assert exit_reply is not None
    assert exit_reply.status is CommandStatus.ACCEPTED
    exited_events = [e for e in exit_reply.events if e.type == "agent.exited"]
    assert len(exited_events) == 1
    assert exited_events[0].payload["exit_code"] == 137

    # Restart ada -> stops old session (if any) and spawns new session via SessionPort.
    restart_reply = bus.dispatch(
        _user_cmd(run_id, "c4", "agent.restart", {"agent_id": "ada", "reason": "recover_oom"})
    )
    assert restart_reply.status is CommandStatus.ACCEPTED
    ada_restarted = manager.get_agent(run_id, "ada")
    assert ada_restarted is not None
    assert ada_restarted.restarts == 1
    assert ada_restarted.status == AgentLifecycleState.STARTING.value
    new_sid = manager.session_id_for(run_id, "ada")
    assert new_sid is not None
    assert new_sid != ada_sid

    # Reduce roster removes both agents via SessionPort.
    red = bus.dispatch(
        _user_cmd(run_id, "c5", "agents.reduce", {"agent_ids": ["ada", "bo"], "reason": "cleanup"})
    )
    assert red.status is CommandStatus.ACCEPTED
    assert list(sessions.list_sessions(run_id=run_id)) == []
