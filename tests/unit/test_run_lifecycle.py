"""Pure unit tests for run lifecycle state machine and versioned control records (M5-T1)."""

from __future__ import annotations

import pytest

from swarm_harness.core.domain import (
    ConfigRevision,
    DecisionRecord,
    FinalRunReport,
    InvalidRunTransitionError,
    ObjectiveRevision,
    PhaseRecord,
    RunLifecycleState,
    can_run_transition,
    parse_run_state,
    validate_run_transition,
)


@pytest.mark.unit
def test_run_lifecycle_valid_and_invalid_transitions() -> None:
    assert parse_run_state("created") is RunLifecycleState.DRAFT
    assert parse_run_state("draft") is RunLifecycleState.DRAFT
    assert parse_run_state("awaiting_approval") is RunLifecycleState.AWAITING_APPROVAL

    assert can_run_transition(RunLifecycleState.UNINITIALIZED, RunLifecycleState.DRAFT)
    assert can_run_transition(RunLifecycleState.DRAFT, RunLifecycleState.INTAKE)
    assert can_run_transition(RunLifecycleState.INTAKE, RunLifecycleState.AWAITING_APPROVAL)
    assert can_run_transition(RunLifecycleState.AWAITING_APPROVAL, RunLifecycleState.INTAKE)
    assert can_run_transition(RunLifecycleState.AWAITING_APPROVAL, RunLifecycleState.RUNNING)
    assert can_run_transition(RunLifecycleState.INTAKE, RunLifecycleState.RUNNING)
    assert can_run_transition(RunLifecycleState.RUNNING, RunLifecycleState.EVALUATING)
    assert can_run_transition(RunLifecycleState.EVALUATING, RunLifecycleState.RUNNING)
    assert can_run_transition(RunLifecycleState.RUNNING, RunLifecycleState.DECIDING)
    assert can_run_transition(RunLifecycleState.DECIDING, RunLifecycleState.RUNNING)
    assert can_run_transition(RunLifecycleState.RUNNING, RunLifecycleState.PAUSED)
    assert can_run_transition(RunLifecycleState.PAUSED, RunLifecycleState.RUNNING)
    assert can_run_transition(RunLifecycleState.RUNNING, RunLifecycleState.FINALIZING)
    assert can_run_transition(RunLifecycleState.FINALIZING, RunLifecycleState.TERMINATED)

    # Terminated is strictly terminal.
    for target in RunLifecycleState:
        assert not can_run_transition(RunLifecycleState.TERMINATED, target)
        with pytest.raises(InvalidRunTransitionError):
            validate_run_transition("run_1", RunLifecycleState.TERMINATED, target)

    # Uninitialized cannot jump directly to running.
    with pytest.raises(InvalidRunTransitionError):
        validate_run_transition("run_1", RunLifecycleState.UNINITIALIZED, RunLifecycleState.RUNNING)


@pytest.mark.unit
def test_versioned_control_records_serialization_round_trip() -> None:
    obj = ObjectiveRevision(
        revision=2,
        statement="Speed up JSONL parser >= 2.5x",
        constraints=("Keep public API unchanged",),
        success_criteria=("Bench >= 2.5x",),
        termination_conditions=("Verified candidate accepted",),
        author_id="intake-1",
        author_kind="swarm_agent",
        at_seq=4,
        approved=True,
        approved_by="albert",
        approved_at_seq=6,
    )
    assert ObjectiveRevision.from_dict(obj.to_dict()) == obj

    cfg = ConfigRevision(
        revision=1,
        topology="isolated",
        interaction="independent_exploration",
        decision="truth_wins",
        agents=({"agent_id": "ada", "harness": "fake", "model": "m1"},),
        control_policy="rule_table",
        evaluators=({"evaluator_id": "eval:shell", "kind": "shell"},),
        author_id="intake-1",
        author_kind="swarm_agent",
        at_seq=5,
        approved=True,
        approved_by="albert",
        approved_at_seq=7,
    )
    assert ConfigRevision.from_dict(cfg.to_dict()) == cfg

    phase = PhaseRecord(
        phase_id="phase_1",
        index=1,
        topology="isolated",
        interaction="independent_exploration",
        decision="truth_wins",
        started_at_seq=8,
        ended_at_seq=15,
        trigger="intake_approved",
        exit_reason="candidates_published",
    )
    assert PhaseRecord.from_dict(phase.to_dict()) == phase

    dec = DecisionRecord(
        protocol="truth_wins",
        accepted=True,
        selected_candidate_id="cand-h1",
        preserved_candidate_ids=("cand-h2",),
        rationale="Independent tests passed",
        verified_by_eval_id="eval_1",
        at_seq=20,
        phase_id="phase_2",
    )
    assert DecisionRecord.from_dict(dec.to_dict()) == dec

    report = FinalRunReport(
        run_id="run_1",
        outcome="accepted",
        reason="All constraints satisfied",
        selected_candidate_id="cand-h1",
        aim="Speed up parser",
        objective_revision=2,
        config_revision=1,
        phases=(phase.to_dict(),),
        decisions=(dec.to_dict(),),
        evaluation_ids=("eval_1",),
        budget_summary={"used_turns": 4},
        roster_summary={"ada": "exited"},
        unresolved_teardown=(),
        terminated_at="2026-12-07T06:00:00Z",
        at_seq=25,
    )
    assert FinalRunReport.from_dict(report.to_dict()) == report
