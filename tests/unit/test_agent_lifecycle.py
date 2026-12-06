"""Pure unit tests for the agent lifecycle state machine (M4-T1, arch §10.1)."""

from __future__ import annotations

import itertools

import pytest

from swarm_harness.core.domain import (
    ALLOWED_AGENT_TRANSITIONS,
    AgentLifecycleState,
    InvalidAgentTransitionError,
    SessionState,
    can_transition,
    parse_agent_state,
    session_state_to_agent_state,
    validate_agent_transition,
)


@pytest.mark.unit
def test_every_lifecycle_state_has_transition_entry_and_allowed_edges_pass() -> None:
    all_states = set(AgentLifecycleState)
    assert set(ALLOWED_AGENT_TRANSITIONS.keys()) == all_states

    for current, targets in ALLOWED_AGENT_TRANSITIONS.items():
        for target in all_states:
            if target in targets:
                assert can_transition(current, target) is True
                assert validate_agent_transition("ada", current, target) is target
            else:
                assert can_transition(current, target) is False
                with pytest.raises(InvalidAgentTransitionError) as exc_info:
                    validate_agent_transition("ada", current, target)
                assert exc_info.value.agent_id == "ada"
                assert exc_info.value.current_state == current.value
                assert exc_info.value.target_state == target.value


@pytest.mark.unit
def test_happy_path_and_failure_paths() -> None:
    # Standard forward lifecycle: created -> starting -> working -> idle -> done
    path = [
        AgentLifecycleState.CREATED,
        AgentLifecycleState.STARTING,
        AgentLifecycleState.WORKING,
        AgentLifecycleState.IDLE,
        AgentLifecycleState.DONE,
    ]
    for prev, nxt in itertools.pairwise(path):
        assert validate_agent_transition("bo", prev, nxt) is nxt

    # Blocked, lost, exited, failed transitions and restart recovery
    assert (
        validate_agent_transition("bo", AgentLifecycleState.WORKING, AgentLifecycleState.BLOCKED)
        is AgentLifecycleState.BLOCKED
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.BLOCKED, AgentLifecycleState.WORKING)
        is AgentLifecycleState.WORKING
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.WORKING, AgentLifecycleState.LOST)
        is AgentLifecycleState.LOST
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.LOST, AgentLifecycleState.IDLE)
        is AgentLifecycleState.IDLE
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.IDLE, AgentLifecycleState.EXITED)
        is AgentLifecycleState.EXITED
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.EXITED, AgentLifecycleState.STARTING)
        is AgentLifecycleState.STARTING
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.STARTING, AgentLifecycleState.FAILED)
        is AgentLifecycleState.FAILED
    )
    assert (
        validate_agent_transition("bo", AgentLifecycleState.FAILED, AgentLifecycleState.STARTING)
        is AgentLifecycleState.STARTING
    )


@pytest.mark.unit
def test_parse_agent_state_aliases_and_session_state_mapping() -> None:
    assert parse_agent_state("killed") is AgentLifecycleState.EXITED
    assert parse_agent_state("error") is AgentLifecycleState.FAILED
    assert parse_agent_state("WORKING") is AgentLifecycleState.WORKING

    with pytest.raises(ValueError, match="Unknown agent lifecycle state"):
        parse_agent_state("teleported")

    for sess_state in SessionState:
        mapped = session_state_to_agent_state(sess_state)
        assert isinstance(mapped, AgentLifecycleState)
    assert session_state_to_agent_state(SessionState.ERROR) is AgentLifecycleState.FAILED
    assert session_state_to_agent_state(SessionState.BLOCKED) is AgentLifecycleState.BLOCKED
