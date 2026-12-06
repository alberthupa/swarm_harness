"""Execution-plane TopologyService: manages run topology graphs via CommandBus (M4-T2)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain import (
    ACTIVE_AGENT_STATES,
    V1_ACTIVE_TOPOLOGIES,
    CommandStatus,
    PluginKind,
    RunId,
    RunProjectionSet,
    TopologyConfig,
    TopologyGraph,
    TopologyKind,
    TopologyPlugin,
    TopologyViolationError,
    build_topology_graph,
    parse_agent_state,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PluginRegistry,
)


def _reject(ctx: CommandContext, *, reason: str, error_code: str) -> HandlerOutput:
    return HandlerOutput(
        events=(
            EmittedEvent(
                event_type="primitive.rejected",
                payload={
                    "command_id": str(ctx.envelope.command_id),
                    "envelope_id": str(ctx.envelope.envelope_id),
                    "primitive": ctx.envelope.primitive,
                    "reason": reason,
                    "error_code": error_code,
                },
            ),
        ),
        status=CommandStatus.REJECTED,
        reason=reason,
        error_code=error_code,
    )


def _parse_edges(raw_edges: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_edges, (list, tuple)):
        return ()
    parsed: list[tuple[str, str]] = []
    for item in raw_edges:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            parsed.append((str(item[0]), str(item[1])))
        elif isinstance(item, Mapping) and "from" in item and "to" in item:
            parsed.append((str(item["from"]), str(item["to"])))
        else:
            msg = f"Invalid edge entry in topology.reconfigure: {item!r}"
            raise TopologyViolationError(msg)
    return tuple(parsed)


class TopologyService:
    """Maintains the active communication topology graph purely from CommandBus projections.

    Invariants (arch_summary.md §3.2, §10.3, §17.1):
    - Never mutates topology state directly; `topology.reconfigure` always runs through CommandBus.
    - All nine topologies are representable by the graph model; by default the v1 active subset
      (`isolated`, `star`, `mesh`, `blackboard`) is enabled (or whatever topology plugins are
      registered in `plugin_registry`).
    - When no topology has been configured yet for a run, defaults fail-closed to `isolated`.
    """

    def __init__(
        self,
        bus: CommandBus,
        *,
        plugin_registry: PluginRegistry | None = None,
        active_topologies: frozenset[TopologyKind] | None = None,
    ) -> None:
        self._bus = bus
        self._plugin_registry = plugin_registry
        if active_topologies is not None:
            self._active_topologies = active_topologies
        elif plugin_registry is not None and plugin_registry.ids_by_kind(PluginKind.TOPOLOGY):
            self._active_topologies = frozenset(
                TopologyKind(pid) for pid in plugin_registry.ids_by_kind(PluginKind.TOPOLOGY)
            )
        else:
            self._active_topologies = V1_ACTIVE_TOPOLOGIES

        self._bus.register_handler("topology.reconfigure", self._handle_reconfigure)
        self._bus.register_handler("topology.show", self._handle_show)

    @property
    def active_topologies(self) -> frozenset[TopologyKind]:
        return self._active_topologies

    def _build_via_plugin_or_core(
        self,
        config: TopologyConfig,
        *,
        revision: int,
    ) -> TopologyGraph:
        if self._plugin_registry is not None:
            plugin = self._plugin_registry.get(PluginKind.TOPOLOGY, config.kind.value)
            if isinstance(plugin, TopologyPlugin):
                return plugin.build_graph(config, revision=revision)
        return build_topology_graph(config, revision=revision)

    def graph_from_projections(self, projections: RunProjectionSet) -> TopologyGraph:
        """Derive the authoritative live TopologyGraph purely from immutable projections."""
        topo_proj = projections.topology
        active_agents = tuple(
            sorted(
                aid
                for aid, rec in projections.roster.agents.items()
                if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
            )
        )
        kind = (
            TopologyKind(topo_proj.graph) if topo_proj.graph is not None else TopologyKind.ISOLATED
        )
        roles = dict(topo_proj.roles)
        for aid in active_agents:
            rec = projections.roster.agents[aid]
            if rec.role is not None and aid not in roles:
                roles[aid] = rec.role
        config = TopologyConfig(
            kind=kind,
            agents=active_agents,
            roles=roles,
            edges=topo_proj.edges,
        )
        return self._build_via_plugin_or_core(config, revision=topo_proj.revision)

    def current_graph(self, run_id: RunId) -> TopologyGraph:
        """Return the current TopologyGraph for `run_id` derived from kernel projections."""
        return self.graph_from_projections(self._bus.state_store.projections(run_id))

    def _handle_reconfigure(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        raw_graph = str(params["graph"])
        try:
            kind = TopologyKind(raw_graph)
        except ValueError:
            return _reject(
                ctx,
                reason=(
                    f"Unknown topology kind '{raw_graph}' "
                    f"(valid: {[k.value for k in TopologyKind]})"
                ),
                error_code="unknown_topology",
            )

        if kind not in self._active_topologies:
            return _reject(
                ctx,
                reason=(
                    f"Topology '{kind.value}' is not active in this runtime "
                    f"(active: {sorted(k.value for k in self._active_topologies)})"
                ),
                error_code="topology_not_active",
            )

        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        active_agents = tuple(
            sorted(
                aid
                for aid, rec in proj.roster.agents.items()
                if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
            )
        )

        raw_roles = params.get("roles")
        roles: dict[str, str] = (
            {str(k): str(v) for k, v in raw_roles.items()}
            if isinstance(raw_roles, Mapping)
            else dict(proj.topology.roles)
        )

        try:
            edges = _parse_edges(params.get("edges")) if "edges" in params else ()
            config = TopologyConfig(
                kind=kind,
                agents=active_agents,
                roles=roles,
                edges=edges,
            )
            graph = self._build_via_plugin_or_core(
                config,
                revision=proj.topology.revision + 1,
            )
        except TopologyViolationError as exc:
            return _reject(ctx, reason=str(exc), error_code="invalid_topology_config")

        canonical_edges = [[a, b] for a, b in sorted(graph.edges)]
        payload: dict[str, Any] = {
            "graph": graph.kind.value,
            "edges": canonical_edges,
            "roles": dict(graph.roles),
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="topology.reconfigured", payload=payload),),
            result=graph.to_dict(),
        )

    def _handle_show(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        graph = self.graph_from_projections(proj)
        return HandlerOutput(events=(), result=graph.to_dict())


__all__ = ["TopologyService"]
