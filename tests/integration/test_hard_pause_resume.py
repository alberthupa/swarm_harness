"""Integration tests for hard pause/resume: session stop, restart survival, and respawn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
from swarmh.core.daemon import SwarmDaemon
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)
from swarmh.core.kernel import ManualClock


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


def _boot_daemon(
    storage: SqliteStorageAdapter,
    sessions: FakeSessionAdapter,
    clock: ManualClock,
    *,
    abandon_orphaned_runs: bool = True,
) -> SwarmDaemon:
    return SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={"fake": FakeHarnessDriver("fake")},
        clock=clock,
        reconcile_on_startup=True,
        abandon_orphaned_runs=abandon_orphaned_runs,
    )


@pytest.mark.integration
def test_hard_pause_stops_sessions_blocks_agents_and_resume_respawns_across_restart(
    tmp_path: Path,
) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()

    run_id = RunId("run_hard_pause")
    user = Actor(kind=ActorKind.USER, id="albert")
    a1 = Actor(kind=ActorKind.SWARM_AGENT, id="a1")
    a2 = Actor(kind=ActorKind.SWARM_AGENT, id="a2")
    ws1 = tmp_path / "ws_a1"
    ws2 = tmp_path / "ws_a2"
    ws1.mkdir()
    ws2.mkdir()

    try:
        daemon = _boot_daemon(storage, sessions, clock)
        try:
            daemon.bus.dispatch(
                _env(
                    run_id,
                    1,
                    user,
                    "run.create",
                    {"aim": "Climb Kaggle LB", "approval_mode": "autonomous"},
                )
            )
            daemon.bus.dispatch(
                _env(run_id, 2, user, "objective.propose", {"statement": "Beat target LB"})
            )
            daemon.bus.dispatch(
                _env(
                    run_id,
                    3,
                    user,
                    "config.propose",
                    {
                        "topology": "mesh",
                        "interaction": "emergent",
                        "decision": "consensus",
                        "agents": [
                            {
                                "agent_id": "a1",
                                "harness": "fake",
                                "model": "fake-1",
                                "options": {"cwd": str(ws1)},
                            },
                            {
                                "agent_id": "a2",
                                "harness": "fake",
                                "model": "fake-1",
                                "options": {"cwd": str(ws2)},
                            },
                        ],
                    },
                )
            )
            assert daemon.bus.state_store.projections(run_id).run_state.status == "running"
            live_before = sessions.list_sessions(run_id=run_id)
            assert len(live_before) == 2
            old_sids = {s.agent_id: s.session_id for s in live_before}

            # Publish a candidate before pausing so resume brief reflects progress.
            pub = daemon.bus.dispatch(
                _env(run_id, 10, a1, "candidate.publish", {"candidate_id": "c1", "summary": "v1"})
            )
            assert pub.status is CommandStatus.ACCEPTED

            # Pause stops all active agent sessions cleanly.
            pause_reply = daemon.bus.dispatch(
                _env(run_id, 11, user, "run.pause", {"reason": "daily quota reached"})
            )
            assert pause_reply.status is CommandStatus.ACCEPTED
            assert pause_reply.result["status"] == "paused"
            assert pause_reply.result["stopped_agents"] == ["a1", "a2"]
            assert sessions.list_sessions(run_id=run_id) == ()

            proj_paused = daemon.bus.state_store.projections(run_id)
            assert proj_paused.run_state.status == "paused"
            assert proj_paused.roster.agents["a1"].status == "exited"
            assert proj_paused.roster.agents["a2"].status == "exited"

            # Swarm agent mutations are rejected while paused.
            blocked = daemon.bus.dispatch(
                _env(run_id, 12, a2, "blackboard.post", {"topic": "progress", "body": "sneaky"})
            )
            assert blocked.status is CommandStatus.REJECTED
            assert blocked.error_code == "run_paused"
        finally:
            daemon.close()

        # Simulate an overnight daemon restart while paused (with abandon_orphaned_runs=True!).
        daemon2 = _boot_daemon(storage, sessions, clock, abandon_orphaned_runs=True)
        try:
            proj_after_restart = daemon2.bus.state_store.projections(run_id)
            assert proj_after_restart.run_state.status == "paused"
            assert sessions.list_sessions(run_id=run_id) == ()

            # Resume after restart cleanly respawns both paused agents in their original worktrees.
            resume_reply = daemon2.bus.dispatch(
                _env(run_id, 13, user, "run.resume", {"reason": "new UTC day quota reset"})
            )
            assert resume_reply.status is CommandStatus.ACCEPTED
            assert resume_reply.result["status"] == "running"
            assert resume_reply.result["resumed_agents"] == ["a1", "a2"]

            live_after = sessions.list_sessions(run_id=run_id)
            assert len(live_after) == 2
            new_sids = {s.agent_id: s.session_id for s in live_after}
            assert new_sids["a1"] != old_sids["a1"]
            assert new_sids["a2"] != old_sids["a2"]
            assert {s.agent_id: s.cwd for s in live_after} == {"a1": str(ws1), "a2": str(ws2)}

            # Both respawned sessions receive the resume continuation brief.
            for aid, sid in new_sids.items():
                msgs = sessions.received_messages(sid)
                assert msgs, f"expected resume continuation for {aid}"
                assert "[RUN RESUMED AFTER PAUSE]" in msgs[-1]
                assert "new UTC day quota reset" in msgs[-1]
                assert "1 candidate(s)" in msgs[-1]

            # Swarm agent mutations work again after resume.
            ok_post = daemon2.bus.dispatch(
                _env(
                    run_id,
                    14,
                    a2,
                    "blackboard.post",
                    {"topic": "progress", "body": "day 2 ready"},
                )
            )
            assert ok_post.status is CommandStatus.ACCEPTED

            # Second pause/resume cycle works identically.
            pause2 = daemon2.bus.dispatch(
                _env(run_id, 15, user, "run.pause", {"reason": "night 2"})
            )
            assert pause2.status is CommandStatus.ACCEPTED
            assert pause2.result["stopped_agents"] == ["a1", "a2"]
            assert sessions.list_sessions(run_id=run_id) == ()

            resume2 = daemon2.bus.dispatch(
                _env(run_id, 16, user, "run.resume", {"reason": "day 3"})
            )
            assert resume2.status is CommandStatus.ACCEPTED
            assert resume2.result["resumed_agents"] == ["a1", "a2"]
            live_cycle2 = sessions.list_sessions(run_id=run_id)
            assert len(live_cycle2) == 2

            # Terminate after resume must stop the NEW post-resume sessions (zero leaks!).
            term = daemon2.bus.dispatch(
                _env(run_id, 17, user, "run.terminate", {"outcome": "aborted", "reason": "done"})
            )
            assert term.status is CommandStatus.ACCEPTED
            assert sessions.list_sessions(run_id=run_id) == ()
        finally:
            daemon2.close()
    finally:
        storage.close()


@pytest.mark.integration
def test_checkpoint_metric_gte_rule_auto_pauses_on_daily_quota(tmp_path: Path) -> None:
    from swarmh.core.domain import Event, EventId
    from swarmh.plugins.policy.rule_table import PolicyRule, _rule_matches

    rule = PolicyRule(
        name="pause_on_daily_quota_reached",
        event_type="evaluation.checkpoint.completed",
        when={"checkpoint_metric_gte": {"submissions_used": 5}},
        actions=({"primitive": "run.pause", "params": {"reason": "daily quota reached"}},),
        once=False,
    )
    ev_below = Event(
        event_id=EventId("ev_q_1"),
        run_id=RunId("run_q"),
        seq=10,
        type="evaluation.checkpoint.completed",
        timestamp="2026-12-27T10:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="evaluator_service"),
        payload={"checkpoint": {"metrics": {"cand-1": {"lb_score": 0.838, "submissions_used": 4}}}},
    )
    ev_hit = Event(
        event_id=EventId("ev_q_2"),
        run_id=RunId("run_q"),
        seq=11,
        type="evaluation.checkpoint.completed",
        timestamp="2026-12-27T10:02:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="evaluator_service"),
        payload={"checkpoint": {"metrics": {"cand-2": {"lb_score": 0.839, "submissions_used": 5}}}},
    )
    assert _rule_matches(rule, {}, ev_below) is False
    assert _rule_matches(rule, {}, ev_hit) is True


@pytest.mark.integration
def test_critical_escalation_stops_sessions_and_resume_restarts_them(tmp_path: Path) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()

    run_id = RunId("run_crit_pause")
    user = Actor(kind=ActorKind.USER, id="albert")
    a1 = Actor(kind=ActorKind.SWARM_AGENT, id="a1")

    try:
        daemon = _boot_daemon(storage, sessions, clock)
        try:
            daemon.bus.dispatch(
                _env(run_id, 1, user, "run.create", {"aim": "Test", "approval_mode": "autonomous"})
            )
            daemon.bus.dispatch(
                _env(run_id, 2, user, "objective.propose", {"statement": "Do work"})
            )
            daemon.bus.dispatch(
                _env(
                    run_id,
                    3,
                    user,
                    "config.propose",
                    {
                        "topology": "mesh",
                        "interaction": "emergent",
                        "decision": "consensus",
                        "agents": [{"agent_id": "a1", "harness": "fake", "model": "fake-1"}],
                    },
                )
            )
            assert len(sessions.list_sessions(run_id=run_id)) == 1

            esc = daemon.bus.dispatch(
                _env(
                    run_id,
                    4,
                    a1,
                    "escalate",
                    {"reason": "5/5 daily submissions spent", "severity": "critical"},
                )
            )
            assert esc.status is CommandStatus.ACCEPTED
            assert daemon.bus.state_store.projections(run_id).run_state.status == "paused"
            assert sessions.list_sessions(run_id=run_id) == ()

            resumed = daemon.bus.dispatch(
                _env(run_id, 5, user, "run.resume", {"reason": "next day"})
            )
            assert resumed.status is CommandStatus.ACCEPTED
            assert resumed.result["resumed_agents"] == ["a1"]
            assert len(sessions.list_sessions(run_id=run_id)) == 1
        finally:
            daemon.close()
    finally:
        storage.close()
