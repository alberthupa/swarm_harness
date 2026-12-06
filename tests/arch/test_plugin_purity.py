"""Architecture guard enforcing plugin purity (arch_summary.md §3.2, §9, §16.2)."""

from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    AgentDirective,
    AgentId,
    Clock,
    Done,
    Effect,
    Effects,
    Emit,
    Event,
    EventId,
    PhaseId,
    PluginContext,
    PluginInterface,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)

ALLOWED_EFFECT_TYPES = (AgentDirective, ProposedPrimitive, Emit, Done)
FORBIDDEN_CONTEXT_ATTR_PREFIXES = (
    "dispatch",
    "append",
    "mutate",
    "write",
    "set_",
    "delete",
    "kill",
    "spawn",
    "send",
)


def assert_plugin_effects_pure(effects: Iterable[object]) -> tuple[Effect, ...]:
    """Verify every item returned by a plugin is one of the four pure domain Effect types."""
    validated: list[Effect] = []
    for item in effects:
        if not isinstance(item, ALLOWED_EFFECT_TYPES):
            msg = f"Plugin returned forbidden non-Effect object: {type(item).__name__}"
            raise TypeError(msg)
        validated.append(item)
    return tuple(validated)


@pytest.mark.arch
def test_plugin_context_exposes_no_write_or_bus_handles() -> None:
    members = [
        name
        for name, _ in inspect.getmembers(PluginContext)
        if not name.startswith("_") and name != "is_protocol"
    ]
    assert set(members) == {"run_id", "phase_id", "clock", "state"}
    for member in members:
        assert not member.startswith(FORBIDDEN_CONTEXT_ATTR_PREFIXES)


@pytest.mark.arch
def test_plugin_purity_harness_accepts_pure_effects_and_rejects_impure_output() -> None:
    class _FakeClock:
        def now(self) -> datetime:
            return datetime(2026, 12, 6, 15, 0, tzinfo=UTC)

        def monotonic(self) -> float:
            return 1.0

    class _ReadOnlyContext:
        def __init__(self, state: Mapping[str, Any]) -> None:
            self._clock = _FakeClock()
            self._state = MappingProxyType(dict(state))

        @property
        def run_id(self) -> RunId:
            return RunId("run_pure_1")

        @property
        def phase_id(self) -> PhaseId | None:
            return PhaseId("phase_1")

        @property
        def clock(self) -> Clock:
            return self._clock

        @property
        def state(self) -> Mapping[str, Any]:
            return self._state

    class _PurePlugin:
        @property
        def id(self) -> str:
            return "policy.pure_stub"

        @property
        def version(self) -> str:
            return "0.1.0"

        @property
        def kind(self) -> PluginKind:
            return PluginKind.CONTROL_POLICY

        @property
        def config_schema(self) -> Mapping[str, Any]:
            return {"type": "object"}

        def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
            return (AgentDirective(to=AgentId("bo"), text="Start exploration"),)

        def on_event(self, ctx: PluginContext, event: Event) -> Effects:
            return (
                ProposedPrimitive(
                    primitive=Primitive(name="evaluation.request", params={"category": "artifact"}),
                    cause=event.event_id,
                ),
            )

        def on_deactivate(self, ctx: PluginContext) -> Effects:
            return (Done(result={"ok": True}),)

    ctx = _ReadOnlyContext({"topology": "mesh"})
    plugin = _PurePlugin()
    assert isinstance(ctx, PluginContext)
    assert isinstance(plugin, PluginInterface)

    ev = Event(
        event_id=EventId("ev_1"),
        run_id=RunId("run_pure_1"),
        seq=1,
        type="run.created",
        timestamp="2026-12-06T15:00:00Z",
        actor=Actor(kind=ActorKind.USER, id="u1"),
    )

    assert len(assert_plugin_effects_pure(plugin.on_activate(ctx, {}))) == 1
    assert len(assert_plugin_effects_pure(plugin.on_event(ctx, ev))) == 1
    assert len(assert_plugin_effects_pure(plugin.on_deactivate(ctx))) == 1

    # Mutating PluginContext.state must fail at runtime.
    raw_state: Any = ctx.state
    with pytest.raises(TypeError):
        raw_state["topology"] = "mutated"

    # Returning a non-Effect object must be rejected by the purity guard.
    with pytest.raises(TypeError, match="forbidden non-Effect"):
        assert_plugin_effects_pure([{"direct_mutation": True}])
