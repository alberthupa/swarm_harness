"""Reusable plugin conformance test kit (M4-T5, arch_summary.md §9, §16.1)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    AgentDirective,
    Emit,
    Event,
    EventId,
    PhaseId,
    PluginInterface,
    PluginKind,
    RunId,
)
from swarm_harness.core.kernel import ReadOnlyPluginContext, validate_plugin_effects


class _FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 6, 18, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 100.0


def make_plugin_context(
    state: Mapping[str, Any],
    *,
    run_id: RunId | None = None,
    phase_id: PhaseId | None = None,
) -> ReadOnlyPluginContext:
    return ReadOnlyPluginContext(
        run_id=run_id if run_id is not None else RunId("run_conformance_1"),
        phase_id=phase_id if phase_id is not None else PhaseId("phase_1"),
        clock=_FixedClock(),
        state=state,
    )


def assert_plugin_conforms(
    plugin: PluginInterface,
    *,
    expected_kind: PluginKind,
    activation_config: Mapping[str, Any] | None = None,
    initial_state: Mapping[str, Any] | None = None,
) -> None:
    """Assert universal PluginInterface conformance & purity invariants."""
    assert isinstance(plugin, PluginInterface)
    assert isinstance(plugin.id, str) and plugin.id.strip() != ""
    assert isinstance(plugin.version, str) and plugin.version.strip() != ""
    assert plugin.kind is expected_kind
    assert isinstance(plugin.config_schema, Mapping)

    state = (
        dict(initial_state)
        if initial_state is not None
        else {
            "aim": "Conformance test objective",
            "active_agents": ["ada", "bo"],
            "candidates": {},
            "hypotheses": {},
            "posts": [],
        }
    )
    ctx = make_plugin_context(state)
    cfg = dict(activation_config) if activation_config is not None else {}

    # 1. on_activate returns pure Effects only and never mutates context.
    act_effects = validate_plugin_effects(plugin.on_activate(ctx, cfg))
    if expected_kind is PluginKind.INTERACTION:
        directives = [e for e in act_effects if isinstance(e, AgentDirective)]
        assert len(directives) >= 1, (
            f"Interaction plugin '{plugin.id}' must emit directives on activate"
        )

    # 2. Unrelated event is handled gracefully with pure Effects only.
    unrelated = Event(
        event_id=EventId("ev_unrelated"),
        run_id=ctx.run_id,
        seq=1,
        type="run.created",
        timestamp="2026-12-06T18:00:00Z",
        actor=Actor(kind=ActorKind.USER, id="albert"),
        payload={"aim": "Conformance test objective", "approval_mode": "supervised"},
    )
    validate_plugin_effects(plugin.on_event(ctx, unrelated))

    # 3. on_deactivate returns pure Effects only.
    validate_plugin_effects(plugin.on_deactivate(ctx))


def assert_interaction_exit_condition(
    plugin: PluginInterface,
    *,
    activation_config: Mapping[str, Any],
    initial_state: Mapping[str, Any],
    trigger_state: Mapping[str, Any],
    trigger_event: Event,
) -> Emit:
    """Assert an interaction plugin emits `phase.exit_condition_met` once on completion."""
    run_id = trigger_event.run_id
    act_ctx = make_plugin_context(initial_state, run_id=run_id)
    validate_plugin_effects(plugin.on_activate(act_ctx, activation_config))

    trig_ctx = make_plugin_context(trigger_state, run_id=run_id)
    effects = validate_plugin_effects(plugin.on_event(trig_ctx, trigger_event))
    exits = [
        e for e in effects if isinstance(e, Emit) and e.event_type == "phase.exit_condition_met"
    ]
    assert len(exits) == 1, (
        f"Expected exactly one phase.exit_condition_met from '{plugin.id}', got {exits}"
    )
    assert exits[0].payload["protocol"] == plugin.id
    assert exits[0].payload["reason"] != ""

    # Duplicate trigger must NOT emit a second phase.exit_condition_met.
    repeat_effects = validate_plugin_effects(plugin.on_event(trig_ctx, trigger_event))
    repeat_exits = [
        e
        for e in repeat_effects
        if isinstance(e, Emit) and e.event_type == "phase.exit_condition_met"
    ]
    assert repeat_exits == []

    validate_plugin_effects(plugin.on_deactivate(trig_ctx))
    return exits[0]


__all__ = [
    "assert_interaction_exit_condition",
    "assert_plugin_conforms",
    "make_plugin_context",
]
