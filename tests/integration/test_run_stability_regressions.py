"""Regression tests for growth_plan_14 post-mortem stability fixes (P0, P1, P2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.session_hc.adapter import _HC_STATUS_TO_STATE
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
from swarmh.adapters.surface import PackStore
from swarmh.core.daemon import SwarmDaemon
from swarmh.core.domain import (
    Actor,
    ActorKind,
    AgentSurface,
    Clock,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PhaseId,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    SessionState,
)
from swarmh.core.kernel import ManualClock
from swarmh.plugins.policy.recovery import RecoveryLadder


@dataclass(frozen=True)
class _FakePluginCtx:
    run_id: RunId
    state: Mapping[str, Any]
    clock: Clock
    plugin_id: str = "policy:rule_table"
    phase_id: PhaseId | None = None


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


@pytest.mark.unit
def test_hc_done_status_maps_to_idle_not_terminal_done() -> None:
    assert _HC_STATUS_TO_STATE["done"] is SessionState.IDLE


@pytest.mark.integration
def test_agent_restart_preserves_agy_surface_files(tmp_path: Path) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()
    pack_store = PackStore(tmp_path / "state")
    agy_driver = AgyHarnessDriver(
        agy_binary="agy",
        harness_version="1.6.4",
        settings_path=tmp_path / "agy_global_settings.json",
    )

    def surface_provider(
        run_id: RunId, agent_id: str, params: Mapping[str, Any]
    ) -> AgentSurface | None:
        _ = params
        surface_dir = str(
            tmp_path / "state" / "runs" / str(run_id) / "agents" / agent_id / "surface"
        )
        surface, _ = pack_store.build_surface(
            run_id=str(run_id),
            agent_id=agent_id,
            peers=(agent_id,),
            cwd=str(tmp_path),
            task="lead synthesis",
            surface_dir=surface_dir,
        )
        return surface

    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={"agy": agy_driver},
        clock=clock,
        surface_provider=surface_provider,
    )
    run_id = RunId("run_restart_surface")
    user = Actor(kind=ActorKind.USER, id="albert")
    ws = tmp_path / "ws"
    ws.mkdir()
    try:
        assert (
            daemon.bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "test restart"})).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    2,
                    user,
                    "agent.spawn",
                    {
                        "agent_id": "neon-lead",
                        "harness": "agy",
                        "model": "gemini-4-neon-medium",
                        "effort": "medium",
                        "options": {"cwd": str(ws), "permission_profile": "auto_workspace"},
                    },
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        settings_file = (
            tmp_path
            / "state"
            / "runs"
            / str(run_id)
            / "agents"
            / "neon-lead"
            / "surface"
            / "agy_settings.json"
        )
        assert settings_file.is_file()

        # Restarting the agent must NOT delete its newly materialized agy_settings.json.
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    3,
                    user,
                    "agent.restart",
                    {"agent_id": "neon-lead", "reason": "recovery: unresponsive"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert settings_file.is_file(), "agent.restart wiped agy_settings.json before spawn!"

        # Explicit kill tears down the trust lease and cleans up the surface dir.
        assert (
            daemon.bus.dispatch(
                _env(run_id, 4, user, "agent.kill", {"agent_id": "neon-lead", "reason": "done"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert not settings_file.exists()
    finally:
        daemon.close()
        storage.close()


@pytest.mark.integration
def test_swarm_agent_denied_run_lifecycle_and_empty_tree_id_normalized(tmp_path: Path) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()
    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={"fake": FakeHarnessDriver("fake")},
        clock=clock,
    )
    run_id = RunId("run_perm_and_tree")
    user = Actor(kind=ActorKind.USER, id="albert")
    worker = Actor(kind=ActorKind.SWARM_AGENT, id="qwen-1")
    ws = tmp_path / "ws"
    ws.mkdir()
    try:
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    1,
                    user,
                    "run.create",
                    {"aim": "test permissions", "approval_mode": "autonomous"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    2,
                    user,
                    "topology.reconfigure",
                    {"graph": "hierarchy", "parents": {"qwen-1": "neon-lead"}},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        for seq_i, aid in ((3, "neon-lead"), (4, "qwen-1")):
            assert (
                daemon.bus.dispatch(
                    _env(
                        run_id,
                        seq_i,
                        user,
                        "agent.spawn",
                        {
                            "agent_id": aid,
                            "harness": "fake",
                            "model": "fake-model-default",
                            "options": {"cwd": str(ws)},
                        },
                    )
                ).status
                is CommandStatus.ACCEPTED
            )

        # Even in autonomous mode, swarm_agent cannot fork, pause, resume, or terminate a run.
        for seq_i, (prim, params) in enumerate(
            [
                ("run.fork", {}),
                ("run.pause", {}),
                ("run.resume", {}),
                ("run.terminate", {"outcome": "aborted"}),
            ],
            start=5,
        ):
            res = daemon.bus.dispatch(_env(run_id, seq_i, worker, prim, params))
            assert res.status is CommandStatus.REJECTED, f"{prim} must be denied for swarm_agent"
            assert res.error_code == "actor_not_permitted"

        # Empty tree_id="" in candidate.publish is normalized to None instead of unknown_tree.
        pub = daemon.bus.dispatch(
            _env(
                run_id,
                10,
                worker,
                "candidate.publish",
                {
                    "candidate_id": "plan-1",
                    "summary": "draft plan",
                    "tree_id": "",
                },
            )
        )
        assert pub.status is CommandStatus.ACCEPTED, pub.reason

        # decision.switch("consensus") aliases cleanly to "unanimity" (never falls back to "none").
        sw = daemon.bus.dispatch(
            _env(run_id, 11, user, "decision.switch", {"protocol": "consensus"})
        )
        assert sw.status is CommandStatus.ACCEPTED, sw.reason
        assert daemon.bus.state_store.projections(run_id).run_state.decision_protocol == "unanimity"

        # Hierarchy brief for non-root worker includes hierarchy rules guidance.
        brief = daemon.interaction_engine.brief_for(run_id, "qwen-1")
        assert "Hierarchy rules:" in brief["text"]
        lead_brief = daemon.interaction_engine.brief_for(run_id, "neon-lead")
        assert "Hierarchy rules:" not in lead_brief["text"]
    finally:
        daemon.close()
        storage.close()


@pytest.mark.unit
def test_delegated_lead_recovery_exhaustion_escalates_with_options() -> None:
    ladder = RecoveryLadder()
    run_id = RunId("run_delegate_dead")
    ladder.activate(run_id, {"recovery": {"ladders": {"unresponsive": ["restart"]}}})
    clock = ManualClock()
    ctx = _FakePluginCtx(
        run_id=run_id,
        state={
            "decision_protocol": "delegated",
            "decision_config": {"delegate": "neon-lead"},
            "active_agents": ["neon-lead", "qwen-1"],
        },
        clock=clock,
    )
    ev1 = Event(
        event_id=EventId("ev_1"),
        run_id=run_id,
        seq=10,
        timestamp="2026-12-28T09:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="health_monitor"),
        type="agent.health.changed",
        payload={"agent_id": "neon-lead", "new_state": "unresponsive", "reason": "no_liveness"},
    )
    first = ladder.on_event(ctx, ev1)
    assert len(first) == 1 and isinstance(first[0], ProposedPrimitive)
    assert first[0].primitive.name == "agent.restart"

    ev2 = Event(
        event_id=EventId("ev_2"),
        run_id=run_id,
        seq=11,
        timestamp="2026-12-28T09:01:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="health_monitor"),
        type="agent.health.changed",
        payload={"agent_id": "neon-lead", "new_state": "unresponsive", "reason": "session_exited"},
    )
    second = ladder.on_event(ctx, ev2)
    assert len(second) == 1 and isinstance(second[0], ProposedPrimitive)
    assert second[0].primitive.name == "escalate"
    assert "delegated decision lead 'neon-lead'" in str(second[0].primitive.params["reason"])
    options = second[0].primitive.params.get("options")
    assert isinstance(options, list) and len(options) >= 2
