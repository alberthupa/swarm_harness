"""Unit tests for wall-clock budget watchdog, pause-safe staleness, and peer-gated checkpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PhaseId,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    StalenessThresholds,
)
from swarmh.core.kernel import (
    CommandBus,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    ManualClock,
    PluginRegistry,
    ReadOnlyPluginContext,
)
from swarmh.core.planes.control import (
    BUDGET_WALL_CLOCK_TIMER_KIND,
    ControlPolicyEngine,
    LifecycleManager,
    ObjectiveManager,
)
from swarmh.core.planes.execution import StalenessMonitor
from swarmh.plugins.policy import RuleTableControlPolicy


def _make_bus() -> tuple[CommandBus, KernelScheduler, ManualClock]:
    clock = ManualClock(
        start_time=datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
        start_monotonic=100.0,
    )
    bus = CommandBus(clock=clock)
    scheduler = KernelScheduler(bus)
    return bus, scheduler, clock


def _env(
    run_id: RunId,
    seq: int,
    primitive: str,
    params: dict[str, Any],
    actor: Actor | None = None,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{seq}"),
        command_id=CommandId(f"cmd_{seq}"),
        run_id=run_id,
        actor=actor or Actor(kind=ActorKind.USER, id="operator"),
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


def _start_running_run(
    bus: CommandBus,
    scheduler: KernelScheduler,
    run_id: RunId,
    *,
    max_wall_seconds: int | None = None,
) -> ObjectiveManager:
    obj = ObjectiveManager(bus, scheduler=scheduler, auto_apply_approved_config=False)
    bus.dispatch(
        _env(
            run_id,
            1,
            "run.create",
            {"aim": "wall clock test", "approval_mode": "autonomous"},
        )
    )
    if max_wall_seconds is not None:
        bus.dispatch(_env(run_id, 2, "budget.set", {"max_wall_seconds": max_wall_seconds}))
    bus.dispatch(
        _env(
            run_id,
            3,
            "objective.propose",
            {"statement": "test objective"},
        )
    )
    bus.dispatch(_env(run_id, 4, "objective.approve", {"revision": 1}))
    bus.dispatch(
        _env(
            run_id,
            5,
            "config.propose",
            {
                "topology": "mesh",
                "interaction": "emergent",
                "decision": "consensus",
                "agents": [{"agent_id": "a1", "harness": "fake", "model": "m1"}],
            },
        )
    )
    bus.dispatch(_env(run_id, 6, "config.approve", {"revision": 1}))
    scheduler.transition_phase(run_id, trigger="config.approved", interaction_override="emergent")
    return obj


@pytest.mark.unit
def test_wall_clock_budget_pauses_resumes_and_fires_deadline() -> None:
    bus, scheduler, clock = _make_bus()
    lm = LifecycleManager(bus, scheduler=scheduler)
    try:
        run_id = RunId("run_wall_1")
        _start_running_run(bus, scheduler, run_id, max_wall_seconds=100)

        # Advance 60s -> not yet expired.
        clock.advance(60.0)
        assert scheduler.tick() == ()

        # Pause for 500s -> paused wall time MUST NOT count toward max_wall_seconds.
        bus.dispatch(_env(run_id, 10, "run.pause", {"reason": "awaiting operator"}))
        clock.advance(500.0)
        assert scheduler.tick() == ()

        # Resume -> 40s remaining. Advancing 39s does not fire; +2s fires deadline.reached.
        bus.dispatch(_env(run_id, 11, "run.resume", {"reason": "operator resumed"}))
        clock.advance(39.0)
        assert scheduler.tick() == ()

        clock.advance(2.0)
        fired = scheduler.tick()
        assert len(fired) == 1
        assert fired[0].result["kind"] == BUDGET_WALL_CLOCK_TIMER_KIND

        deadlines = [e for e in bus.event_log.events(run_id) if e.type == "deadline.reached"]
        assert len(deadlines) == 1
        assert deadlines[0].payload["kind"] == BUDGET_WALL_CLOCK_TIMER_KIND

        # Operator extends budget to 200s -> re-arms for remaining ~99s.
        bus.dispatch(_env(run_id, 12, "budget.set", {"max_wall_seconds": 200}))
        clock.advance(50.0)
        assert scheduler.tick() == ()
        clock.advance(55.0)
        fired_again = scheduler.tick()
        assert len(fired_again) == 1
        assert fired_again[0].result["kind"] == BUDGET_WALL_CLOCK_TIMER_KIND
    finally:
        lm.close()
        scheduler.close()


@pytest.mark.unit
def test_escalation_pause_and_wall_clock_terminate_rules_end_to_end() -> None:
    bus, scheduler, clock = _make_bus()
    lm = LifecycleManager(bus, scheduler=scheduler)
    registry = PluginRegistry()
    registry.register(RuleTableControlPolicy())
    policy_engine = ControlPolicyEngine(bus, registry, scheduler=scheduler)
    try:
        run_id = RunId("run_esc_1")
        _start_running_run(bus, scheduler, run_id, max_wall_seconds=120)
        policy_engine.activate_policy(
            run_id,
            "rule_table",
            {
                "rules": [
                    {
                        "name": "pause_on_escalation",
                        "event_type": "run.escalated",
                        "actions": [{"primitive": "run.pause", "params": {"reason": "escalated"}}],
                        "once": False,
                    },
                    {
                        "name": "wall_clock_terminate",
                        "event_type": "deadline.reached",
                        "when": {"payload_equals": {"kind": BUDGET_WALL_CLOCK_TIMER_KIND}},
                        "actions": [
                            {
                                "primitive": "run.terminate",
                                "params": {
                                    "outcome": "budget_exhausted",
                                    "reason": "wall clock reached",
                                },
                            }
                        ],
                        "once": True,
                    },
                ]
            },
        )

        # Agent escalates -> policy automatically pauses run.
        bus.dispatch(
            _env(
                run_id,
                20,
                "escalate",
                {"reason": "quota exhausted", "options": ["accept", "stop"]},
                actor=Actor(kind=ActorKind.SWARM_AGENT, id="qwen-3"),
            )
        )
        assert bus.state_store.projections(run_id).run_state.status == "paused"

        # While paused, wall clock stays frozen even after 500s.
        clock.advance(500.0)
        assert scheduler.tick() == ()
        assert bus.state_store.projections(run_id).run_state.status == "paused"

        # Operator resumes; after 120s active time, watchdog terminates run cleanly.
        bus.dispatch(_env(run_id, 21, "run.resume", {"reason": "continue"}))
        assert bus.state_store.projections(run_id).run_state.status == "running"

        clock.advance(121.0)
        scheduler.tick()
        proj = bus.state_store.projections(run_id)
        assert proj.run_state.status == "terminated"
        assert proj.run_state.outcome == "budget_exhausted"
    finally:
        policy_engine.close()
        lm.close()
        scheduler.close()


@pytest.mark.unit
def test_staleness_monitor_skips_paused_runs_and_resets_clocks_on_resume() -> None:
    bus, scheduler, clock = _make_bus()
    lm = LifecycleManager(bus, scheduler=scheduler)
    bus.register_handler(
        "agent.spawn",
        lambda ctx: HandlerOutput(
            events=(EmittedEvent(event_type="agent.spawned", payload=dict(ctx.envelope.params)),),
            result=dict(ctx.envelope.params),
        ),
    )
    bus.register_handler(
        "agent.health.changed",
        lambda ctx: HandlerOutput(
            events=(
                EmittedEvent(event_type="agent.health.changed", payload=dict(ctx.envelope.params)),
            ),
            result=dict(ctx.envelope.params),
        ),
    )
    monitor = StalenessMonitor(
        bus,
        scheduler=scheduler,
        thresholds=StalenessThresholds(
            idle_no_progress_s=30.0,
            working_no_progress_s=60.0,
            no_liveness_s=60.0,
            phase_grace_s=0.0,
            watch_interval_s=10.0,
        ),
    )
    try:
        run_id = RunId("run_stale_pause")
        _start_running_run(bus, scheduler, run_id)
        bus.dispatch(
            _env(run_id, 25, "agent.spawn", {"agent_id": "a1", "harness": "fake", "model": "m1"})
        )

        # Pause run, advance far past stall thresholds -> zero health-changed events emitted.
        bus.dispatch(_env(run_id, 30, "run.pause", {"reason": "paused"}))
        clock.advance(120.0)
        scheduler.tick()
        health_ev = [e for e in bus.event_log.events(run_id) if e.type == "agent.health.changed"]
        assert health_ev == []

        # Resume -> clocks reset; 15s later still healthy, 40s later detects stall cleanly.
        bus.dispatch(_env(run_id, 31, "run.resume", {"reason": "resumed"}))
        clock.advance(15.0)
        scheduler.tick()
        health_ev = [e for e in bus.event_log.events(run_id) if e.type == "agent.health.changed"]
        assert health_ev == []

        clock.advance(25.0)
        scheduler.tick()
        health_ev = [e for e in bus.event_log.events(run_id) if e.type == "agent.health.changed"]
        assert len(health_ev) == 1
        assert health_ev[0].payload["new_state"] == "stalled"
    finally:
        monitor.close()
        lm.close()
        scheduler.close()


@pytest.mark.unit
def test_peer_gated_candidate_approved_checkpoint_trigger() -> None:
    clock = ManualClock(
        start_time=datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
        start_monotonic=10.0,
    )
    policy = RuleTableControlPolicy()
    run_id = RunId("run_peer_cp")
    base_state: dict[str, Any] = {
        "at_seq": 10,
        "status": "running",
        "approved_objective_revision": 1,
        "evaluators": [
            {"evaluator_id": "eval:deterministic", "usage": "both", "spec_digest": "s1"}
        ],
        "candidates": {
            "cand-bad": {"author_id": "a1", "current_revision": 1, "tree_commit": "sha_bad"},
            "cand-good": {"author_id": "a2", "current_revision": 2, "tree_commit": "sha_good"},
        },
        "workspace_trees": {},
        "active_agents": ["a1", "a2", "a3"],
        "checkpoints": {},
        "pending_checkpoints": {},
        "latest_checkpoint_id": None,
    }

    def _ctx(state: dict[str, Any]) -> ReadOnlyPluginContext:
        return ReadOnlyPluginContext(
            run_id=run_id,
            phase_id=PhaseId("phase_1"),
            clock=clock,
            state=state,
        )

    policy.on_activate(
        _ctx(base_state),
        {
            "rules": [],
            "checkpoint_triggers": {
                "enabled": True,
                "events": ["candidate.approved"],
                "require_peer_approval": True,
                "skip_unchanged": True,
                "evaluator_id": "eval:deterministic",
            },
        },
    )

    # 1. candidate.published does NOT trigger checkpoint.
    pub_ev = Event(
        event_id=EventId("ev_1"),
        run_id=run_id,
        seq=11,
        timestamp="2026-12-19T12:00:01Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="a2"),
        type="candidate.published",
        payload={"candidate_id": "cand-good", "revision": 2},
    )
    assert policy.on_event(_ctx(base_state), pub_ev) == ()

    # 2. Self-approval does NOT trigger when require_peer_approval=True.
    self_app = Event(
        event_id=EventId("ev_2"),
        run_id=run_id,
        seq=12,
        timestamp="2026-12-19T12:00:02Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="a2"),
        type="candidate.approved",
        payload={"candidate_id": "cand-good", "revision": 2, "approver_id": "a2"},
    )
    assert policy.on_event(_ctx(base_state), self_app) == ()

    # 3. Stale revision approval does NOT trigger.
    stale_app = Event(
        event_id=EventId("ev_3"),
        run_id=run_id,
        seq=13,
        timestamp="2026-12-19T12:00:03Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="a3"),
        type="candidate.approved",
        payload={"candidate_id": "cand-good", "revision": 1, "approver_id": "a3"},
    )
    assert policy.on_event(_ctx(base_state), stale_app) == ()

    # 4. Peer approval on current revision triggers checkpoint scoped ONLY to ["cand-good"].
    peer_app = Event(
        event_id=EventId("ev_4"),
        run_id=run_id,
        seq=14,
        timestamp="2026-12-19T12:00:04Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="a3"),
        type="candidate.approved",
        payload={"candidate_id": "cand-good", "revision": 2, "approver_id": "a3"},
    )
    effects = policy.on_event(_ctx(base_state), peer_app)
    assert len(effects) == 1
    proposal = effects[0]
    assert isinstance(proposal, ProposedPrimitive)
    assert proposal.primitive.name == "evaluation.checkpoint"
    assert proposal.primitive.params == {
        "evaluator_id": "eval:deterministic",
        "candidate_ids": ["cand-good"],
    }

    # 5. Second peer approving the same revision is deduplicated (skip_unchanged=True).
    dup_app = Event(
        event_id=EventId("ev_5"),
        run_id=run_id,
        seq=15,
        timestamp="2026-12-19T12:00:05Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="a1"),
        type="candidate.approved",
        payload={"candidate_id": "cand-good", "revision": 2, "approver_id": "a1"},
    )
    assert policy.on_event(_ctx(base_state), dup_app) == ()
