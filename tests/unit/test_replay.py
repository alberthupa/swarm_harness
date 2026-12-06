"""Deterministic replay, reconnect semantics, and randomized stream property tests (M2-T4)."""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    PhaseId,
    RunId,
)
from swarm_harness.core.kernel import (
    ReplayEngine,
    fold_events,
    load_projection_set,
    replay,
    save_projection_set,
)


def _generate_random_event_stream(run_id: RunId, seed: int, length: int) -> list[Event]:
    """Deterministically synthesize a rich, valid randomized event stream of length `length`."""
    rng = random.Random(seed)
    events: list[Event] = []
    agents: list[str] = []
    candidates: dict[str, int] = {}
    pending_cmds: list[str] = []
    user = Actor(kind=ActorKind.USER, id="albert")
    usage_svc = Actor(kind=ActorKind.SERVICE, id="usage_meter")
    health_svc = Actor(kind=ActorKind.SERVICE, id="health_monitor")

    for seq in range(1, length + 1):
        event_id = EventId(f"ev_{run_id}_{seq:06d}")
        ts = f"2026-12-06T15:{(seq // 60) % 60:02d}:{seq % 60:02d}Z"

        if seq == 1:
            events.append(
                Event(
                    event_id=event_id,
                    run_id=run_id,
                    seq=seq,
                    type="run.created",
                    timestamp=ts,
                    actor=user,
                    payload={
                        "aim": f"Random aim seed={seed}",
                        "approval_mode": rng.choice(["autonomous", "supervised", "manual"]),
                        "budget": {
                            "max_tokens": rng.randint(10000, 100000),
                            "max_cost_usd": round(rng.uniform(1.0, 20.0), 2),
                        },
                    },
                )
            )
            continue

        choices = [
            "topology.reconfigured",
            "interaction.switched",
            "decision.switched",
            "lock.updated",
            "budget.updated",
            "agent.spawned",
            "primitive.pending_approval",
            "primitive.rejected",
            "phase.started",
            "run.paused",
            "run.resumed",
        ]
        if agents:
            choices.extend(
                [
                    "agent.usage.recorded",
                    "agent.health.changed",
                    "agent.state.changed",
                    "pairing.replaced",
                    "candidate.published",
                    "agent.killed",
                ]
            )
        if candidates and agents:
            choices.extend(["candidate.approved", "candidate.objected"])
        if pending_cmds:
            choices.extend(["approval.granted", "approval.denied"])

        etype = rng.choice(choices)
        actor = user
        phase_id: PhaseId | None = None
        payload: dict[str, Any]

        if etype == "topology.reconfigured":
            graph = rng.choice(["isolated", "mesh", "star", "blackboard", "ring", "hierarchy"])
            edges = [[agents[0], agents[-1]]] if len(agents) >= 2 else []
            payload = {"graph": graph, "edges": edges}
        elif etype == "interaction.switched":
            payload = {"protocol": rng.choice(["independent", "deliberation", "peer_review"])}
        elif etype == "decision.switched":
            payload = {"protocol": rng.choice(["unanimity", "majority", "best_of_n", "truth_wins"])}
        elif etype == "lock.updated":
            payload = {
                "dimension": rng.choice(["topology", "interaction", "agents", "budget"]),
                "locked": rng.choice([True, False]),
            }
        elif etype == "budget.updated":
            payload = {
                "max_tokens": rng.randint(20000, 200000),
                "max_cost_usd": round(rng.uniform(2.0, 50.0), 2),
                "max_turns": rng.randint(10, 100),
            }
        elif etype == "agent.spawned":
            aid = f"agent_{len(agents) + 1}"
            agents.append(aid)
            payload = {
                "agent_id": aid,
                "harness": rng.choice(["claude_code", "codex", "opencode"]),
                "model": rng.choice(["claude-sonnet-4-6", "gpt-5.4", "gemini-3.1-pro"]),
                "role": rng.choice(["proposer", "reviewer", "worker"]),
                "session_id": f"sess_{aid}_{seq}",
            }
        elif etype == "agent.usage.recorded":
            actor = usage_svc
            payload = {
                "agent_id": rng.choice(agents),
                "input_tokens": rng.randint(10, 500),
                "output_tokens": rng.randint(10, 300),
                "cost_usd": round(rng.uniform(0.001, 0.25), 4),
            }
        elif etype == "agent.health.changed":
            actor = health_svc
            payload = {
                "agent_id": rng.choice(agents),
                "previous_state": "healthy",
                "new_state": rng.choice(["healthy", "degraded", "stalled"]),
                "reason": "probe",
            }
        elif etype == "agent.state.changed":
            payload = {
                "agent_id": rng.choice(agents),
                "state": rng.choice(["working", "idle", "blocked", "done"]),
            }
        elif etype == "pairing.replaced":
            payload = {
                "agent_id": rng.choice(agents),
                "harness": rng.choice(["claude_code", "codex"]),
                "model": rng.choice(["claude-opus-4-6", "gpt-5.4"]),
                "reason": "limit_fallback",
            }
        elif etype == "agent.killed":
            payload = {"agent_id": rng.choice(agents)}
        elif etype == "candidate.published":
            author = rng.choice(agents)
            actor = Actor(kind=ActorKind.SWARM_AGENT, id=author)
            cid = f"cand_{rng.randint(1, 3)}"
            next_rev = candidates.get(cid, 0) + 1
            candidates[cid] = next_rev
            payload = {
                "candidate_id": cid,
                "summary": f"Revision {next_rev} by {author}",
                "tree_commit": f"commit_{seq:04x}",
            }
        elif etype == "candidate.approved":
            reviewer = rng.choice(agents)
            actor = Actor(kind=ActorKind.SWARM_AGENT, id=reviewer)
            cid = rng.choice(list(candidates.keys()))
            payload = {"candidate_id": cid, "revision": candidates[cid], "note": "ok"}
        elif etype == "candidate.objected":
            reviewer = rng.choice(agents)
            actor = Actor(kind=ActorKind.SWARM_AGENT, id=reviewer)
            cid = rng.choice(list(candidates.keys()))
            payload = {
                "candidate_id": cid,
                "revision": candidates[cid],
                "reason": "needs test",
            }
        elif etype == "primitive.pending_approval":
            cmd_id = f"cmd_pending_{seq}"
            pending_cmds.append(cmd_id)
            payload = {
                "command_id": cmd_id,
                "envelope_id": f"env_{seq}",
                "primitive": "topology.reconfigure",
                "params": {"graph": "mesh"},
                "reason": "supervised",
                "code": "requires_approval",
            }
        elif etype in {"approval.granted", "approval.denied"}:
            cmd_id = pending_cmds.pop(0)
            payload = {"command_id": cmd_id, "reason": "user decision"}
        elif etype == "primitive.rejected":
            payload = {
                "command_id": f"cmd_rej_{seq}",
                "envelope_id": f"env_rej_{seq}",
                "primitive": "topology.reconfigure",
                "reason": "locked",
                "error_code": "dimension_locked",
            }
        elif etype == "phase.started":
            pid = f"phase_{seq}"
            phase_id = PhaseId(pid)
            payload = {"phase_id": pid}
        else:
            payload = {"reason": "test"}

        events.append(
            Event(
                event_id=event_id,
                run_id=run_id,
                seq=seq,
                type=etype,
                timestamp=ts,
                actor=actor,
                payload=payload,
                phase_id=phase_id,
            )
        )

    return events


