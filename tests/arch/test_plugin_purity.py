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


@pytest.mark.arch
def test_all_builtin_plugins_return_only_pure_effects_under_frozen_context() -> None:
    """Every built-in topology, interaction, decision, and policy plugin must be strictly pure."""
    from swarm_harness.core.kernel import ReadOnlyPluginContext
    from swarm_harness.plugins.decision import create_all_decision_plugins
    from swarm_harness.plugins.diagnostic import create_builtin_diagnostic_plugins
    from swarm_harness.plugins.interaction import create_builtin_interaction_plugins
    from swarm_harness.plugins.policy import create_builtin_policy_plugins
    from swarm_harness.plugins.topology import create_all_topology_plugins

    class _Clock:
        def now(self) -> datetime:
            return datetime(2026, 12, 6, 18, 0, tzinfo=UTC)

        def monotonic(self) -> float:
            return 1.0

    ctx = ReadOnlyPluginContext(
        run_id=RunId("run_arch_purity"),
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state={
            "aim": "Purity verification",
            "active_agents": ["ada", "bo"],
            "candidates": {},
            "hypotheses": {},
            "posts": [],
            "evaluations": {},
            "phases": [],
            "decisions": [],
        },
    )
    sample_event = Event(
        event_id=EventId("ev_purity_1"),
        run_id=RunId("run_arch_purity"),
        seq=1,
        type="candidate.published",
        timestamp="2026-12-06T18:00:00Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="ada"),
        payload={"candidate_id": "cand-1", "revision": 1, "summary": "Draft"},
    )

    all_plugins: tuple[PluginInterface, ...] = (
        *create_all_topology_plugins(),
        *create_builtin_interaction_plugins(),
        *create_all_decision_plugins(),
        *create_builtin_policy_plugins(),
        *create_builtin_diagnostic_plugins(),
    )
    # 9 topologies + 10 interactions + 11 decisions + 3 policies + 4 diagnostics
    assert len(all_plugins) == 37
    for plugin in all_plugins:
        assert isinstance(plugin, PluginInterface)
        assert_plugin_effects_pure(plugin.on_activate(ctx, {}))
        assert_plugin_effects_pure(plugin.on_event(ctx, sample_event))
        assert_plugin_effects_pure(plugin.on_deactivate(ctx))
