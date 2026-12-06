"""Shared StoragePort adapter conformance kit (M2-T1, M2-T2, arch §16.1)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    BlobNotFoundError,
    CommandId,
    CommandOutcomeRecord,
    CommandStatus,
    CommitBatch,
    EnvelopeId,
    Event,
    EventId,
    PendingEffect,
    PendingEffectStatus,
    PhaseId,
    RunId,
    SequenceConflictError,
    StorageError,
    StoragePort,
)


def _make_event(
    run_id: RunId,
    seq: int,
    *,
    event_type: str = "topology.reconfigured",
    payload: dict[str, object] | None = None,
    phase_id: PhaseId | None = None,
    cause: EventId | None = None,
) -> Event:
    return Event(
        event_id=EventId(f"ev_{run_id}_{seq:06d}"),
        run_id=run_id,
        seq=seq,
        type=event_type,
        timestamp=f"2026-12-06T15:00:{seq:02d}Z",
        actor=Actor(kind=ActorKind.USER, id="albert"),
        payload=dict(payload) if payload is not None else {"graph": "mesh"},
        phase_id=phase_id,
        cause=cause,
    )


@pytest.fixture(params=["in_memory", "sqlite"])
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[StoragePort]:
    """Parametrized StoragePort fixture run against every StoragePort adapter."""
    if request.param == "in_memory":
        yield InMemoryStorageAdapter()
        return
    if request.param == "sqlite":
        adapter = SqliteStorageAdapter(tmp_path / "sqlite_store")
        try:
            yield adapter
        finally:
            adapter.close()
        return
    msg = f"Unknown storage adapter param: {request.param}"
    raise ValueError(msg)


@pytest.mark.contract
def test_storage_satisfies_protocol(storage: StoragePort) -> None:
    assert isinstance(storage, StoragePort)


@pytest.mark.contract
def test_append_and_load_event_ranges_and_isolation(storage: StoragePort) -> None:
    run_a = RunId("run_a")
    run_b = RunId("run_b")

    assert storage.last_seq(run_a) == 0
    assert list(storage.load_events(run_a)) == []

    ev1 = _make_event(run_a, 1, event_type="run.created", payload={"aim": "A"})
    ev2 = _make_event(
        run_a,
        2,
        event_type="topology.reconfigured",
        payload={"graph": "star"},
        phase_id=PhaseId("phase_1"),
        cause=ev1.event_id,
    )
    ev3 = _make_event(run_a, 3, event_type="interaction.switched", payload={"protocol": "debate"})
    ev_b1 = _make_event(run_b, 1, event_type="run.created", payload={"aim": "B"})

    storage.append_events(run_a, [ev1, ev2])
    storage.append_events(run_a, [ev3])
    storage.append_events(run_b, [ev_b1])

    assert storage.last_seq(run_a) == 3
    assert storage.last_seq(run_b) == 1
    assert set(storage.list_runs()) == {run_a, run_b}

    loaded_all = storage.load_events(run_a)
    assert [e.seq for e in loaded_all] == [1, 2, 3]
    assert loaded_all[1].phase_id == PhaseId("phase_1")
    assert loaded_all[1].cause == ev1.event_id

    loaded_after_1 = storage.load_events(run_a, after_seq=1)
    assert [e.seq for e in loaded_after_1] == [2, 3]

    loaded_window = storage.load_events(run_a, after_seq=1, up_to_seq=2)
    assert [e.seq for e in loaded_window] == [2]

    loaded_empty = storage.load_events(run_a, after_seq=3)
    assert list(loaded_empty) == []

    # Returned events must be isolated from caller mutation.
    loaded_all[0].payload["aim"] = "MUTATED"
    assert storage.load_events(run_a)[0].payload["aim"] == "A"


@pytest.mark.contract
def test_append_rejects_non_contiguous_sequence_or_wrong_run(storage: StoragePort) -> None:
    run_a = RunId("run_seq_a")
    run_b = RunId("run_seq_b")

    # Gap at start (seq=2 when last_seq=0)
    with pytest.raises(SequenceConflictError):
        storage.append_events(run_a, [_make_event(run_a, 2)])
    assert storage.last_seq(run_a) == 0

    storage.append_events(run_a, [_make_event(run_a, 1)])

    # Duplicate seq=1
    with pytest.raises(SequenceConflictError):
        storage.append_events(run_a, [_make_event(run_a, 1)])
    assert storage.last_seq(run_a) == 1

    # Wrong run_id in batch
    with pytest.raises(StorageError):
        storage.append_events(run_a, [_make_event(run_b, 2)])
    assert storage.last_seq(run_a) == 1


@pytest.mark.contract
def test_projections_save_load_overwrite_and_delete(storage: StoragePort) -> None:
    run_a = RunId("run_proj_a")
    run_b = RunId("run_proj_b")

    assert storage.load_projection(run_a, "run_state") is None

    payload = {"at_seq": 1, "aim": "Build", "nested": {"k": "v"}}
    storage.save_projection(run_a, "run_state", payload)
    storage.save_projection(run_b, "run_state", {"at_seq": 1, "aim": "Other"})

    # Mutating caller dict after save must not affect stored projection.
    payload["nested"] = {"k": "mutated"}
    loaded = storage.load_projection(run_a, "run_state")
    assert loaded == {"at_seq": 1, "aim": "Build", "nested": {"k": "v"}}

    # Overwrite works cleanly.
    storage.save_projection(run_a, "run_state", {"at_seq": 2, "aim": "Updated"})
    assert storage.load_projection(run_a, "run_state") == {"at_seq": 2, "aim": "Updated"}

    # Delete removes only target run's projections.
    storage.delete_projections(run_a)
    assert storage.load_projection(run_a, "run_state") is None
    assert storage.load_projection(run_b, "run_state") == {"at_seq": 1, "aim": "Other"}


@pytest.mark.contract
def test_blobs_round_trip_and_path_safety(storage: StoragePort) -> None:
    run_a = RunId("run_blob_a")
    content = b"\x00\x01swarm-artifact-payload\xff\n"

    ref = storage.save_blob(run_a, "transcripts/agent_bo.log", content)
    assert ref
    assert storage.load_blob(run_a, "transcripts/agent_bo.log") == content

    # Overwrite blob
    storage.save_blob(run_a, "transcripts/agent_bo.log", b"updated")
    assert storage.load_blob(run_a, "transcripts/agent_bo.log") == b"updated"

    # Missing blob raises BlobNotFoundError
    with pytest.raises(BlobNotFoundError):
        storage.load_blob(run_a, "transcripts/missing.log")

    # Path traversal and invalid keys rejected
    for bad_key in ("", "../escape.txt", "/etc/passwd", "a/../../b", "a/\x00b"):
        with pytest.raises(StorageError):
            storage.save_blob(run_a, bad_key, b"x")


@pytest.mark.contract
def test_atomic_commit_persists_all_artifacts_together(storage: StoragePort) -> None:
    run_id = RunId("run_atomic_ok")
    ev1 = _make_event(run_id, 1, event_type="run.created", payload={"aim": "Atomic"})
    effect = PendingEffect(
        effect_id="eff_run_atomic_ok_1_0",
        run_id=run_id,
        at_seq=1,
        kind="session.spawn",
        target_id="sess_bo_1",
        payload={"agent_id": "bo", "harness": "claude"},
        supports_dedup=True,
    )
    outcome = CommandOutcomeRecord(
        command_id=CommandId("cmd_1"),
        envelope_id=EnvelopeId("env_1"),
        run_id=run_id,
        status=CommandStatus.ACCEPTED,
        event_ids=(ev1.event_id,),
        at_seq=1,
        idempotency_key="idem_1",
        result={"run_id": str(run_id)},
    )
    batch = CommitBatch(
        run_id=run_id,
        expected_last_seq=0,
        events=(ev1,),
        projections={"run_state": {"at_seq": 1, "aim": "Atomic"}},
        pending_effects=(effect,),
        command_outcome=outcome,
    )

    storage.commit(batch)

    assert [e.event_id for e in storage.load_events(run_id)] == [ev1.event_id]
    assert storage.load_projection(run_id, "run_state") == {"at_seq": 1, "aim": "Atomic"}
    effects = storage.load_pending_effects(run_id)
    assert len(effects) == 1
    assert effects[0].effect_id == effect.effect_id
    assert effects[0].status is PendingEffectStatus.PENDING
    assert storage.load_command_outcome(run_id, command_id=CommandId("cmd_1")) == outcome
    assert storage.load_command_outcome(run_id, idempotency_key="idem_1") == outcome


@pytest.mark.contract
def test_atomic_commit_rolls_back_completely_on_conflict_or_error(storage: StoragePort) -> None:
    run_id = RunId("run_atomic_rb")
    ev1 = _make_event(run_id, 1, event_type="run.created", payload={"aim": "Initial"})
    storage.commit(
        CommitBatch(
            run_id=run_id,
            expected_last_seq=0,
            events=(ev1,),
            projections={"run_state": {"at_seq": 1, "aim": "Initial"}},
        )
    )

    # 1. Stale expected_last_seq must roll back everything (no partial projection/effect/outcome).
    bad_seq_batch = CommitBatch(
        run_id=run_id,
        expected_last_seq=0,  # stale! actual is 1
        events=(_make_event(run_id, 2),),
        projections={"run_state": {"at_seq": 2, "aim": "CORRUPTED"}},
        pending_effects=(
            PendingEffect(
                effect_id="eff_should_not_exist",
                run_id=run_id,
                at_seq=2,
                kind="session.send",
                target_id="sess_1",
            ),
        ),
        command_outcome=CommandOutcomeRecord(
            command_id=CommandId("cmd_bad_seq"),
            envelope_id=EnvelopeId("env_bad_seq"),
            run_id=run_id,
            status=CommandStatus.ACCEPTED,
            at_seq=2,
        ),
    )
    with pytest.raises(SequenceConflictError):
        storage.commit(bad_seq_batch)

    assert storage.last_seq(run_id) == 1
    assert storage.load_projection(run_id, "run_state") == {"at_seq": 1, "aim": "Initial"}
    assert list(storage.load_pending_effects(run_id)) == []
    assert storage.load_command_outcome(run_id, command_id=CommandId("cmd_bad_seq")) is None

    # 2. Invalid pending effect (mismatched run_id) must roll back events + projections too.
    bad_eff_batch = CommitBatch(
        run_id=run_id,
        expected_last_seq=1,
        events=(_make_event(run_id, 2),),
        projections={"run_state": {"at_seq": 2, "aim": "CORRUPTED_2"}},
        pending_effects=(
            PendingEffect(
                effect_id="eff_wrong_run",
                run_id=RunId("other_run"),
                at_seq=2,
                kind="session.spawn",
                target_id="sess_2",
            ),
        ),
    )
    with pytest.raises(StorageError):
        storage.commit(bad_eff_batch)

    assert storage.last_seq(run_id) == 1
    assert storage.load_projection(run_id, "run_state") == {"at_seq": 1, "aim": "Initial"}
    assert list(storage.load_pending_effects(run_id)) == []


@pytest.mark.contract
def test_pending_effects_status_filtering_and_transitions(storage: StoragePort) -> None:
    run_id = RunId("run_eff")
    e1 = PendingEffect(
        effect_id="eff_1",
        run_id=run_id,
        at_seq=1,
        kind="session.spawn",
        target_id="sess_a",
        supports_dedup=True,
    )
    e2 = PendingEffect(
        effect_id="eff_2",
        run_id=run_id,
        at_seq=1,
        kind="session.send",
        target_id="sess_a",
        supports_dedup=False,
    )
    storage.commit(
        CommitBatch(
            run_id=run_id,
            expected_last_seq=0,
            events=(_make_event(run_id, 1),),
            pending_effects=(e1, e2),
        )
    )

    updated_1 = storage.update_pending_effect(
        run_id,
        "eff_1",
        status=PendingEffectStatus.DISPATCHING,
        attempts=1,
    )
    assert updated_1.status is PendingEffectStatus.DISPATCHING
    assert updated_1.attempts == 1

    updated_2 = storage.update_pending_effect(
        run_id,
        "eff_2",
        status=PendingEffectStatus.AMBIGUOUS,
        attempts=1,
        last_error="crash during non-dedup send",
    )
    assert updated_2.status is PendingEffectStatus.AMBIGUOUS
    assert updated_2.last_error == "crash during non-dedup send"

    dispatching = storage.load_pending_effects(run_id, statuses=[PendingEffectStatus.DISPATCHING])
    assert [e.effect_id for e in dispatching] == ["eff_1"]

    ambiguous = storage.load_pending_effects(statuses=[PendingEffectStatus.AMBIGUOUS])
    assert [e.effect_id for e in ambiguous] == ["eff_2"]


@pytest.mark.contract
def test_concurrent_commits_maintain_strict_monotonic_sequences(storage: StoragePort) -> None:
    run_id = RunId("run_concurrent")
    lock = threading.Lock()
    total = 20

    def worker(idx: int) -> None:
        # Retry loop on optimistic SequenceConflictError simulating concurrent writers.
        while True:
            cur_seq = storage.last_seq(run_id)
            ev = _make_event(
                run_id,
                cur_seq + 1,
                event_type="topology.reconfigured",
                payload={"graph": "mesh", "worker": idx},
            )
            batch = CommitBatch(
                run_id=run_id,
                expected_last_seq=cur_seq,
                events=(ev,),
                projections={"run_state": {"at_seq": cur_seq + 1, "last_worker": idx}},
            )
            try:
                storage.commit(batch)
                return
            except SequenceConflictError:
                with lock:
                    pass

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(total)))

    events = storage.load_events(run_id)
    assert len(events) == total
    assert [e.seq for e in events] == list(range(1, total + 1))
    assert sorted(int(e.payload["worker"]) for e in events) == list(range(total))
