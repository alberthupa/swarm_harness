"""SQLite + events.jsonl atomicity, crash-recovery, and layout contract tests (M2-T2)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandOutcomeRecord,
    CommandStatus,
    CommitBatch,
    EnvelopeId,
    Event,
    EventId,
    PendingEffect,
    RunId,
)
from swarm_harness.core.kernel import ReplayEngine, fold_events


def _event(run_id: RunId, seq: int, event_type: str = "topology.reconfigured") -> Event:
    return Event(
        event_id=EventId(f"ev_{run_id}_{seq:06d}"),
        run_id=run_id,
        seq=seq,
        type=event_type,
        timestamp=f"2026-12-06T15:00:{seq:02d}Z",
        actor=Actor(kind=ActorKind.USER, id="albert"),
        payload={"graph": f"g_{seq}"},
    )


@pytest.mark.contract
def test_sqlite_storage_layout_matches_arch_spec(tmp_path: Path) -> None:
    run_id = RunId("run_layout_1")
    with SqliteStorageAdapter(tmp_path) as store:
        ev1 = _event(run_id, 1, "run.created")
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(ev1,),
                projections={"run_state": {"at_seq": 1}},
            )
        )
        store.save_blob(run_id, "transcripts/bo.txt", b"hello")

        assert (tmp_path / "ledger.db").is_file()
        assert (tmp_path / "runs" / "run_layout_1" / "events.jsonl").is_file()
        assert (
            tmp_path / "runs" / "run_layout_1" / "artifacts" / "transcripts" / "bo.txt"
        ).is_file()
        jsonl_events = store.load_events_from_jsonl(run_id)
        assert [e.to_json() for e in jsonl_events] == [ev1.to_json()]


@pytest.mark.contract
@pytest.mark.parametrize("fail_stage", ["after_events", "after_projections", "before_commit"])
def test_sqlite_mid_transaction_failure_persists_zero_partial_writes(
    tmp_path: Path,
    fail_stage: str,
) -> None:
    run_id = RunId(f"run_fail_{fail_stage}")

    # Seed seq 1 cleanly first.
    with SqliteStorageAdapter(tmp_path) as store:
        ev1 = _event(run_id, 1, "run.created")
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(ev1,),
                projections={"run_state": {"at_seq": 1, "status": "ok"}},
            )
        )

    def inject_crash(stage: str) -> None:
        if stage == fail_stage:
            raise RuntimeError(f"Simulated mid-tx crash at {stage}")

    # Attempt seq 2 commit with injected mid-transaction failure.
    with SqliteStorageAdapter(tmp_path, on_commit_stage=inject_crash) as failing_store:
        ev2 = _event(run_id, 2, "topology.reconfigured")
        batch = CommitBatch(
            run_id=run_id,
            expected_last_seq=1,
            events=(ev2,),
            projections={"run_state": {"at_seq": 2, "status": "CORRUPTED"}},
            pending_effects=(
                PendingEffect(
                    effect_id="eff_aborted",
                    run_id=run_id,
                    at_seq=2,
                    kind="session.spawn",
                    target_id="sess_aborted",
                ),
            ),
            command_outcome=CommandOutcomeRecord(
                command_id=CommandId("cmd_aborted"),
                envelope_id=EnvelopeId("env_aborted"),
                run_id=run_id,
                status=CommandStatus.ACCEPTED,
                event_ids=(ev2.event_id,),
                at_seq=2,
            ),
        )
        with pytest.raises(RuntimeError, match="Simulated mid-tx crash"):
            failing_store.commit(batch)

    # Reopen from disk and prove zero partial writes persisted anywhere.
    with SqliteStorageAdapter(tmp_path) as fresh_store:
        assert fresh_store.last_seq(run_id) == 1
        assert [e.seq for e in fresh_store.load_events(run_id)] == [1]
        assert [e.seq for e in fresh_store.load_events_from_jsonl(run_id)] == [1]
        assert fresh_store.load_projection(run_id, "run_state") == {"at_seq": 1, "status": "ok"}
        assert list(fresh_store.load_pending_effects(run_id)) == []
        assert fresh_store.load_command_outcome(run_id, command_id=CommandId("cmd_aborted")) is None


@pytest.mark.contract
def test_sqlite_reopen_repairs_truncated_or_lagging_events_jsonl(tmp_path: Path) -> None:
    run_id = RunId("run_jsonl_repair")

    def crash_before_jsonl(stage: str) -> None:
        if stage == "after_sqlite_before_jsonl":
            raise RuntimeError("Crash after SQLite COMMIT before JSONL mirror")

    # Commit seq 1 normally.
    with SqliteStorageAdapter(tmp_path) as store:
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(_event(run_id, 1, "run.created"),),
            )
        )

    # Commit seq 2, crashing right after SQLite COMMIT before JSONL append.
    with (
        SqliteStorageAdapter(tmp_path, on_commit_stage=crash_before_jsonl) as store,
        pytest.raises(RuntimeError, match="before JSONL mirror"),
    ):
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=1,
                events=(_event(run_id, 2, "topology.reconfigured"),),
            )
        )

    # Also append a torn/truncated JSON fragment simulating SIGKILL mid-write to events.jsonl.
    jsonl_path = tmp_path / "runs" / "run_jsonl_repair" / "events.jsonl"
    with open(jsonl_path, "ab") as fh:
        fh.write(b'{"event_id": "ev_torn_partial')

    # Reopening automatically truncates the corrupt tail and mirrors committed seq 2.
    with SqliteStorageAdapter(tmp_path) as recovered:
        sqlite_events = recovered.load_events(run_id)
        jsonl_events = recovered.load_events_from_jsonl(run_id)
        assert [e.seq for e in sqlite_events] == [1, 2]
        assert [e.to_json() for e in jsonl_events] == [e.to_json() for e in sqlite_events]


@pytest.mark.contract
def test_sqlite_hard_process_kill_mid_commit_leaves_consistent_db(tmp_path: Path) -> None:
    """Prove hard process exit (`os._exit(137)`) mid-transaction leaves zero partial state."""
    run_id = RunId("run_sigkill")
    with SqliteStorageAdapter(tmp_path) as store:
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(_event(run_id, 1, "run.created"),),
                projections={"run_state": {"at_seq": 1}},
            )
        )

    child_script = (
        "import os\n"
        "from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter\n"
        "from swarm_harness.core.domain import (\n"
        "    Actor, ActorKind, CommitBatch, Event, EventId, PendingEffect, RunId\n"
        ")\n"
        "def crash(stage):\n"
        "    if stage == 'after_projections':\n"
        "        os._exit(137)\n"
        f"store = SqliteStorageAdapter({str(tmp_path)!r}, on_commit_stage=crash)\n"
        "rid = RunId('run_sigkill')\n"
        "ev2 = Event(\n"
        "    event_id=EventId('ev_run_sigkill_000002'),\n"
        "    run_id=rid,\n"
        "    seq=2,\n"
        "    type='topology.reconfigured',\n"
        "    timestamp='2026-12-06T15:00:02Z',\n"
        "    actor=Actor(kind=ActorKind.USER, id='albert'),\n"
        "    payload={'graph': 'star'},\n"
        ")\n"
        "eff = PendingEffect(\n"
        "    effect_id='eff_killed', run_id=rid, at_seq=2,\n"
        "    kind='session.spawn', target_id='s1',\n"
        ")\n"
        "store.commit(CommitBatch(\n"
        "    run_id=rid,\n"
        "    expected_last_seq=1,\n"
        "    events=(ev2,),\n"
        "    projections={'run_state': {'at_seq': 2}},\n"
        "    pending_effects=(eff,),\n"
        "))\n"
    )
    proc = subprocess.run([sys.executable, "-c", child_script], check=False)
    assert proc.returncode == 137

    with SqliteStorageAdapter(tmp_path) as recovered:
        assert recovered.last_seq(run_id) == 1
        assert [e.seq for e in recovered.load_events(run_id)] == [1]
        assert [e.seq for e in recovered.load_events_from_jsonl(run_id)] == [1]
        assert recovered.load_projection(run_id, "run_state") == {"at_seq": 1}
        assert list(recovered.load_pending_effects(run_id)) == []

        # Subsequent commits continue cleanly after recovery.
        recovered.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=1,
                events=(_event(run_id, 2, "topology.reconfigured"),),
                projections={"run_state": {"at_seq": 2}},
            )
        )
        assert recovered.last_seq(run_id) == 2
        assert [e.seq for e in recovered.load_events_from_jsonl(run_id)] == [1, 2]


@pytest.mark.contract
@pytest.mark.replay
def test_sqlite_replay_from_db_and_events_jsonl_match_identically(tmp_path: Path) -> None:
    run_id = RunId("run_sqlite_replay")
    user = Actor(kind=ActorKind.USER, id="albert")
    events = [
        Event(
            event_id=EventId("ev_sr_1"),
            run_id=run_id,
            seq=1,
            type="run.created",
            timestamp="2026-12-06T15:00:01Z",
            actor=user,
            payload={"aim": "SQLite replay", "approval_mode": "supervised"},
        ),
        Event(
            event_id=EventId("ev_sr_2"),
            run_id=run_id,
            seq=2,
            type="agent.spawned",
            timestamp="2026-12-06T15:00:02Z",
            actor=user,
            payload={
                "agent_id": "bo",
                "harness": "claude_code",
                "model": "claude-sonnet-4-6",
                "role": "proposer",
            },
        ),
        Event(
            event_id=EventId("ev_sr_3"),
            run_id=run_id,
            seq=3,
            type="topology.reconfigured",
            timestamp="2026-12-06T15:00:03Z",
            actor=user,
            payload={"graph": "mesh"},
        ),
        Event(
            event_id=EventId("ev_sr_4"),
            run_id=run_id,
            seq=4,
            type="candidate.published",
            timestamp="2026-12-06T15:00:04Z",
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
            payload={"candidate_id": "cand-1", "summary": "v1", "tree_commit": "abc"},
        ),
    ]

    with SqliteStorageAdapter(tmp_path) as store:
        store.append_events(run_id, events)
        engine = ReplayEngine(store)
        rebuilt = engine.rebuild_projections(run_id)

        # Replay from standalone events.jsonl must match SQLite projections byte-for-byte.
        jsonl_events = store.load_events_from_jsonl(run_id)
        from_jsonl = fold_events(run_id, jsonl_events)
        assert json.dumps(from_jsonl.to_dict(), sort_keys=True) == json.dumps(
            rebuilt.to_dict(), sort_keys=True
        )

        # Delete SQLite projections, reopen DB, and rebuild -> still exact match.
        store.delete_projections(run_id)

    with SqliteStorageAdapter(tmp_path) as reopened:
        rebuilt_after_wipe = ReplayEngine(reopened).rebuild_projections(run_id)
        assert json.dumps(rebuilt_after_wipe.to_dict(), sort_keys=True) == json.dumps(
            rebuilt.to_dict(), sort_keys=True
        )
        # Reconnect at after_seq=2 reproduces exact final state.
        reconnected = ReplayEngine(reopened).reconnect(run_id, after_seq=2)
        assert [e.seq for e in reconnected.delta_events] == [3, 4]
        assert reconnected.current == rebuilt
