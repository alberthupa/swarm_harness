"""Pure I/O-free unit tests for scriptable FakeSessionAdapter determinism & simulation (M3-T2)."""

from __future__ import annotations

import pytest

from swarm_harness.adapters.session_fake import (
    FakeSessionAdapter,
    FakeSessionScript,
    FakeTurnStep,
)
from swarm_harness.core.domain import (
    ExternalTargetState,
    LimitKind,
    PendingEffect,
    ReconciliationProbe,
    RunId,
    SessionBlockedError,
    SessionEventKind,
    SessionSpawnSpec,
    SessionState,
)


@pytest.mark.unit
def test_fake_session_scripted_idle_blocked_limit_and_exit_transitions() -> None:
    run_id = RunId("run_scripted")
    script = FakeSessionScript(
        initial_state=SessionState.IDLE,
        initial_output=("boot ok",),
        steps=(
            FakeTurnStep(
                response_lines=("draft v1 ready",),
                end_state=SessionState.IDLE,
            ),
            FakeTurnStep(
                response_lines=("rate limited by provider",),
                end_state=SessionState.ERROR,
                limit=LimitKind.RATE_LIMIT,
                retry_after_s=15.0,
                reason="http_429",
            ),
            FakeTurnStep(
                response_lines=("need approval",),
                end_state=SessionState.BLOCKED,
                blocked_kind="permission",
                message="Allow rm -rf?",
            ),
            FakeTurnStep(
                response_lines=("goodbye",),
                end_state=SessionState.EXITED,
                exit_code=0,
                reason="done",
            ),
        ),
    )
    adapter = FakeSessionAdapter(scripts_by_agent={"ada": script})
    sub = adapter.subscribe(run_id)
    try:
        sid = adapter.spawn(
            SessionSpawnSpec(
                run_id=run_id,
                agent_id="ada",
                harness="fake",
                argv=("fake",),
            )
        )
        assert sid == "fake_s1"
        assert adapter.read(sid) == "boot ok"

        # Step 1: normal turn -> idle
        r1 = adapter.send(sid, "write draft")
        assert r1.delivered is True
        assert adapter.status(sid).state is SessionState.IDLE
        assert adapter.status(sid).turn == 1
        assert "draft v1 ready" in adapter.read(sid)

        # Step 2: simulated provider rate limit
        r2 = adapter.send(sid, "refine draft")
        assert r2.delivered is True
        st2 = adapter.status(sid)
        assert st2.state is SessionState.ERROR
        assert st2.limit is LimitKind.RATE_LIMIT
        assert st2.retry_after_s == 15.0

        # Recover to idle and hit Step 3: blocked on permission prompt
        adapter.simulate_idle(sid)
        adapter.send(sid, "run risky tool")
        st3 = adapter.status(sid)
        assert st3.state is SessionState.BLOCKED
        assert st3.blocked_kind == "permission"

        with pytest.raises(SessionBlockedError):
            adapter.send(sid, "ignored without force", force=False)

        # Forced send advances to Step 4: exited
        r4 = adapter.send(sid, "approved", force=True)
        assert r4.delivered is True
        st4 = adapter.status(sid)
        assert st4.state is SessionState.EXITED
        assert st4.exit_code == 0
        assert adapter.received_messages(sid) == (
            "write draft",
            "refine draft",
            "run risky tool",
            "approved",
        )
    finally:
        sub.close()

    events = list(sub)
    kinds = [ev.kind for ev in events]
    assert SessionEventKind.SNAPSHOT in kinds
    assert SessionEventKind.CREATED in kinds
    assert SessionEventKind.TURN in kinds
    assert SessionEventKind.LIMIT in kinds
    assert SessionEventKind.FINISHED in kinds
    limit_events = [ev for ev in events if ev.kind is SessionEventKind.LIMIT]
    assert len(limit_events) == 1
    assert limit_events[0].limit is LimitKind.RATE_LIMIT
    assert limit_events[0].retry_after_s == 15.0


@pytest.mark.unit
def test_fake_session_queued_turn_gated_send_flushes_on_idle_or_interrupt() -> None:
    run_id = RunId("run_queue")
    adapter = FakeSessionAdapter(
        scripts_by_agent={"bo": FakeSessionScript(initial_state=SessionState.WORKING)}
    )
    sid = adapter.spawn(
        SessionSpawnSpec(run_id=run_id, agent_id="bo", harness="fake", argv=("fake",))
    )

    queued_receipt = adapter.send(sid, "<swarm-turn>phase 2</swarm-turn>", wait_until_idle=False)
    assert queued_receipt.delivered is False
    assert queued_receipt.queued is True
    assert adapter.received_messages(sid) == ()

    # Interrupt transitions working -> idle and flushes the queued turn-gated envelope.
    int_res = adapter.interrupt(sid)
    assert int_res.outcome == "stopped"
    assert adapter.received_messages(sid) == ("<swarm-turn>phase 2</swarm-turn>",)
    assert adapter.status(sid).state is SessionState.IDLE


@pytest.mark.unit
def test_fake_session_is_deterministic_across_runs_and_supports_reconciliation_probe() -> None:
    def _run_trace() -> list[dict[str, object]]:
        adapter = FakeSessionAdapter()
        run_id = RunId("run_det")
        sub = adapter.subscribe(run_id)
        sid = adapter.spawn(
            SessionSpawnSpec(run_id=run_id, agent_id="a1", harness="fake", argv=("fake",))
        )
        adapter.send(sid, "hello")
        adapter.simulate_limit(sid, LimitKind.QUOTA_EXHAUSTED, retry_after_s=60.0)
        adapter.simulate_lost(sid)
        adapter.stop(sid, remove=True)
        sub.close()
        return [ev.to_dict() for ev in sub]

    assert _run_trace() == _run_trace()

    probe_adapter = FakeSessionAdapter()
    assert isinstance(probe_adapter, ReconciliationProbe)
    run_id = RunId("run_probe")
    eff_a1 = PendingEffect(
        effect_id="eff_1",
        run_id=run_id,
        at_seq=1,
        kind="session.spawn",
        target_id="a1",
    )
    assert probe_adapter.inspect(eff_a1) is ExternalTargetState.NOT_FOUND
    sid = probe_adapter.spawn(
        SessionSpawnSpec(run_id=run_id, agent_id="a1", harness="fake", argv=("fake",))
    )
    eff_sid = PendingEffect(
        effect_id="eff_2",
        run_id=run_id,
        at_seq=2,
        kind="session.spawn",
        target_id=sid,
    )
    assert probe_adapter.inspect(eff_a1) is ExternalTargetState.ACTIVE
    assert probe_adapter.inspect(eff_sid) is ExternalTargetState.ACTIVE
    probe_adapter.simulate_exited(sid)
    assert probe_adapter.inspect(eff_a1) is ExternalTargetState.COMPLETED
