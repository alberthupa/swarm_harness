"""Dimension plugin contracts (arch_summary.md §9)."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from swarm_harness.core.domain.effects import Effects
from swarm_harness.core.domain.events import Event
from swarm_harness.core.domain.ids import PhaseId, RunId
from swarm_harness.core.domain.ports import Clock
from swarm_harness.core.domain.topology import TopologyConfig, TopologyGraph, TopologyKind


class PluginKind(StrEnum):
    """The pluggable swarm dimension categories (arch_summary.md §9)."""

    TOPOLOGY = "topology"
    INTERACTION = "interaction"
    DECISION = "decision"
    EVALUATOR = "evaluator"
    DIAGNOSTIC = "diagnostic"
    HEALTH_CHECKER = "health_checker"
    CONTROL_POLICY = "control_policy"


@runtime_checkable
class PluginContext(Protocol):
    """Read-only context passed to plugins; exposes no mutation handles."""

    @property
    def run_id(self) -> RunId: ...

    @property
    def phase_id(self) -> PhaseId | None: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def state(self) -> Mapping[str, Any]: ...


@runtime_checkable
class PluginInterface(Protocol):
    """Uniform side-effect-free contract implemented by all dimension plugins."""

    @property
    def id(self) -> str: ...

    @property
    def version(self) -> str: ...

    @property
    def kind(self) -> PluginKind: ...

    @property
    def config_schema(self) -> Mapping[str, Any]: ...

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects: ...

    def on_event(self, ctx: PluginContext, event: Event) -> Effects: ...

    def on_deactivate(self, ctx: PluginContext) -> Effects: ...


@runtime_checkable
class TopologyPlugin(PluginInterface, Protocol):
    """Topology plugin specialization: pure `config -> TopologyGraph` builder (arch §9)."""

    @property
    def topology_kind(self) -> TopologyKind: ...

    def build_graph(self, config: TopologyConfig, *, revision: int = 0) -> TopologyGraph: ...


__all__ = ["PluginContext", "PluginInterface", "PluginKind", "TopologyPlugin"]
