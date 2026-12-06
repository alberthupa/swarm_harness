"""Module tests for startup crash recovery and restart reconciliation (M2-T5, arch §8.5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    CommitBatch,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    ExternalTargetState,
    PendingEffect,
    PendingEffectStatus,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import (
    CommandBus,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
    RestartReconciler,
    load_projection_set,
)


class _FakeProbe:
    def __init__(self, states_by_target: dict[str, ExternalTargetState]) -> None:
        self._states = dict(states_by_target)
        self.inspected: list[str] = []

    def inspect(self, effect: PendingEffect) -> ExternalTargetState:
        self.inspected.append(effect.target_id)
        return self._states.get(effect.target_id, ExternalTargetState.NOT_FOUND)


class _CountingDispatcher:
    def __init__(self, *, fail_targets: set[str] | None = None) -> None:
        self._fail_targets = set(fail_targets) if fail_targets else set()
        self.dispatched_targets: list[str] = []

    def dispatch(self, effect: PendingEffect) -> None:
        self.dispatched_targets.append(effect.target_id)
        if effect.target_id in self._fail_targets:
            raise RuntimeError(f"Simulated crash dispatching {effect.target_id}")


@pytest.mark.module
def test_reconcile_recovers_crash_mid_commit_and_stale_projections(tmp_path: Path) -> None:
    run_id = RunId("run_crash_mid_commit")

    # 1. Commit seq 1 cleanly.
    with SqliteStorageAdapter(tmp_path) as store:
        ev1 = Event(
            event_id=EventId("ev_rec_1"),
            run_id=run_id,
            seq=1,
            type="run.created",
            timestamp="2026-12-06T15:00:01Z",
            actor=Actor(kind=ActorKind.USER, id="albert"),
            payload={"aim": "Recover cleanly", "approval_mode": "supervised"},
        )
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(ev1,),
                projections={},  # Simulate missing/stale projections to test rebuild too
            )
        )

    # 2. Simulate crash mid-commit on seq 2 (after events insert, before COMMIT).
    def crash_mid_tx(stage: str) -> None:
        if stage == "after_events":
            raise RuntimeError("Power loss mid-commit")

    with (
        SqliteStorageAdapter(tmp_path, on_commit_stage=crash_mid_tx) as crashing_store,
        pytest.raises(RuntimeError, match="Power loss mid-commit"),
    ):
        ev2 = Event(
            event_id=EventId("ev_rec_2"),
            run_id=run_id,
            seq=2,
            type="topology.reconfigured",
            timestamp="2026-12-06T15:00:02Z",
            actor=Actor(kind=ActorKind.USER, id="albert"),
            payload={"graph": "star"},
        )
        crashing_store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=1,
                events=(ev2,),
                pending_effects=(
                    PendingEffect(
                        effect_id="eff_never_committed",
                        run_id=run_id,
                        at_seq=2,
                        kind="session.spawn",
                        target_id="sess_ghost",
                    ),
                ),
            )
        )

    # 3. Restart: reconcile recovers consistent state, rebuilds projections, zero side effects.
    with SqliteStorageAdapter(tmp_path) as recovered:
        dispatcher = _CountingDispatcher()
        probe = _FakeProbe({})
        report = RestartReconciler(recovered, probe=probe, dispatcher=dispatcher).reconcile()

        assert report.runs_checked == (run_id,)
        assert report.projections_rebuilt == (run_id,)
        assert dispatcher.dispatched_targets == []
        assert recovered.last_seq(run_id) == 1
        assert [e.seq for e in recovered.load_events_from_jsonl(run_id)] == [1]

        proj = load_projection_set(recovered, run_id)
        assert proj is not None
        assert proj.at_seq == 1
        assert proj.run_state.aim == "Recover cleanly"

        # Calling reconcile a second time is an idempotent no-op.
        report2 = RestartReconciler(recovered, probe=probe, dispatcher=dispatcher).reconcile()
        assert report2.projections_rebuilt == ()
        assert dispatcher.dispatched_targets == []


@pytest.mark.module
def test_reconcile_deduplicates_active_targets_and_records_ambiguous_non_dedup_sends(
    tmp_path: Path,
) -> None:
    run_id = RunId("run_reconcile_effects")

    with SqliteStorageAdapter(tmp_path) as store:
        ev1 = Event(
            event_id=EventId("ev_eff_1"),
            run_id=run_id,
            seq=1,
            type="run.created",
            timestamp="2026-12-06T15:00:01Z",
            actor=Actor(kind=ActorKind.USER, id="albert"),
            payload={"aim": "Reconcile effects", "approval_mode": "supervised"},
        )
        effects = (
            # A) Crash mid-dispatch, but session ALREADY ACTIVE externally -> reconcile, NO resend!
            PendingEffect(
                effect_id="eff_already_active",
                run_id=run_id,
                at_seq=1,
                kind="session.spawn",
                target_id="sess_bo",
                supports_dedup=True,
                status=PendingEffectStatus.DISPATCHING,
                attempts=1,
            ),
            # B) Crash post-commit BEFORE dispatch (PENDING, attempts=0), NOT_FOUND -> dispatch once
            PendingEffect(
                effect_id="eff_never_started",
                run_id=run_id,
                at_seq=1,
                kind="session.spawn",
                target_id="sess_ada",
                supports_dedup=True,
                status=PendingEffectStatus.PENDING,
                attempts=0,
            ),
            # C) Crash mid-dispatch, NOT_FOUND, supports_dedup=True -> safe retry
            PendingEffect(
                effect_id="eff_dedup_retry",
                run_id=run_id,
                at_seq=1,
                kind="evaluation.run",
                target_id="eval_job_1",
                supports_dedup=True,
                status=PendingEffectStatus.DISPATCHING,
                attempts=1,
            ),
            # D) Crash mid-dispatch, NOT_FOUND, supports_dedup=False -> AMBIGUOUS, NO blind resend!
            PendingEffect(
                effect_id="eff_nondedup_send",
                run_id=run_id,
                at_seq=1,
                kind="session.send",
                target_id="sess_bo_msg_42",
                supports_dedup=False,
                status=PendingEffectStatus.DISPATCHING,
                attempts=1,
            ),
            # E) External state UNKNOWN, supports_dedup=False -> AMBIGUOUS, NO blind resend!
            PendingEffect(
                effect_id="eff_unknown_nondedup",
                run_id=run_id,
                at_seq=1,
                kind="session.send",
                target_id="sess_mystery_msg",
                supports_dedup=False,
                status=PendingEffectStatus.PENDING,
                attempts=0,
            ),
        )
        store.commit(
            CommitBatch(
                run_id=run_id,
                expected_last_seq=0,
                events=(ev1,),
                pending_effects=effects,
            )
        )

    # Restart and reconcile!
    with SqliteStorageAdapter(tmp_path) as recovered:
        probe = _FakeProbe(
            {
                "sess_bo": ExternalTargetState.ACTIVE,
                "sess_ada": ExternalTargetState.NOT_FOUND,
                "eval_job_1": ExternalTargetState.NOT_FOUND,
                "sess_bo_msg_42": ExternalTargetState.NOT_FOUND,
                "sess_mystery_msg": ExternalTargetState.UNKNOWN,
            }
        )
        dispatcher = _CountingDispatcher()
        report = RestartReconciler(recovered, probe=probe, dispatcher=dispatcher).reconcile()

        # 1. Already-active target reconciled WITHOUT duplicate dispatch.
        assert report.reconciled_completed == ("eff_already_active",)
        assert "sess_bo" not in dispatcher.dispatched_targets

        # 2. Never-started PENDING and dedup-capable DISPATCHING targets dispatched exactly once.
        assert set(report.retried_completed) == {"eff_never_started", "eff_dedup_retry"}
        assert set(dispatcher.dispatched_targets) == {"sess_ada", "eval_job_1"}
        assert len(dispatcher.dispatched_targets) == 2

        # 3. Non-dedup ambiguous deliveries recorded, NEVER blindly resent.
        ambig_ids = {a.effect_id for a in report.ambiguous_deliveries}
        assert ambig_ids == {"eff_nondedup_send", "eff_unknown_nondedup"}
        assert "sess_bo_msg_42" not in dispatcher.dispatched_targets
        assert "sess_mystery_msg" not in dispatcher.dispatched_targets

        # 4. Verify persisted statuses in SQLite.
        by_id = {e.effect_id: e for e in recovered.load_pending_effects(run_id)}
        assert by_id["eff_already_active"].status is PendingEffectStatus.COMPLETED
        assert by_id["eff_never_started"].status is PendingEffectStatus.COMPLETED
        assert by_id["eff_never_started"].attempts == 1
        assert by_id["eff_dedup_retry"].status is PendingEffectStatus.COMPLETED
        assert by_id["eff_dedup_retry"].attempts == 2
        assert by_id["eff_nondedup_send"].status is PendingEffectStatus.AMBIGUOUS
        assert by_id["eff_unknown_nondedup"].status is PendingEffectStatus.AMBIGUOUS

        # 5. Re-running reconciliation produces zero duplicate side effects.
        report_again = RestartReconciler(recovered, probe=probe, dispatcher=dispatcher).reconcile()
        assert report_again.reconciled_completed == ()
        assert report_again.retried_completed == ()
        assert report_again.ambiguous_deliveries == ()
        assert len(dispatcher.dispatched_targets) == 2


@pytest.mark.module
def test_bus_crash_mid_dispatch_recovers_with_zero_duplicate_spawns_and_idempotent_retry(
    tmp_path: Path,
) -> None:
    """End-to-end: CommandBus crashes right after external spawn before marking COMPLETED."""
    run_id = RunId("run_e2e_crash_dispatch")
    live_external_sessions: set[str] = set()

    class _CrashingAfterSpawnDispatcher:
        def __init__(self) -> None:
            self.spawn_calls = 0

        def dispatch(self, effect: PendingEffect) -> None:
            self.spawn_calls += 1
            # External session IS created, then daemon crashes before bus marks COMPLETED!
            live_external_sessions.add(effect.target_id)
            raise RuntimeError("Daemon crashed right after external spawn!")

    def register_spawn(bus: CommandBus) -> None:
        bus.register_handler(
            "agent.spawn",
            lambda ctx: HandlerOutput(
                events=(
                    EmittedEvent(
                        event_type="agent.spawned",
                        payload={
                            "agent_id": ctx.envelope.params["agent_id"],
                            "harness": ctx.envelope.params["harness"],
                            "model": ctx.envelope.params["model"],
                            "session_id": f"sess_{ctx.envelope.params['agent_id']}",
                        },
                    ),
                ),
                pending_effects=(
                    PendingEffectSpec(
                        kind="session.spawn",
                        target_id=f"sess_{ctx.envelope.params['agent_id']}",
                        supports_dedup=True,
                    ),
                ),
                result={"session_id": f"sess_{ctx.envelope.params['agent_id']}"},
            ),
        )

    spawn_env = Envelope(
        envelope_id=EnvelopeId("env_spawn_1"),
        command_id=CommandId("cmd_spawn_1"),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive="agent.spawn",
        params={"agent_id": "bo", "harness": "claude_code", "model": "claude-sonnet-4-6"},
        idempotency_key="spawn_bo",
    )

    # First daemon process: commit succeeds, external spawn happens, then crashes mid-dispatch.
    crashing_dispatcher = _CrashingAfterSpawnDispatcher()
    with SqliteStorageAdapter(tmp_path) as store1:
        bus1 = CommandBus(storage=store1, effect_dispatcher=crashing_dispatcher)
        register_spawn(bus1)
        with pytest.raises(RuntimeError, match="Daemon crashed right after external spawn"):
            bus1.dispatch(spawn_env)

    assert crashing_dispatcher.spawn_calls == 1
    assert "sess_bo" in live_external_sessions

    # Second daemon process starts up: reconciles pending effects, then serves retried command.
    with SqliteStorageAdapter(tmp_path) as store2:
        probe = _FakeProbe({sid: ExternalTargetState.ACTIVE for sid in live_external_sessions})
        post_restart_dispatcher = _CountingDispatcher()
        report = RestartReconciler(
            store2,
            probe=probe,
            dispatcher=post_restart_dispatcher,
        ).reconcile()

        # Reconciler saw sess_bo already ACTIVE -> marked COMPLETED, did NOT spawn again!
        assert len(report.reconciled_completed) == 1
        assert post_restart_dispatcher.dispatched_targets == []

        # Client retries the command after timeout -> idempotently replayed, ZERO duplicate spawns!
        bus2 = CommandBus(storage=store2, effect_dispatcher=post_restart_dispatcher)
        register_spawn(bus2)
        retry_reply = bus2.dispatch(spawn_env)
        assert retry_reply.replayed is True
        assert retry_reply.status is CommandStatus.ACCEPTED
        assert post_restart_dispatcher.dispatched_targets == []
        assert store2.last_seq(run_id) == 1
