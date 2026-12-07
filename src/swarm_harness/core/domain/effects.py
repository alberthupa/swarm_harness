"""Side-effect-free plugin return values (arch_summary.md §9)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from swarm_harness.core.domain.ids import AgentId, EventId
from swarm_harness.core.domain.primitives import Primitive


@dataclass(frozen=True, slots=True)
class AgentDirective:
    """Directive addressed to a specific agent session."""

    to: AgentId
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProposedPrimitive:
    """A primitive proposed by a plugin for routing through the command bus."""

    primitive: Primitive
    justification: str | None = None
    cause: EventId | None = None


@dataclass(frozen=True, slots=True)
class Emit:
    """An internal domain event emitted by a plugin for kernel recording."""

    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Done:
    """Signals completion of a plugin's scoped task with a structured result."""

    result: Any


# Kernel timer kind an interaction protocol receives as `deadline.reached` when its config sets
# `clock_interval_seconds` (scheduler ticks -> interaction directives, arch §17.3; M6-T1).
INTERACTION_CLOCK_TIMER_KIND = "interaction_clock"

Effect = AgentDirective | ProposedPrimitive | Emit | Done
Effects = Sequence[Effect]

__all__ = [
    "INTERACTION_CLOCK_TIMER_KIND",
    "AgentDirective",
    "Done",
    "Effect",
    "Effects",
    "Emit",
    "ProposedPrimitive",
]
