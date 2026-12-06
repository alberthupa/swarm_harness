"""Kernel plugin registry and read-only plugin context (M4-T2, M4-T5, arch §5.1, §9)."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain import (
    AgentDirective,
    Clock,
    Done,
    Effect,
    Emit,
    PhaseId,
    PluginError,
    PluginInterface,
    PluginKind,
    ProposedPrimitive,
    RunId,
)

ALLOWED_EFFECT_TYPES = (AgentDirective, ProposedPrimitive, Emit, Done)


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_deep_freeze(item) for item in value)
    return copy.deepcopy(value)


def validate_plugin_effects(effects: Iterable[object]) -> tuple[Effect, ...]:
    """Ensure every item returned by a plugin is one of the four pure Effect types."""
    validated: list[Effect] = []
    for item in effects:
        if not isinstance(item, ALLOWED_EFFECT_TYPES):
            msg = f"Plugin returned forbidden non-Effect object: {type(item).__name__}"
            raise TypeError(msg)
        validated.append(item)
    return tuple(validated)


class ReadOnlyPluginContext:
    """Immutable read-only PluginContext passed to plugins; exposes no write handles."""

    __slots__ = ("_clock", "_phase_id", "_run_id", "_state")

    def __init__(
        self,
        *,
        run_id: RunId,
        phase_id: PhaseId | None,
        clock: Clock,
        state: Mapping[str, Any],
    ) -> None:
        self._run_id = run_id
        self._phase_id = phase_id
        self._clock = clock
        self._state: Mapping[str, Any] = _deep_freeze(dict(state))

    @property
    def run_id(self) -> RunId:
        return self._run_id

    @property
    def phase_id(self) -> PhaseId | None:
        return self._phase_id

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def state(self) -> Mapping[str, Any]:
        return self._state


class PluginRegistry:
    """Versioned registry for dimension plugins indexed by `(PluginKind, id)`."""

    def __init__(self, plugins: Iterable[PluginInterface] = ()) -> None:
        self._plugins: dict[tuple[PluginKind, str], PluginInterface] = {}
        for plugin in plugins:
            self.register(plugin)

    def register(self, plugin: PluginInterface) -> None:
        raw_plugin: Any = plugin
        if not isinstance(raw_plugin, PluginInterface):
            msg = f"Object {type(plugin).__name__} does not implement PluginInterface"
            raise PluginError(msg)
        if not plugin.id:
            msg = "Plugin id must be non-empty"
            raise PluginError(msg)
        if not plugin.version:
            msg = f"Plugin '{plugin.id}' must declare a non-empty version"
            raise PluginError(msg)
        key = (plugin.kind, plugin.id)
        if key in self._plugins:
            msg = f"Duplicate plugin registration for {plugin.kind.value}:{plugin.id}"
            raise PluginError(msg)
        self._plugins[key] = plugin

    def get(self, kind: PluginKind, plugin_id: str) -> PluginInterface | None:
        return self._plugins.get((kind, plugin_id))

    def require(self, kind: PluginKind, plugin_id: str) -> PluginInterface:
        plugin = self.get(kind, plugin_id)
        if plugin is None:
            known = sorted(pid for k, pid in self._plugins if k is kind)
            msg = f"Unknown {kind.value} plugin '{plugin_id}' (registered: {known})"
            raise PluginError(msg)
        return plugin

    def list_by_kind(self, kind: PluginKind) -> tuple[PluginInterface, ...]:
        return tuple(
            plugin
            for (k, _), plugin in sorted(self._plugins.items(), key=lambda item: item[0][1])
            if k is kind
        )

    def ids_by_kind(self, kind: PluginKind) -> frozenset[str]:
        return frozenset(pid for k, pid in self._plugins if k is kind)

    def versions_manifest(self) -> dict[str, str]:
        """Return `{kind:id: version}` mapping recorded per run for reproducibility."""
        return {
            f"{k.value}:{pid}": plugin.version
            for (k, pid), plugin in sorted(
                self._plugins.items(), key=lambda item: (item[0][0].value, item[0][1])
            )
        }


__all__ = [
    "PluginRegistry",
    "ReadOnlyPluginContext",
    "validate_plugin_effects",
]
