"""Evaluation-plane DiagnosticEngine: out-of-band process diagnostics on the trace (M9-T4).

arch_summary.md §1.2 (4) and §12.3: process diagnostics run out-of-band on traces. Every
registered DIAGNOSTIC plugin sees every committed event of every run, with a read-only
state view, and may only `Emit(diagnostic.raised)`. The engine records those through
`CommandBus.record_plugin_event` as the service principal `diagnostic:<id>`; it never acts
on a finding. Adopting the suggested trigger is a control policy's job, under the guard.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain import (
    ACTIVE_AGENT_STATES,
    Actor,
    ActorKind,
    Emit,
    Event,
    PluginInterface,
    PluginKind,
    RunId,
    RunProjectionSet,
    parse_agent_state,
)
from swarm_harness.core.kernel import (
    CommandBus,
    KernelScheduler,
    PluginRegistry,
    ReadOnlyPluginContext,
    validate_plugin_effects,
)

DIAGNOSTIC_EVENT = "diagnostic.raised"


def _state_view(proj: RunProjectionSet) -> dict[str, Any]:
    return {
        "run_id": str(proj.run_id),
        "at_seq": proj.at_seq,
        "active_agents": sorted(
            aid
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        ),
        "candidates": {cid: rec.to_dict() for cid, rec in proj.candidates.candidates.items()},
        "hypotheses": {k: v.to_dict() for k, v in proj.shared_state.hypotheses.items()},
        "posts": [p.to_dict() for p in proj.shared_state.posts],
        "evaluations": {eid: dict(rec) for eid, rec in proj.evaluation.results.items()},
    }


class DiagnosticEngine:
    """Feeds committed events to diagnostic plugins and records what they raise."""

    def __init__(
        self,
        bus: CommandBus,
        plugin_registry: PluginRegistry,
        *,
        scheduler: KernelScheduler | None = None,
        configs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._bus = bus
        self._plugins: tuple[PluginInterface, ...] = tuple(
            p
            for pid in sorted(plugin_registry.ids_by_kind(PluginKind.DIAGNOSTIC))
            if (p := plugin_registry.get(PluginKind.DIAGNOSTIC, pid)) is not None
        )
        self._configs = {k: dict(v) for k, v in (configs or {}).items()}
        self._active: set[RunId] = set()
        self._lock = threading.Lock()
        if scheduler is not None:
            self._unsubscribe = scheduler.subscribe(self._on_event)
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    def close(self) -> None:
        self._unsubscribe()

    @property
    def plugin_ids(self) -> tuple[str, ...]:
        return tuple(p.id for p in self._plugins)

    def _context(self, run_id: RunId) -> ReadOnlyPluginContext:
        proj = self._bus.state_store.projections(run_id)
        return ReadOnlyPluginContext(
            run_id=run_id,
            phase_id=proj.run_state.current_phase_id,
            clock=self._bus.clock,
            state=_state_view(proj),
        )

    def _ensure_active(self, run_id: RunId, ctx: ReadOnlyPluginContext) -> None:
        with self._lock:
            if run_id in self._active:
                return
            self._active.add(run_id)
        for plugin in self._plugins:
            validate_plugin_effects(plugin.on_activate(ctx, self._configs.get(plugin.id, {})))

    def _interested(self, plugin: PluginInterface, event: Event) -> bool:
        triggers = getattr(plugin, "trigger_events", None)
        return (
            event.type == DIAGNOSTIC_EVENT
            or not isinstance(triggers, frozenset)
            or not triggers
            or event.type in triggers
        )

    def _on_event(self, event: Event) -> None:
        if not self._plugins:
            return
        run_id = event.run_id
        if event.type == "run.terminated":
            self._deactivate(run_id)
            return
        plugins = [p for p in self._plugins if self._interested(p, event)]
        if not plugins:
            return
        ctx = self._context(run_id)
        self._ensure_active(run_id, ctx)
        for plugin in plugins:
            for effect in validate_plugin_effects(plugin.on_event(ctx, event)):
                if isinstance(effect, Emit) and effect.event_type == DIAGNOSTIC_EVENT:
                    self._bus.record_plugin_event(
                        run_id,
                        event_type=DIAGNOSTIC_EVENT,
                        payload=effect.payload,
                        actor=Actor(kind=ActorKind.SERVICE, id=f"diagnostic:{plugin.id}"),
                        cause=event.event_id,
                    )

    def _deactivate(self, run_id: RunId) -> None:
        with self._lock:
            if run_id not in self._active:
                return
            self._active.discard(run_id)
        ctx = self._context(run_id)
        for plugin in self._plugins:
            validate_plugin_effects(plugin.on_deactivate(ctx))

    def restore(self, run_id: RunId) -> int:
        """Rebuild diagnostic bookkeeping after a restart by replaying the run's log silently.

        Effects are discarded (they were recorded before the crash). Prior `diagnostic.raised`
        events re-mark their subjects, so nothing is raised twice. Returns the replayed count.
        """
        events = self._bus.event_log.events(run_id)
        if not self._plugins or any(e.type == "run.terminated" for e in events):
            return 0
        ctx = self._context(run_id)
        self._ensure_active(run_id, ctx)
        for ev in events:
            for plugin in self._plugins:
                if self._interested(plugin, ev):
                    validate_plugin_effects(plugin.on_event(ctx, ev))
        return len(events)


__all__ = ["DIAGNOSTIC_EVENT", "DiagnosticEngine"]
