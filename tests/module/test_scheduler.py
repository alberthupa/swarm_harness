"""Module tests for KernelScheduler: event dispatch, timers/ticks, phase transitions (M5-T2)."""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, KernelScheduler, ManualClock
from swarm_harness.core.planes.control.objective_manager import ObjectiveManager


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


@pytest.mark.module
def test_deterministic_timers_no_busy_wait_and_cancel_on_terminate() -> None:
    clock = ManualClock(start_monotonic=100.0)
    bus = CommandBus(clock=clock)
    scheduler = KernelScheduler(bus)
    run_id = RunId("run_sched_timers")
    user = Actor(kind=ActorKind.USER, id="albert")

    seen_deadlines: list[tuple[str, str]] = []
    scheduler.subscribe(
        lambda ev: seen_deadlines.append((str(ev.payload["timer_id"]), str(ev.payload["kind"]))),
        event_types=("deadline.reached",),
        run_id=run_id,
    )

    # Idle scheduler reports no deadline (no polling required).
    assert scheduler.next_deadline() is None
    assert scheduler.seconds_until_next_timer() is None
    assert scheduler.tick() == ()

    # Schedule one-shot and periodic timers.
    scheduler.schedule_timer(
        run_id,
        timer_id="t_heartbeat",
        kind="clock_reminder",
        delay_seconds=10.0,
        interval_seconds=10.0,
        target_id="ada",
    )
    scheduler.schedule_timer(
        run_id,
        timer_id="t_phase_cap",
        kind="phase_timeout",
        delay_seconds=25.0,
    )

    assert scheduler.next_deadline() == 110.0
    assert scheduler.seconds_until_next_timer() == 10.0

    # Advancing by 5s fires nothing yet.
    clock.advance(5.0)
    assert scheduler.seconds_until_next_timer() == 5.0
    assert scheduler.tick() == ()
    assert seen_deadlines == []

    # Advance to t=110 -> periodic fires once and reschedules to t=120.
    replies = scheduler.advance_to_next_timer(clock)
    assert len(replies) == 1
    assert replies[0].status is CommandStatus.ACCEPTED
    assert clock.monotonic() == 110.0
    assert seen_deadlines == [("t_heartbeat", "clock_reminder")]
    assert scheduler.next_deadline() == 120.0

    # Advance to t=120 -> periodic fires second time; next deadline is t_phase_cap at 125.
    scheduler.advance_to_next_timer(clock)
    assert clock.monotonic() == 120.0
    assert seen_deadlines == [
        ("t_heartbeat", "clock_reminder"),
        ("t_heartbeat", "clock_reminder"),
    ]
    assert scheduler.next_deadline() == 125.0

    # Advance to t=125 -> one-shot fires and deactivates.
    scheduler.advance_to_next_timer(clock)
    assert clock.monotonic() == 125.0
    assert seen_deadlines[-1] == ("t_phase_cap", "phase_timeout")
    active_ids = [t.timer_id for t in scheduler.active_timers(run_id)]
    assert active_ids == ["t_heartbeat"]

    # Cancel run timers explicitly when a run terminates.
    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "Timer test"}))
    assert scheduler.cancel_run_timers(run_id) == 1
    assert scheduler.active_timers(run_id) == ()
    assert scheduler.next_deadline() is None

    # Re-schedule and verify wait_and_tick with due timer fires immediately without sleeping.
    scheduler.schedule_timer(run_id, timer_id="t_due", kind="immediate", delay_seconds=0.0)
    due_replies = scheduler.wait_and_tick(max_wait_seconds=0.01)
    assert len(due_replies) == 1
    assert seen_deadlines[-1] == ("t_due", "immediate")

    scheduler.close()


@pytest.mark.module
def test_scheduler_fifo_non_reentrant_dispatch_and_phase_transitions() -> None:
    clock = ManualClock(start_monotonic=0.0)
    bus = CommandBus(clock=clock)
    obj_mgr = ObjectiveManager(bus)
    scheduler = KernelScheduler(bus)
    run_id = RunId("run_sched_phases")
    user = Actor(kind=ActorKind.USER, id="albert")

    # Bring run to RUNNING phase_1 via autonomous intake.
    bus.dispatch(
        _env(run_id, 1, user, "run.create", {"aim": "Multi-phase", "approval_mode": "autonomous"})
    )
    bus.dispatch(_env(run_id, 2, user, "objective.propose", {"statement": "Optimize module"}))
    bus.dispatch(
        _env(
            run_id,
            3,
            user,
            "config.propose",
            {
                "topology": "isolated",
                "interaction": "independent_exploration",
                "decision": "truth_wins",
                "agents": [{"agent_id": "ada", "harness": "fake", "model": "m1"}],
            },
        )
    )
    proj = bus.state_store.projections(run_id)
    assert len(proj.control.phases) == 1
    assert proj.control.phases[0].phase_id == "phase_1"

    # Initial bootstrap switch to phase_1's own interaction does NOT create a spurious phase_2.
    bus.dispatch(
        _env(run_id, 4, user, "interaction.switch", {"protocol": "independent_exploration"})
    )
    assert len(bus.state_store.projections(run_id).control.phases) == 1

    # Record event-driven FIFO delivery order when a subscriber triggers another command.
    delivered_types: list[str] = []
    triggered = False

    def _on_exit_switch(ev: Event) -> None:
        nonlocal triggered
        delivered_types.append(ev.type)
        if ev.type == "phase.exit_condition_met" and not triggered:
            triggered = True
            bus.dispatch(_env(run_id, 5, user, "topology.reconfigure", {"graph": "blackboard"}))
            bus.dispatch(_env(run_id, 6, user, "interaction.switch", {"protocol": "peer_review"}))

    scheduler.subscribe(_on_exit_switch, run_id=run_id)

    # Emit phase.exit_condition_met -> subscriber switches topology & interaction -> phase_2!
    bus.record_plugin_event(
        run_id,
        event_type="phase.exit_condition_met",
        payload={"protocol": "independent_exploration", "reason": "candidates_ready"},
        actor=Actor(kind=ActorKind.POLICY, id="interaction:independent_exploration"),
    )

    proj_after = bus.state_store.projections(run_id)
    assert len(proj_after.control.phases) == 2
    p1, p2 = proj_after.control.phases
    assert p1.phase_id == "phase_1"
    assert p1.ended_at_seq is not None
    assert p1.exit_reason == "candidates_ready"
    assert p2.phase_id == "phase_2"
    assert p2.interaction == "peer_review"
    assert p2.topology == "blackboard"
    assert p2.trigger == "interaction.switched"
    assert str(proj_after.run_state.current_phase_id) == "phase_2"

    # Non-reentrant FIFO order: phase.exit_condition_met finished before subsequent events ran.
    assert delivered_types[0] == "phase.exit_condition_met"
    assert "topology.reconfigured" in delivered_types
    assert "interaction.switched" in delivered_types
    assert "phase.ended" in delivered_types
    assert "phase.started" in delivered_types
    assert delivered_types.index("phase.ended") < delivered_types.index("phase.started")

    scheduler.close()
    obj_mgr.close()