@pytest.mark.unit
@pytest.mark.replay
def test_replay_from_zero_and_from_offset_n_match_expected_snapshots() -> None:
    run_id = RunId("run_replay_basic")
    storage = InMemoryStorageAdapter()
    events = _generate_random_event_stream(run_id, seed=42, length=25)
    storage.append_events(run_id, events)

    engine = ReplayEngine(storage)
    full = engine.replay(run_id, after_seq=0)
    assert full.from_seq == 0
    assert full.at_seq == 25
    assert len(full.events) == 25
    assert full.used_snapshot is False

    # Reconstruct point-in-time snapshot at seq=10, then replay from after_seq=10.
    snap_10 = engine.replay(run_id, after_seq=0, up_to_seq=10).projections
    assert snap_10.at_seq == 10

    # With explicit base_snapshot at N=10:
    from_10_with_snap = engine.replay(run_id, after_seq=10, base_snapshot=snap_10)
    assert from_10_with_snap.used_snapshot is True
    assert [e.seq for e in from_10_with_snap.events] == list(range(11, 26))
    assert from_10_with_snap.projections == full.projections

    # With persisted snapshot at N=10 (no base_snapshot passed):
    save_projection_set(storage, snap_10)
    from_10_stored = replay(storage, run_id, after_seq=10)
    assert from_10_stored.used_snapshot is True
    assert from_10_stored.projections == full.projections

    # Without stored snapshot at N=15 (falls back to folding prefix [1..15] then tail (15..25]):
    from_15 = engine.replay(run_id, after_seq=15)
    assert from_15.used_snapshot is False
    assert [e.seq for e in from_15.events] == list(range(16, 26))
    assert from_15.projections == full.projections


