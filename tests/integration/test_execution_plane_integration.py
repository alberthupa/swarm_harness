"""Integration test exercising the full M4 execution plane on fakes + SQLite."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_codex import CodexHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.daemon import SwarmExecutionDaemon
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
from swarm_harness.core.kernel import ReplayEngine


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


@pytest.mark.integration
def test_execution_plane_end_to_end_topology_router_shared_state_interaction_and_trust(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()

    driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
    )
    storage = SqliteStorageAdapter(tmp_path / "run_store")
    sessions = FakeSessionAdapter()
    run_id = RunId("run_m4_integration")

    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    cy = Actor(kind=ActorKind.SWARM_AGENT, id="cy")

    try:
        daemon = SwarmExecutionDaemon(
            storage=storage,
            session_port=sessions,
            drivers={"codex": driver},
        )
        bus = daemon.bus

        bus.dispatch(_cmd(run_id, "c0", user, "run.create", {"aim": "Accelerate JSONL parser"}))
        bus.dispatch(
            _cmd(
                run_id,
                "c1",
                user,
                "agents.expand",
                {
                    "agents": [
                        {
                            "agent_id": "ada",
                            "harness": "codex",
                            "model": "default",
                            "options": {"cwd": str(ws), "permission_profile": "read_only"},
                        },
                        {
                            "agent_id": "bo",
                            "harness": "codex",
                            "model": "default",
                            "options": {"cwd": str(ws), "permission_profile": "read_only"},
                        },
                        {
                            "agent_id": "cy",
                            "harness": "codex",
                            "model": "default",
                            "options": {"cwd": str(ws), "permission_profile": "read_only"},
                        },
                    ]
                },
            )
        )
        # All 3 agents hold ref-counted trust leases on ws.
        assert len(driver.trust_journal.active_leases()) == 3

        # Phase 1: isolated + independent_exploration
        bus.dispatch(_cmd(run_id, "c2", user, "topology.reconfigure", {"graph": "isolated"}))
        bus.dispatch(
            _cmd(
                run_id,
                "c3",
                user,
                "interaction.switch",
                {"protocol": "independent_exploration", "config": {"min_proposals": 2}},
            )
        )
        # Isolated blocks inter-agent DMs; denied message is never delivered.
        dm_denied = bus.dispatch(
            _cmd(run_id, "c4", ada, "message.send", {"to": "bo", "body": "secret-leak"})
        )
        assert dm_denied.status is CommandStatus.REJECTED
        bo_sid = daemon.agent_manager.session_id_for(run_id, "bo")
        assert bo_sid is not None
        assert "secret-leak" not in sessions.read(bo_sid)

        # Ada and Bo independently publish hypotheses + candidates -> triggers phase exit.
        bus.dispatch(
            _cmd(run_id, "c5", ada, "hypothesis.add", {"hypothesis_id": "H1", "statement": "mmap"})
        )
        bus.dispatch(
            _cmd(
                run_id,
                "c6",
                ada,
                "candidate.publish",
                {"candidate_id": "cand-a", "summary": "mmap reader"},
            )
        )
        bus.dispatch(
            _cmd(
                run_id, "c7", bo, "hypothesis.add", {"hypothesis_id": "H2", "statement": "chunked"}
            )
        )
        bus.dispatch(
            _cmd(
                run_id,
                "c8",
                bo,
                "candidate.publish",
                {"candidate_id": "cand-b", "summary": "chunked reader"},
            )
        )

        # Phase 2: blackboard + peer_review
        bus.dispatch(_cmd(run_id, "c9", user, "topology.reconfigure", {"graph": "blackboard"}))
        bus.dispatch(_cmd(run_id, "c10", user, "interaction.switch", {"protocol": "peer_review"}))

        # Bo and Cy approve cand-a rev 1 -> triggers peer_review phase.exit_condition_met!
        bus.dispatch(
            _cmd(run_id, "c11", bo, "candidate.approve", {"candidate_id": "cand-a", "revision": 1})
        )
        bus.dispatch(
            _cmd(run_id, "c12", cy, "candidate.approve", {"candidate_id": "cand-a", "revision": 1})
        )

        exit_events = [
            ev for ev in bus.event_log.events(run_id) if ev.type == "phase.exit_condition_met"
        ]
        assert [ev.payload["protocol"] for ev in exit_events] == [
            "independent_exploration",
            "peer_review",
        ]

        # Cleanly stop all agents -> sessions removed and trust leases drop to 0!
        bus.dispatch(
            _cmd(
                run_id,
                "c13",
                user,
                "agents.reduce",
                {"agent_ids": ["ada", "bo", "cy"], "reason": "phase_done"},
            )
        )
        assert list(sessions.list_sessions(run_id=run_id)) == []
        assert driver.trust_journal.active_leases() == ()
        parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
        assert str(ws.resolve()) not in parsed.get("projects", {})

        # Deterministic replay from SQLite matches live projections identically!
        replayed = ReplayEngine(storage).replay(run_id).projections
        assert replayed == bus.state_store.projections(run_id)
        daemon.close()
    finally:
        storage.close()
