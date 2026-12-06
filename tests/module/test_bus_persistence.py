"""Module tests for durable CommandBus persistence and post-commit ordering (M2-T5)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PendingEffect,
    PendingEffectStatus,
    PrimitiveMode,
    RunId,
    StoragePort,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
    load_projection_set,
)


class _RecordingDispatcher:
    def __init__(self, storage: StoragePort, *, delay_s: float = 0.0) -> None:
        self._storage = storage
        self._delay_s = delay_s
        self._lock = threading.Lock()
        self.dispatched: list[tuple[int, str, int]] = []

    def dispatch(self, effect: PendingEffect) -> None:
        # Verify post-commit invariant: event at `effect.at_seq` MUST already be committed!
        committed_seq = self._storage.last_seq(effect.run_id)
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        with self._lock:
            self.dispatched.append((effect.at_seq, effect.effect_id, committed_seq))


def _register_spawn_handler(bus: CommandBus) -> None:
    def handle_spawn(ctx: CommandContext) -> HandlerOutput:
        aid = str(ctx.envelope.params["agent_id"])
        harness = str(ctx.envelope.params["harness"])
        model = str(ctx.envelope.params["model"])
        session_id = f"sess_{ctx.envelope.run_id}_{aid}"
        return HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="agent.spawned",
                    payload={
                        "agent_id": aid,
                        "harness": harness,
                        "model": model,
                        "session_id": session_id,
                    },
                ),
            ),
            pending_effects=(
                PendingEffectSpec(
                    kind="session.spawn",
                    target_id=session_id,
                    payload={"agent_id": aid, "harness": harness, "model": model},
                    supports_dedup=True,
                ),
            ),
            result={"agent_id": aid, "session_id": session_id},
        )

    bus.register_handler("agent.spawn", handle_spawn)


@pytest.fixture(params=["in_memory", "sqlite"])
def storage(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[StoragePort]:
    if request.param == "in_memory":
        yield InMemoryStorageAdapter()
        return
    adapter = SqliteStorageAdapter(tmp_path / "bus_store")
    try:
        yield adapter
    finally:
        adapter.close()


@pytest.mark.module
def test_bus_commits_events_projections_and_effects_atomically_and_replays_after_restart(
    storage: StoragePort,
) -> None:
    run_id = RunId("run_durable_bus")
    dispatcher = _RecordingDispatcher(storage)
    bus = CommandBus(storage=storage, effect_dispatcher=dispatcher)
    _register_spawn_handler(bus)

    r1 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_1"),
            command_id=CommandId("cmd_create"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="run.create",
            params={"aim": "Durable run"},
            idempotency_key="create_once",
        )
    )
    assert r1.status is CommandStatus.ACCEPTED

    r2 = bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_2"),
            command_id=CommandId("cmd_spawn_bo"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="agent.spawn",
            params={"agent_id": "bo", "harness": "claude_code", "model": "claude-sonnet-4-6"},
            idempotency_key="spawn_bo_once",
        )
    )
    assert r2.status is CommandStatus.ACCEPTED
    assert len(dispatcher.dispatched) == 1
    at_seq, eff_id, committed_seq = dispatcher.dispatched[0]
    assert at_seq == 2
    assert committed_seq >= 2

    # Effect is marked COMPLETED after post-commit dispatch.
    effects = storage.load_pending_effects(run_id)
    assert len(effects) == 1
    assert effects[0].effect_id == eff_id
    assert effects[0].status is PendingEffectStatus.COMPLETED

    # Persisted projections match live bus state.
    persisted = load_projection_set(storage, run_id)
    assert persisted is not None
    assert persisted == bus.state_store.projections(run_id)
    assert "bo" in persisted.roster.agents

    # Simulate daemon restart: construct a brand-new CommandBus on the same StoragePort.
    dispatcher2 = _RecordingDispatcher(storage)
    restarted_bus = CommandBus(storage=storage, effect_dispatcher=dispatcher2)
    _register_spawn_handler(restarted_bus)

    assert restarted_bus.state_store.projections(run_id) == persisted
    assert restarted_bus.event_log.last_seq(run_id) == 2

    # Retrying with the same command_id or idempotency_key after restart replays recorded outcome
    # without emitting duplicate events or dispatching duplicate effects!
    replay_by_cmd = restarted_bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_2_retry"),
            command_id=CommandId("cmd_spawn_bo"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="agent.spawn",
            params={"agent_id": "bo", "harness": "claude_code", "model": "claude-sonnet-4-6"},
        )
    )
    assert replay_by_cmd.replayed is True
    assert replay_by_cmd.status is CommandStatus.ACCEPTED
    assert replay_by_cmd.event_ids == r2.event_ids

    replay_by_idem = restarted_bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_2_idem_retry"),
            command_id=CommandId("cmd_spawn_bo_new_id"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="agent.spawn",
            params={"agent_id": "bo", "harness": "claude_code", "model": "claude-sonnet-4-6"},
            idempotency_key="spawn_bo_once",
        )
    )
    assert replay_by_idem.replayed is True
    assert replay_by_idem.event_ids == r2.event_ids
    assert restarted_bus.event_log.last_seq(run_id) == 2
    assert storage.last_seq(run_id) == 2
    assert dispatcher2.dispatched == []


@pytest.mark.module
def test_bus_dispatches_zero_effects_when_commit_fails(tmp_path: Path) -> None:
    run_id = RunId("run_commit_fail")

    def fail_on_projections(stage: str) -> None:
        if stage == "after_projections":
            raise RuntimeError("Injected disk error before COMMIT")

    with SqliteStorageAdapter(tmp_path, on_commit_stage=fail_on_projections) as store:
        dispatcher = _RecordingDispatcher(store)
        bus = CommandBus(storage=store, effect_dispatcher=dispatcher)
        _register_spawn_handler(bus)

        with pytest.raises(RuntimeError, match="Injected disk error"):
            bus.dispatch(
                Envelope(
                    envelope_id=EnvelopeId("env_fail"),
                    command_id=CommandId("cmd_fail"),
                    run_id=run_id,
                    actor=Actor(kind=ActorKind.USER, id="albert"),
                    mode=PrimitiveMode.COMMAND,
                    primitive="agent.spawn",
                    params={
                        "agent_id": "bo",
                        "harness": "claude_code",
                        "model": "claude-sonnet-4-6",
                    },
                )
            )

        # Neither memory nor disk changed, and ZERO post-commit effects ran.
        assert dispatcher.dispatched == []
        assert bus.event_log.last_seq(run_id) == 0
        assert store.last_seq(run_id) == 0
        assert list(store.load_pending_effects(run_id)) == []
        assert "bo" not in bus.state_store.projections(run_id).roster.agents


@pytest.mark.module
def test_concurrent_bus_commits_preserve_strict_post_commit_dispatch_order(
    storage: StoragePort,
) -> None:
    run_id = RunId("run_concurrent_order")
    dispatcher = _RecordingDispatcher(storage, delay_s=0.002)
    bus = CommandBus(storage=storage, effect_dispatcher=dispatcher)
    _register_spawn_handler(bus)

    total = 12

    def spawn_one(idx: int) -> None:
        reply = bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_c_{idx}"),
                command_id=CommandId(f"cmd_c_{idx}"),
                run_id=run_id,
                actor=Actor(kind=ActorKind.USER, id="albert"),
                mode=PrimitiveMode.COMMAND,
                primitive="agent.spawn",
                params={
                    "agent_id": f"agent_{idx}",
                    "harness": "codex",
                    "model": "gpt-5.4",
                },
            )
        )
        assert reply.status is CommandStatus.ACCEPTED

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(spawn_one, range(total)))

    assert storage.last_seq(run_id) == total
    assert len(dispatcher.dispatched) == total

    dispatched_seqs = [at_seq for at_seq, _, _ in dispatcher.dispatched]
    assert dispatched_seqs == list(range(1, total + 1)), (
        f"Post-commit dispatch order violated commit sequence: {dispatched_seqs}"
    )
    # Every dispatch must have observed its event already committed in storage.
    for at_seq, _, committed_seq in dispatcher.dispatched:
        assert committed_seq >= at_seq