@pytest.mark.unit
@pytest.mark.replay
def test_reconnect_semantics_snapshot_plus_after_seq() -> None:
    run_id = RunId("run_reconnect")
    storage = InMemoryStorageAdapter()
    events = _generate_random_event_stream(run_id, seed=7, length=20)
    storage.append_events(run_id, events[:12])

    engine = ReplayEngine(storage)
    rebuilt_12 = engine.rebuild_projections(run_id)
    assert rebuilt_12.at_seq == 12
    assert load_projection_set(storage, run_id) == rebuilt_12

    # More events arrive while client is disconnected (projections stay at 12 until rebuilt).
    storage.append_events(run_id, events[12:])

    # 1. Fresh client connect uses stored snapshot at 12 + delta events 13..20.
    fresh_conn = engine.reconnect(run_id)
    assert fresh_conn.snapshot.at_seq == 12
    assert [e.seq for e in fresh_conn.delta_events] == list(range(13, 21))
    assert fresh_conn.current == fold_events(run_id, events)

    # 2. Client reconnecting with its cached snapshot at seq=12 receives exact delta 13..20.
    cached_conn = engine.reconnect(run_id, after_seq=12, client_snapshot=rebuilt_12)
    assert cached_conn.snapshot == rebuilt_12
    assert [e.seq for e in cached_conn.delta_events] == list(range(13, 21))
    assert cached_conn.current == fresh_conn.current

    # 3. Client reconnecting with only after_seq=5 receives snapshot@5 + delta 6..20.
    seq_conn = engine.reconnect(run_id, after_seq=5)
    assert seq_conn.snapshot.at_seq == 5
    assert [e.seq for e in seq_conn.delta_events] == list(range(6, 21))
    assert seq_conn.current == fresh_conn.current


@pytest.mark.unit
@pytest.mark.replay
def test_replay_validation_rejects_invalid_offsets_and_mismatched_snapshots() -> None:
    run_id = RunId("run_replay_err")
    storage = InMemoryStorageAdapter()
    storage.append_events(run_id, _generate_random_event_stream(run_id, seed=1, length=5))
    engine = ReplayEngine(storage)
    snap_3 = engine.replay(run_id, up_to_seq=3).projections

    with pytest.raises(ValueError, match="after_seq must be >= 0"):
        engine.replay(run_id, after_seq=-1)

    with pytest.raises(ValueError, match="up_to_seq"):
        engine.replay(run_id, after_seq=4, up_to_seq=2)

    with pytest.raises(ValueError, match="must equal after_seq"):
        engine.replay(run_id, after_seq=4, base_snapshot=snap_3)

    with pytest.raises(ValueError, match="log only reaches"):
        engine.replay(run_id, after_seq=99)


@pytest.mark.unit
@pytest.mark.replay
@pytest.mark.parametrize("seed", range(1, 61))
def test_property_random_event_streams_deterministic_and_split_associative(seed: int) -> None:
    """Across 60 random event streams, replay is deterministic and split-associative."""
    rng = random.Random(seed * 1009)
    length = rng.randint(0, 45)
    run_id = RunId(f"run_prop_{seed}")
    events = _generate_random_event_stream(run_id, seed=seed, length=length)

    storage = InMemoryStorageAdapter()
    storage.append_events(run_id, events)
    engine = ReplayEngine(storage)

    # 1. Determinism: two independent full replays produce byte-identical canonical JSON.
    r1 = engine.replay(run_id, after_seq=0)
    r2 = engine.replay(run_id, after_seq=0)
    canonical_full = json.dumps(r1.projections.to_dict(), sort_keys=True)
    assert canonical_full == json.dumps(r2.projections.to_dict(), sort_keys=True)
    assert r1.at_seq == length

    # 2. Split associativity across multiple cut points k in [0..length]:
    #    replay(0 -> k) + replay(after_seq=k) == replay(0 -> length).
    sample_splits = sorted({0, length, length // 2, rng.randint(0, length)})
    for split_seq in sample_splits:
        prefix = engine.replay(run_id, after_seq=0, up_to_seq=split_seq)
        assert prefix.at_seq == split_seq
        resumed = engine.replay(run_id, after_seq=split_seq, base_snapshot=prefix.projections)
        assert json.dumps(resumed.projections.to_dict(), sort_keys=True) == canonical_full
        assert [e.seq for e in resumed.events] == list(range(split_seq + 1, length + 1))
