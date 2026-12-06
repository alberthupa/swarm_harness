"""Pure unit tests for all five rebuildable projections (M2-T3)."""

from __future__ import annotations

import json

import pytest

from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.domain import (
    ALL_PROJECTION_NAMES,
    Actor,
    ActorKind,
    ApprovalMode,
    Event,
    EventId,
    PhaseId,
    RunId,
    RunProjectionSet,
    SequenceConflictError,
)
from swarm_harness.core.kernel import (
    apply_event_to_projections,
    fold_events,
    initial_projections,
    load_projection_set,
    save_projection_set,
)


def _ev(
    run_id: RunId,
    seq: int,
    event_type: str,
    payload: dict[str, object],
    *,
    actor: Actor | None = None,
    phase_id: PhaseId | None = None,
) -> Event:
    return Event(
        event_id=EventId(f"ev_{run_id}_{seq:06d}"),
        run_id=run_id,
        seq=seq,
        type=event_type,
        timestamp=f"2026-12-06T15:00:{seq:02d}Z",
        actor=actor if actor is not None else Actor(kind=ActorKind.USER, id="albert"),
        payload=payload,
        phase_id=phase_id,
    )


def _sample_lifecycle_stream(run_id: RunId) -> list[Event]:
    user = Actor(kind=ActorKind.USER, id="albert")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    usage_svc = Actor(kind=ActorKind.SERVICE, id="usage_meter")
    health_svc = Actor(kind=ActorKind.SERVICE, id="health_monitor")
    session_svc = Actor(kind=ActorKind.SERVICE, id="session_observer")

    return [
        _ev(
            run_id,
            1,
            "run.created",
            {
                "aim": "Build query optimizer",
                "approval_mode": "supervised",
                "budget": {"max_tokens": 50000, "max_cost_usd": 5.0, "max_turns": 40},
            },
            actor=user,
        ),
        _ev(
            run_id,
            2,
            "phase.started",
            {"phase_id": "phase_explore"},
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            3,
            "agent.spawned",
            {
                "agent_id": "bo",
                "harness": "claude_code",
                "model": "claude-sonnet-4-6",
                "role": "proposer",
                "effort": "high",
                "session_id": "sess_bo_1",
            },
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            4,
            "agent.spawned",
            {
                "agent_id": "ada",
                "harness": "codex",
                "model": "gpt-5.4",
                "role": "reviewer",
                "session_id": "sess_ada_1",
            },
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            5,
            "topology.reconfigured",
            {
                "graph": "blackboard",
                "edges": [["bo", "ada"], ["ada", "bo"]],
                "roles": {"bo": "proposer", "ada": "reviewer"},
            },
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            6,
            "interaction.switched",
            {"protocol": "peer_review"},
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            7,
            "decision.switched",
            {"protocol": "unanimity"},
            actor=user,
            phase_id=PhaseId("phase_explore"),
        ),
        _ev(
            run_id,
            8,
            "internal.signal.recorded",
            {
                "primitive": "observe_session",
                "params": {"session_id": "sess_bo_1", "agent_id": "bo", "state": "working"},
            },
            actor=session_svc,
        ),
        _ev(
            run_id,
            9,
            "internal.signal.recorded",
            {
                "primitive": "agent.health.changed",
                "params": {
                    "agent_id": "ada",
                    "previous_state": "healthy",
                    "new_state": "degraded",
                    "reason": "slow response",
                },
            },
            actor=health_svc,
        ),
        _ev(
            run_id,
            10,
            "internal.signal.recorded",
            {
                "primitive": "agent.usage",
                "params": {
                    "agent_id": "bo",
                    "input_tokens": 1200,
                    "output_tokens": 450,
                    "cost_usd": 0.125,
                },
            },
            actor=usage_svc,
        ),
        _ev(
            run_id,
            11,
            "agent.usage.recorded",
            {"agent_id": "ada", "input_tokens": 800, "output_tokens": 200, "cost_usd": 0.075},
            actor=usage_svc,
        ),
        _ev(
            run_id,
            12,
            "budget.updated",
            {"max_cost_usd": 10.0, "max_wall_seconds": 900},
            actor=user,
        ),
        _ev(
            run_id,
            13,
            "candidate.published",
            {
                "candidate_id": "cand-a",
                "summary": "Hash join planner",
                "artifact_ref": "artifacts/cand-a.patch",
                "tree_commit": "abc1234",
            },
            actor=bo,
        ),
        _ev(
            run_id,
            14,
            "candidate.objected",
            {"candidate_id": "cand-a", "revision": 1, "reason": "Missing NULL edge case"},
            actor=ada,
        ),
        _ev(
            run_id,
            15,
            "candidate.published",
            {
                "candidate_id": "cand-a",
                "summary": "Hash join planner + NULL guard",
                "tree_commit": "def5678",
            },
            actor=bo,
        ),
        _ev(
            run_id,
            16,
            "candidate.approved",
            {"candidate_id": "cand-a", "revision": 2, "note": "LGTM"},
            actor=ada,
        ),
        _ev(
            run_id,
            17,
            "pairing.replaced",
            {
                "agent_id": "ada",
                "harness": "claude_code",
                "model": "claude-opus-4-6",
                "reason": "quota_exhausted",
            },
            actor=user,
        ),
        _ev(
            run_id,
            18,
            "lock.updated",
            {"dimension": "topology", "locked": True},
            actor=user,
        ),
        _ev(
            run_id,
            19,
            "run.terminated",
            {
                "outcome": "accepted",
                "reason": "Unanimous approval + tests passed",
                "selected_candidate_id": "cand-a",
            },
            actor=user,
        ),
    ]


