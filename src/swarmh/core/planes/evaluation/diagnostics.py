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

from swarmh.core.domain import (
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
from swarmh.core.kernel import (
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
        self._registry = plugin_registry
        self._configs = {k: dict(v) for k, v in (configs or {}).items()}
        self._run_configs: dict[RunId, dict[str, dict[str, Any]]] = {}
        self._applied_diag_fingerprints: dict[RunId, str] = {}
        self._active: set[RunId] = set()
        self._lock = threading.Lock()
        if scheduler is not None:
            self._unsubscribe = scheduler.subscribe(self._on_event)
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    def close(self) -> None:
        self._unsubscribe()

    @property
    def _plugins(self) -> tuple[PluginInterface, ...]:
        return tuple(
            p
            for pid in sorted(self._registry.ids_by_kind(PluginKind.DIAGNOSTIC))
            if (p := self._registry.get(PluginKind.DIAGNOSTIC, pid)) is not None
        )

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

    def set_run_configs(
        self,
        run_id: RunId,
        configs: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Install per-run diagnostic config overrides isolated strictly to `run_id`."""
        with self._lock:
            self._run_configs[run_id] = {str(k): dict(v) for k, v in configs.items()}
            self._applied_diag_fingerprints.pop(run_id, None)

    def _effective_run_configs(self, run_id: RunId) -> dict[str, dict[str, Any]]:
        proj = self._bus.state_store.projections(run_id)
        merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in self._configs.items()}
        pol_cfg = proj.control.control_policy_config
        raw_diag = pol_cfg.get("diagnostic_configs") if isinstance(pol_cfg, Mapping) else None
        if isinstance(raw_diag, Mapping):
            for k, v in raw_diag.items():
                if isinstance(v, Mapping):
                    merged[str(k)] = {**merged.get(str(k), {}), **dict(v)}
        with self._lock:
            explicit = self._run_configs.get(run_id)
        if explicit:
            for k, v in explicit.items():
                merged[str(k)] = {**merged.get(str(k), {}), **dict(v)}
        return merged

    def _is_enabled_for_run(self, run_id: RunId, plugin_id: str) -> bool:
        cfg = self._effective_run_configs(run_id).get(plugin_id)
        if cfg is None:
            return True
        raw = cfg.get("enabled", True)
        return bool(raw)

    def _ensure_active(self, run_id: RunId, ctx: ReadOnlyPluginContext) -> None:
        eff = self._effective_run_configs(run_id)
        fp = repr(sorted((k, sorted(v.items())) for k, v in eff.items()))
        with self._lock:
            already = run_id in self._active and self._applied_diag_fingerprints.get(run_id) == fp
            if already:
                return
            self._active.add(run_id)
            self._applied_diag_fingerprints[run_id] = fp
        for plugin in self._plugins:
            validate_plugin_effects(plugin.on_activate(ctx, eff.get(plugin.id, {})))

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
            if event.type != DIAGNOSTIC_EVENT and not self._is_enabled_for_run(run_id, plugin.id):
                continue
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
            self._run_configs.pop(run_id, None)
            self._applied_diag_fingerprints.pop(run_id, None)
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
