"""Composition root wiring kernel, execution plane, plugins, and startup reconciliation (M4-T6)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from swarm_harness.core.domain import (
    Clock,
    HarnessDriverPort,
    ReconciliationProbe,
    ReconciliationReport,
    RunId,
    SessionPort,
    StoragePort,
    TrustReconciliationReport,
)
from swarm_harness.core.kernel import (
    CommandBus,
    PluginRegistry,
    RestartReconciler,
    load_projection_set,
)
from swarm_harness.core.planes.execution import (
    AgentManager,
    InteractionProtocolEngine,
    MessageRouter,
    SharedStateService,
    TopologyService,
)
from swarm_harness.plugins.interaction import create_builtin_interaction_plugins
from swarm_harness.plugins.topology import create_v1_topology_plugins

_INACTIVE_RUN_STATUSES: frozenset[str] = frozenset({"terminated", "completed"})


@dataclass(frozen=True, slots=True)
class StartupReconciliationReport:
    """Combined storage/effect + harness trust-journal reconciliation report on daemon boot."""

    storage_report: ReconciliationReport | None
    active_run_ids: tuple[RunId, ...] = ()
    trust_reports: Mapping[str, TrustReconciliationReport] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        if not isinstance(self.trust_reports, MappingProxyType):
            object.__setattr__(
                self,
                "trust_reports",
                MappingProxyType(dict(sorted(self.trust_reports.items()))),
            )


class SwarmExecutionDaemon:
    """Composition root wiring ports, plugins, CommandBus, and the Execution plane (arch §5, §15).

    On startup (`startup_reconcile`), it:
    1. Runs `RestartReconciler` to repair JSONL mirrors, rebuild stale projections, and reconcile
       incomplete pending effects against the session port.
    2. Determines active (non-terminated) runs from durable projections.
    3. Invokes `HarnessDriverPort.reconcile_trust(active_run_ids=...)` across every registered
       driver so dead-PID, inactive-run, and orphaned trust entries are cleaned up on boot.
    """

    def __init__(
        self,
        *,
        storage: StoragePort | None,
        session_port: SessionPort,
        drivers: Mapping[str, HarnessDriverPort] | None = None,
        plugin_registry: PluginRegistry | None = None,
        clock: Clock | None = None,
        reconcile_on_startup: bool = True,
        dispatch_interaction_proposals: bool = False,
    ) -> None:
        self._storage = storage
        self._session_port = session_port
        self._drivers: dict[str, HarnessDriverPort] = dict(drivers) if drivers is not None else {}
        self._plugin_registry = (
            plugin_registry
            if plugin_registry is not None
            else PluginRegistry(
                (*create_v1_topology_plugins(), *create_builtin_interaction_plugins())
            )
        )
        self._bus = CommandBus(storage=storage, clock=clock)
        self._agent_manager = AgentManager(
            self._bus,
            session_port,
            drivers=self._drivers,
            attach_dispatcher=True,
        )
        self._topology_service = TopologyService(
            self._bus,
            plugin_registry=self._plugin_registry,
        )
        self._router = MessageRouter(self._bus, self._topology_service)
        self._shared_state = SharedStateService(self._bus, self._router)
        self._interaction_engine = InteractionProtocolEngine(
            self._bus,
            self._plugin_registry,
            dispatch_proposals=dispatch_interaction_proposals,
        )
        self._last_startup_report: StartupReconciliationReport | None = None

        if reconcile_on_startup:
            self._last_startup_report = self.startup_reconcile()

    @property
    def bus(self) -> CommandBus:
        return self._bus

    @property
    def agent_manager(self) -> AgentManager:
        return self._agent_manager

    @property
    def topology_service(self) -> TopologyService:
        return self._topology_service

    @property
    def router(self) -> MessageRouter:
        return self._router

    @property
    def shared_state(self) -> SharedStateService:
        return self._shared_state

    @property
    def interaction_engine(self) -> InteractionProtocolEngine:
        return self._interaction_engine

    @property
    def plugin_registry(self) -> PluginRegistry:
        return self._plugin_registry

    @property
    def last_startup_report(self) -> StartupReconciliationReport | None:
        return self._last_startup_report

    def _discover_active_run_ids(self) -> tuple[RunId, ...]:
        if self._storage is None:
            return ()
        active: list[RunId] = []
        for rid in self._storage.list_runs():
            proj = load_projection_set(self._storage, rid)
            if proj is None:
                continue
            if proj.run_state.status not in _INACTIVE_RUN_STATUSES:
                active.append(rid)
        return tuple(active)

    def startup_reconcile(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> StartupReconciliationReport:
        """Reconcile storage logs, pending effects, and all drivers' trust journals on boot."""
        storage_report: ReconciliationReport | None = None
        if self._storage is not None:
            probe = (
                self._session_port if isinstance(self._session_port, ReconciliationProbe) else None
            )
            reconciler = RestartReconciler(
                self._storage,
                probe=probe,
                dispatcher=self._agent_manager.effect_dispatcher,
            )
            storage_report = reconciler.reconcile()

        resolved_active = (
            tuple(active_run_ids) if active_run_ids is not None else self._discover_active_run_ids()
        )
        trust_reports = self._agent_manager.reconcile_trust(active_run_ids=resolved_active)
        report = StartupReconciliationReport(
            storage_report=storage_report,
            active_run_ids=resolved_active,
            trust_reports=trust_reports,
        )
        self._last_startup_report = report
        return report

    def close(self) -> None:
        """Detach runtime subscriptions."""
        self._interaction_engine.close()


__all__ = ["StartupReconciliationReport", "SwarmExecutionDaemon"]