@pytest.mark.unit
def test_five_projections_fold_all_domain_aspects() -> None:
    run_id = RunId("run_proj_full")
    events = _sample_lifecycle_stream(run_id)
    proj = fold_events(run_id, events)

    assert proj.at_seq == 19
    assert set(proj.as_projection_map().keys()) == set(ALL_PROJECTION_NAMES)

    # 1. Run state projection
    rs = proj.run_state
    assert rs.status == "terminated"
    assert rs.aim == "Build query optimizer"
    assert rs.approval_mode is ApprovalMode.SUPERVISED
    assert rs.current_phase_id == PhaseId("phase_explore")
    assert rs.interaction_protocol == "peer_review"
    assert rs.decision_protocol == "unanimity"
    assert rs.locks == ("topology",)
    assert rs.outcome == "accepted"
    assert rs.selected_candidate_id == "cand-a"
    assert rs.revisions["run"] == 2
    assert rs.revisions["topology"] == 1
    assert rs.revisions["budget"] == 2

    # 2. Roster projection
    roster = proj.roster
    assert set(roster.agents.keys()) == {"bo", "ada"}
    assert roster.agents["bo"].status == "working"
    assert roster.agents["bo"].harness == "claude_code"
    assert roster.agents["ada"].health == "degraded"
    assert roster.agents["ada"].harness == "claude_code"
    assert roster.agents["ada"].model == "claude-opus-4-6"
    assert len(roster.agents["ada"].pairing_history) == 2

    # 3. Topology projection
    topo = proj.topology
    assert topo.graph == "blackboard"
    assert topo.revision == 1
    assert topo.edges == (("ada", "bo"), ("bo", "ada"))
    assert dict(topo.roles) == {"ada": "reviewer", "bo": "proposer"}
    assert len(topo.history) == 1

    # 4. Budget projection
    budget = proj.budget
    assert budget.max_tokens == 50000
    assert budget.max_cost_usd == 10.0
    assert budget.max_wall_seconds == 900
    assert budget.max_turns == 40
    assert budget.used_input_tokens == 2000
    assert budget.used_output_tokens == 650
    assert budget.used_total_tokens == 2650
    assert budget.used_cost_usd == 0.2
    assert budget.used_turns == 2
    assert budget.by_agent["bo"].total_tokens == 1650
    assert budget.by_agent["ada"].cost_usd == 0.075

    # 5. Candidates projection
    cands = proj.candidates
    assert cands.selected_candidate_id == "cand-a"
    cand = cands.candidates["cand-a"]
    assert cand.author_id == "bo"
    assert cand.current_revision == 2
    assert cand.tree_commit == "def5678"
    assert cand.status == "selected"
    assert len(cand.revisions) == 2
    assert len(cand.objections) == 1
    assert cand.approvals["ada"]["revision"] == 2


@pytest.mark.unit
def test_projection_rebuild_matches_incremental_snapshot_and_json_round_trip() -> None:
    run_id = RunId("run_proj_rebuild")
    events = _sample_lifecycle_stream(run_id)
    storage = InMemoryStorageAdapter()

    # Incrementally apply events and persist projections like a live runtime.
    live = initial_projections(run_id)
    for ev in events:
        storage.append_events(run_id, [ev])
        live = apply_event_to_projections(live, ev)
        save_projection_set(storage, live)

    live_snapshot = load_projection_set(storage, run_id)
    assert live_snapshot is not None
    assert live_snapshot.to_dict() == live.to_dict()

    # Wipe projections completely and rebuild solely from the append-only event log.
    storage.delete_projections(run_id)
    assert load_projection_set(storage, run_id) is None

    rebuilt = fold_events(run_id, storage.load_events(run_id))
    assert json.dumps(rebuilt.to_dict(), sort_keys=True) == json.dumps(
        live_snapshot.to_dict(), sort_keys=True
    )

    # Round-trip RunProjectionSet through dict serialization.
    round_tripped = RunProjectionSet.from_dict(json.loads(json.dumps(rebuilt.to_dict())))
    assert round_tripped == rebuilt


@pytest.mark.unit
def test_projection_fold_rejects_sequence_gap_or_wrong_run() -> None:
    run_id = RunId("run_proj_err")
    empty = initial_projections(run_id)

    with pytest.raises(SequenceConflictError):
        apply_event_to_projections(empty, _ev(run_id, 2, "run.created", {"aim": "gap"}))

    with pytest.raises(ValueError, match="Cannot fold event"):
        apply_event_to_projections(empty, _ev(RunId("other"), 1, "run.created", {"aim": "wrong"}))
