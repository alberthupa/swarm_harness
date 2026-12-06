"""Pure domain model for agent lifecycle state machine (M4-T1, arch_summary.md §10.1)."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from swarm_harness.core.domain.errors import InvalidAgentTransitionError
from swarm_harness.core.domain.session import SessionState


class AgentLifecycleState(StrEnum):
    """Per-agent lifecycle states (arch_summary.md §10.1)."""

    CREATED = "created"
    STARTING = "starting"
    WORKING = "working"
    IDLE = "idle"
    DONE = "done"
    BLOCKED = "blocked"
    EXITED = "exited"
    LOST = "lost"
    FAILED = "failed"


ACTIVE_AGENT_STATES: frozenset[AgentLifecycleState] = frozenset(
    {
        AgentLifecycleState.STARTING,
        AgentLifecycleState.WORKING,
        AgentLifecycleState.IDLE,
        AgentLifecycleState.BLOCKED,
    }
)

TERMINAL_AGENT_STATES: frozenset[AgentLifecycleState] = frozenset(
    {
        AgentLifecycleState.DONE,
        AgentLifecycleState.EXITED,
        AgentLifecycleState.FAILED,
    }
)

ALLOWED_AGENT_TRANSITIONS: Mapping[AgentLifecycleState, frozenset[AgentLifecycleState]] = (
    MappingProxyType(
        {
            AgentLifecycleState.CREATED: frozenset(
                {
                    AgentLifecycleState.STARTING,
                    AgentLifecycleState.FAILED,
                }
            ),
            AgentLifecycleState.STARTING: frozenset(
                {
                    AgentLifecycleState.STARTING,
                    AgentLifecycleState.WORKING,
                    AgentLifecycleState.IDLE,
                    AgentLifecycleState.DONE,
                    AgentLifecycleState.BLOCKED,
                    AgentLifecycleState.EXITED,
                    AgentLifecycleState.LOST,
                    AgentLifecycleState.FAILED,
                }
            ),
            AgentLifecycleState.WORKING: frozenset(
                {
                    AgentLifecycleState.WORKING,
                    AgentLifecycleState.IDLE,
                    AgentLifecycleState.DONE,
                    AgentLifecycleState.BLOCKED,
                    AgentLifecycleState.EXITED,
                    AgentLifecycleState.LOST,
                    AgentLifecycleState.FAILED,
                }
            ),
            AgentLifecycleState.IDLE: frozenset(
                {
                    AgentLifecycleState.WORKING,
                    AgentLifecycleState.IDLE,
                    AgentLifecycleState.DONE,
                    AgentLifecycleState.BLOCKED,
                    AgentLifecycleState.EXITED,
                    AgentLifecycleState.LOST,
                    AgentLifecycleState.FAILED,
                }
            ),
            AgentLifecycleState.BLOCKED: frozenset(
                {
                    AgentLifecycleState.WORKING,
                    AgentLifecycleState.IDLE,
                    AgentLifecycleState.DONE,
                    AgentLifecycleState.BLOCKED,
                    AgentLifecycleState.EXITED,
                    AgentLifecycleState.LOST,
                    AgentLifecycleState.FAILED,
                }
            ),
            AgentLifecycleState.LOST: frozenset(
                {
                    AgentLifecycleState.STARTING,
                    AgentLifecycleState.WORKING,
                    AgentLifecycleState.IDLE,
                    AgentLifecycleState.EXITED,
                    AgentLifecycleState.FAILED,
                    AgentLifecycleState.LOST,
                }
            ),
            AgentLifecycleState.DONE: frozenset(
                {
                    AgentLifecycleState.STARTING,
                    AgentLifecycleState.EXITED,
                }
            ),
            AgentLifecycleState.EXITED: frozenset(
                {
                    AgentLifecycleState.STARTING,
                }
            ),
            AgentLifecycleState.FAILED: frozenset(
                {
                    AgentLifecycleState.STARTING,
                }
            ),
        }
    )
)

_STATE_ALIASES: Mapping[str, AgentLifecycleState] = MappingProxyType(
    {
        "killed": AgentLifecycleState.EXITED,
        "error": AgentLifecycleState.FAILED,
    }
)


def parse_agent_state(raw: str | AgentLifecycleState) -> AgentLifecycleState:
    """Parse a raw status string or enum into a canonical AgentLifecycleState."""
    if isinstance(raw, AgentLifecycleState):
        return raw
    normalized = str(raw).strip().lower()
    if normalized in _STATE_ALIASES:
        return _STATE_ALIASES[normalized]
    try:
        return AgentLifecycleState(normalized)
    except ValueError as exc:
        msg = f"Unknown agent lifecycle state: '{raw}'"
        raise ValueError(msg) from exc


def session_state_to_agent_state(state: SessionState) -> AgentLifecycleState:
    """Map a SessionPort SessionState onto the agent lifecycle state machine."""
    mapping: Mapping[SessionState, AgentLifecycleState] = {
        SessionState.CREATED: AgentLifecycleState.CREATED,
        SessionState.STARTING: AgentLifecycleState.STARTING,
        SessionState.WORKING: AgentLifecycleState.WORKING,
        SessionState.IDLE: AgentLifecycleState.IDLE,
        SessionState.DONE: AgentLifecycleState.DONE,
        SessionState.BLOCKED: AgentLifecycleState.BLOCKED,
        SessionState.EXITED: AgentLifecycleState.EXITED,
        SessionState.LOST: AgentLifecycleState.LOST,
        SessionState.ERROR: AgentLifecycleState.FAILED,
        SessionState.REMOVED: AgentLifecycleState.EXITED,
    }
    return mapping[state]


def can_transition(
    current: AgentLifecycleState | str,
    target: AgentLifecycleState | str,
) -> bool:
    """Return True iff `current -> target` is a permitted lifecycle transition."""
    cur = parse_agent_state(current)
    tgt = parse_agent_state(target)
    return tgt in ALLOWED_AGENT_TRANSITIONS[cur]


def validate_agent_transition(
    agent_id: str,
    current: AgentLifecycleState | str,
    target: AgentLifecycleState | str,
) -> AgentLifecycleState:
    """Validate `current -> target`, returning target or raising InvalidAgentTransitionError."""
    cur = parse_agent_state(current)
    tgt = parse_agent_state(target)
    if tgt not in ALLOWED_AGENT_TRANSITIONS[cur]:
        raise InvalidAgentTransitionError(agent_id, cur.value, tgt.value)
    return tgt


__all__ = [
    "ACTIVE_AGENT_STATES",
    "ALLOWED_AGENT_TRANSITIONS",
    "TERMINAL_AGENT_STATES",
    "AgentLifecycleState",
    "can_transition",
    "parse_agent_state",
    "session_state_to_agent_state",
    "validate_agent_transition",
]
