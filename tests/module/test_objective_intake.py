"""Module tests for ObjectiveManager and D6 intake flow through CommandBus (M5-T1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    IntakeConfig,
    PrimitiveMode,
    RunId,
    RunLifecycleState,
)
from swarm_harness.core.kernel import CommandBus, fold_events
from swarm_harness.core.planes.control.objective_manager import ObjectiveManager


def _env(
    run_id: RunId,
    seq: int,
    actor: Actor,
    primitive: str,
    params: dict[str, Any],
    *,
    mode: PrimitiveMode = PrimitiveMode.COMMAND,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{run_id}_{seq:04d}"),
        command_id=CommandId(f"cmd_{run_id}_{seq:04d}"),
        run_id=run_id,
        actor=actor,
        mode=mode,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_supervised_d6_intake_lifecycle_versioned_and_replayable(tmp_path: Path) -> None:
    storage = SqliteStorageAdapter(tmp_path / "runs")
    bus = CommandBus(storage=storage)
    obj_mgr = ObjectiveManager(bus)
    run_id = RunId("run_intake_sup")
    user = Actor(kind=ActorKind.USER, id="albert")
    intake_agent = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")

    # 1. run.create -> DRAFT
    r1 = bus.dispatch(
        _env(
            run_id, 1, user, "run.create", {"aim": "Speed up parser", "approval_mode": "supervised"}
        )
    )
    assert r1.status is CommandStatus.ACCEPTED
    assert bus.state_store.projections(run_id).run_state.status == RunLifecycleState.DRAFT.value

    # Duplicate run.create is rejected.
    r_dup = bus.dispatch(
        _env(run_id, 2, user, "run.create", {"aim": "Duplicate", "approval_mode": "supervised"})
    )
    assert r_dup.status is CommandStatus.REJECTED
    assert r_dup.error_code == "run_already_exists"

    # 2. start_intake -> INTAKE (uses CommandBus: run.intake.started + topology.reconfigure)
    started_ev, intake_replies = obj_mgr.start_intake(
        run_id,
        actor=user,
        intake_config=IntakeConfig(topology="star", hub_id="albert"),
        spawn_agents=False,
    )
    assert started_ev.type == "run.intake.started"
    assert len(intake_replies) == 1
    assert intake_replies[0].status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.INTAKE.value
    assert proj.topology.graph == "star"

    # 3. intake agent issues objective.propose (rev 1) -> still INTAKE until config proposed
    r3 = bus.dispatch(
        _env(
            run_id,
            3,
            intake_agent,
            "objective.propose",
            {
                "statement": "Speed up JSONL parser >= 2.5x",
                "constraints": ["Public API unchanged"],
                "success_criteria": ["pytest passes", "bench >= 2.5x"],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    assert r3.status is CommandStatus.ACCEPTED
    assert r3.result["revision"] == 1
    assert bus.state_store.projections(run_id).run_state.status == RunLifecycleState.INTAKE.value

    # 4. intake agent issues config.propose (rev 1) -> transitions to AWAITING_APPROVAL
    r4 = bus.dispatch(
        _env(
            run_id,
            4,
            intake_agent,
            "config.propose",
            {
                "topology": "isolated",
                "interaction": "independent_exploration",
                "decision": "truth_wins",
                "agents": [
                    {"agent_id": "ada", "harness": "fake", "model": "m1"},
                    {"agent_id": "bo", "harness": "fake", "model": "m2"},
                ],
                "control_policy": "rule_table",
            },
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    assert r4.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.AWAITING_APPROVAL.value
    assert proj.run_state.revisions["objective"] == 1
    assert proj.run_state.revisions["config"] == 1

    # 5. User amends objective -> rev 2 (returns to INTAKE until re-approved)
    r5 = bus.dispatch(
        _env(
            run_id,
            5,
            user,
            "objective.amend",
            {"constraints": ["Public API unchanged", "Zero new runtime deps"]},
        )
    )
    assert r5.status is CommandStatus.ACCEPTED
    assert r5.result["revision"] == 2
    assert bus.state_store.projections(run_id).run_state.status == RunLifecycleState.INTAKE.value

    # Approving stale objective revision 1 is rejected.
    r_stale = bus.dispatch(_env(run_id, 6, user, "objective.approve", {"revision": 1}))
    assert r_stale.status is CommandStatus.REJECTED
    assert r_stale.error_code == "stale_objective_revision"

    # Swarm agent cannot approve objective or config (AuthorityGuard).
    r_unauth = bus.dispatch(_env(run_id, 7, intake_agent, "objective.approve", {"revision": 2}))
    assert r_unauth.status is CommandStatus.REJECTED
    assert r_unauth.error_code == "actor_not_permitted"

    # 6. User approves objective rev 2, then config rev 1 -> RUNNING + phase_1 started!
    r6 = bus.dispatch(_env(run_id, 8, user, "objective.approve", {"revision": 2}))
    assert r6.status is CommandStatus.ACCEPTED
    assert bus.state_store.projections(run_id).run_state.status != RunLifecycleState.RUNNING.value

    r7 = bus.dispatch(_env(run_id, 9, user, "config.approve", {"revision": 1}))
    assert r7.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.RUNNING.value
    assert str(proj.run_state.current_phase_id) == "phase_1"
    assert proj.control.approved_objective_revision == 2
    assert proj.control.approved_config_revision == 1
    assert len(proj.control.objectives) == 2
    assert len(proj.control.configs) == 1
    assert len(proj.control.phases) == 1
    assert proj.control.phases[0].trigger == "intake_approved"

    # Read-only queries return versioned history.
    show_obj = bus.dispatch(_env(run_id, 10, user, "objective.show", {"revision": 1}))
    assert show_obj.status is CommandStatus.ACCEPTED
    assert show_obj.result["objective"]["revision"] == 1
    assert len(show_obj.result["history"]) == 2

    show_cfg = bus.dispatch(_env(run_id, 11, user, "config.show", {}))
    assert show_cfg.status is CommandStatus.ACCEPTED
    assert show_cfg.result["approved_revision"] == 1

    # Replay from SQLite event log matches live projections identically.
    live = bus.state_store.projections(run_id)
    rebuilt = fold_events(run_id, storage.load_events(run_id))
    assert json.dumps(rebuilt.to_dict(), sort_keys=True) == json.dumps(
        live.to_dict(), sort_keys=True
    )
    obj_mgr.close()
    storage.close()


@pytest.mark.module
def test_autonomous_intake_transitions_directly_to_running() -> None:
    bus = CommandBus()
    obj_mgr = ObjectiveManager(bus)
    run_id = RunId("run_intake_auto")
    user = Actor(kind=ActorKind.USER, id="albert")
    intake_agent = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")

    bus.dispatch(
        _env(run_id, 1, user, "run.create", {"aim": "Fix bug", "approval_mode": "autonomous"})
    )
    obj_mgr.start_intake(run_id, actor=user, spawn_agents=False)

    bus.dispatch(
        _env(
            run_id,
            2,
            intake_agent,
            "objective.propose",
            {"statement": "Fix parser crash on empty line"},
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    r_cfg = bus.dispatch(
        _env(
            run_id,
            3,
            intake_agent,
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "agents": [{"agent_id": "ada", "harness": "fake", "model": "m1"}],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    assert r_cfg.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.RUNNING.value
    assert proj.control.approved_objective_revision == 1
    assert proj.control.approved_config_revision == 1
    assert proj.control.phases[0].trigger == "intake_autonomous_approved"
    obj_mgr.close()


@pytest.mark.module
def test_locked_objective_and_config_still_allow_draft_proposals_without_auto_approving() -> None:
    """Finding #3: dimension locks freeze approved state, not initial D6 draft proposals."""
    bus = CommandBus()
    obj_mgr = ObjectiveManager(bus)
    run_id = RunId("run_intake_locked")
    user = Actor(kind=ActorKind.USER, id="albert")
    intake_agent = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")

    bus.dispatch(
        _env(run_id, 1, user, "run.create", {"aim": "Locked intake", "approval_mode": "autonomous"})
    )
    bus.dispatch(_env(run_id, 2, user, "lock.set", {"dimension": "objective", "reason": "pinned"}))
    bus.dispatch(_env(run_id, 3, user, "lock.set", {"dimension": "config", "reason": "pinned"}))
    obj_mgr.start_intake(run_id, actor=user, spawn_agents=False)

    # Non-user intake agent CAN still draft initial proposals even with dimensions locked.
    r_obj = bus.dispatch(
        _env(
            run_id,
            4,
            intake_agent,
            "objective.propose",
            {"statement": "Draft hardened objective"},
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    assert r_obj.status is CommandStatus.ACCEPTED

    r_cfg = bus.dispatch(
        _env(
            run_id,
            5,
            intake_agent,
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "agents": [{"agent_id": "ada", "harness": "fake", "model": "m1"}],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
    )
    assert r_cfg.status is CommandStatus.ACCEPTED

    # Because dimensions are locked, autonomous mode does NOT auto-approve for non-user actors.
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.AWAITING_APPROVAL.value
    assert proj.control.approved_objective_revision is None
    assert proj.control.approved_config_revision is None

    # Non-user amendments remain strictly blocked by the dimension lock.
    r_amend_obj = bus.dispatch(
        _env(run_id, 6, intake_agent, "objective.amend", {"statement": "Sneaky edit"})
    )
    assert r_amend_obj.status is CommandStatus.REJECTED
    assert r_amend_obj.error_code == "dimension_locked"

    r_amend_cfg = bus.dispatch(
        _env(run_id, 7, intake_agent, "config.amend", {"changes": {"topology": "mesh"}})
    )
    assert r_amend_cfg.status is CommandStatus.REJECTED
    assert r_amend_cfg.error_code == "dimension_locked"

    # User retains last word and can approve cleanly.
    assert bus.dispatch(_env(run_id, 8, user, "objective.approve", {"revision": 1})).status is (
        CommandStatus.ACCEPTED
    )
    assert bus.dispatch(_env(run_id, 9, user, "config.approve", {"revision": 1})).status is (
        CommandStatus.ACCEPTED
    )
    assert bus.state_store.projections(run_id).run_state.status == RunLifecycleState.RUNNING.value
    obj_mgr.close()


@pytest.mark.module
def test_apply_approved_config_never_spawns_into_non_running_run() -> None:
    """Finding #4: apply_approved_config is gated on running+ lifecycle states."""
    bus = CommandBus()
    obj_mgr = ObjectiveManager(bus, auto_apply_approved_config=False)
    run_id = RunId("run_apply_guard")
    user = Actor(kind=ActorKind.USER, id="albert")

    # DRAFT state: no approved config, no spawns.
    bus.dispatch(
        _env(run_id, 1, user, "run.create", {"aim": "Guard test", "approval_mode": "supervised"})
    )
    assert obj_mgr.apply_approved_config(run_id, actor=user) == ()

    # AWAITING_APPROVAL with only config approved (objective still unapproved) -> still not running!
    bus.dispatch(_env(run_id, 2, user, "objective.propose", {"statement": "Obj"}))
    bus.dispatch(
        _env(
            run_id,
            3,
            user,
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "agents": [{"agent_id": "ada", "harness": "fake", "model": "m1"}],
            },
        )
    )
    bus.dispatch(_env(run_id, 4, user, "config.approve", {"revision": 1}))
    proj = bus.state_store.projections(run_id)
    assert proj.run_state.status == RunLifecycleState.AWAITING_APPROVAL.value
    assert proj.control.approved_config_revision == 1

    # Calling apply_approved_config before run enters RUNNING must be a no-op (zero commands).
    seq_before = proj.at_seq
    assert obj_mgr.apply_approved_config(run_id, actor=user) == ()
    assert bus.state_store.projections(run_id).at_seq == seq_before
    assert bus.state_store.projections(run_id).roster.agents == {}
    obj_mgr.close()
