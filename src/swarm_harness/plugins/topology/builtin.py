"""Built-in pure topology plugins implementing TopologyPlugin / PluginInterface (M4-T2)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    TopologyConfig,
    TopologyGraph,
    TopologyKind,
    TopologyViolationError,
    build_topology_graph,
)


class BuiltinTopologyPlugin:
    """Pure side-effect-free topology plugin backed by `build_topology_graph`."""

    def __init__(self, topology_kind: TopologyKind, *, version: str = "1.0.0") -> None:
        self._topology_kind = topology_kind
        self._version = version
        self._schema: Mapping[str, Any] = MappingProxyType(
            {
                "type": "object",
                "properties": {
                    "agents": {"type": "array"},
                    "edges": {"type": "array"},
                    "roles": {"type": "object"},
                    "hub": {"type": "string"},
                },
            }
        )

    @property
    def id(self) -> str:
        return self._topology_kind.value

    @property
    def version(self) -> str:
        return self._version

    @property
    def kind(self) -> PluginKind:
        return PluginKind.TOPOLOGY

    @property
    def topology_kind(self) -> TopologyKind:
        return self._topology_kind

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return self._schema

    def build_graph(self, config: TopologyConfig, *, revision: int = 0) -> TopologyGraph:
        if config.kind is not self._topology_kind:
            msg = f"Topology plugin '{self.id}' cannot build config for '{config.kind.value}'"
            raise TopologyViolationError(msg)
        return build_topology_graph(config, revision=revision)

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        _ = (ctx, config)
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        _ = (ctx, event)
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        _ = ctx
        return (Done(result={"topology": self.id}),)


def create_v1_topology_plugins() -> tuple[BuiltinTopologyPlugin, ...]:
    """Return the v1 active topology plugins (arch_summary.md §17.1)."""
    return (
        BuiltinTopologyPlugin(TopologyKind.ISOLATED),
        BuiltinTopologyPlugin(TopologyKind.STAR),
        BuiltinTopologyPlugin(TopologyKind.MESH),
        BuiltinTopologyPlugin(TopologyKind.BLACKBOARD),
    )


def create_all_topology_plugins() -> tuple[BuiltinTopologyPlugin, ...]:
    """Return topology plugins for all nine representable topologies (arch §10.3)."""
    return tuple(BuiltinTopologyPlugin(kind) for kind in TopologyKind)


__all__ = [
    "BuiltinTopologyPlugin",
    "create_all_topology_plugins",
    "create_v1_topology_plugins",
]
