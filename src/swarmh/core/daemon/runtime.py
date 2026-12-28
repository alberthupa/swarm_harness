"""Composition root wiring kernel, all three planes, plugins, adapters, and reconciliation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.daemon.learning import LearningConfig, LearningService
from swarmh.core.daemon.recovery import RunRecovery, RunRecoveryReport
from swarmh.core.domain import (
    AgentSurface,
    Clock,
    EffectDispatcher,
    EvaluatorPort,
    Event,
    GenomeStorePort,
    HarnessDriverPort,
    HealthCheckerPort,
    LedgerPort,
    ReconciliationProbe,
    ReconciliationReport,
    RunId,
    SessionPort,
    StalenessThresholds,
    StoragePort,
    TrustReconciliationReport,
    WorkspacePort,
)
from swarmh.core.kernel import (
    ApprovalGate,
    BudgetReserve,
    CommandBus,
    CompositeEffectDispatcher,
    KernelScheduler,
    PluginRegistry,
    ReportPersistEffectDispatcher,
    ResourceGovernor,
    RestartReconciler,
    load_projection_set,
)
from swarmh.core.planes.control import (
    ControlPolicyEngine,
    DecisionEngine,
    ForkService,
    LifecycleManager,
    ObjectiveManager,
)
from swarmh.core.planes.evaluation import (
    DiagnosticEngine,
    EvaluationCoordinator,
    EvaluationGateway,
)
from swarmh.core.planes.execution import (
    DEFAULT_HEALTH_CACHE_TTL_SECONDS,
    AgentManager,
    HealthMonitor,
    InteractionProtocolEngine,
    LimitWatcher,
    MessageRouter,
    SharedStateService,
    StalenessMonitor,
    TopologyService,
    WorkspaceManager,
)
from swarmh.plugins.decision import create_all_decision_plugins
from swarmh.plugins.diagnostic import create_builtin_diagnostic_plugins
from swarmh.plugins.interaction import create_builtin_interaction_plugins
from swarmh.plugins.policy import create_builtin_policy_plugins
from swarmh.plugins.topology import create_all_topology_plugins

_INACTIVE_RUN_STATUSES: frozenset[str] = frozenset({"terminated", "completed"})


@dataclass(frozen=True, slots=True)
class StartupReconciliationReport:
    """Combined storage/effect + harness trust-journal reconciliation report on daemon boot."""

    storage_report: ReconciliationReport | None
    active_run_ids: tuple[RunId, ...] = ()
    trust_reports: Mapping[str, TrustReconciliationReport] = field(
        default_factory=lambda: MappingProxyType({})
    )
    recovered_runs: Mapping[RunId, RunRecoveryReport] = field(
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
    """Composition root wiring ports, plugins, CommandBus, and the Execution plane (M4-T6).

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
                (*create_all_topology_plugins(), *create_builtin_interaction_plugins())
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


class SwarmDaemon:
    """Full three-plane composition root wiring kernel, Execution, Control, and Evaluation (M5-T7).

    Planes remain strictly isolated from each other; they coordinate exclusively through
    `CommandBus`, `KernelScheduler`, and rebuildable `RunProjectionSet` snapshots.
    """

    def __init__(
        self,
        *,
        storage: StoragePort | None,
        session_port: SessionPort,
        drivers: Mapping[str, HarnessDriverPort] | None = None,
        evaluators: Mapping[str, EvaluatorPort] | None = None,
        default_evaluator_id: str | None = None,
        plugin_registry: PluginRegistry | None = None,
        clock: Clock | None = None,
        reconcile_on_startup: bool = True,
        auto_apply_approved_config: bool = True,
        auto_activate_policy: bool = True,
        auto_execute_evaluations: bool = True,
        async_evaluations: bool = True,
        max_checkpoints_per_run: int = 50,
        min_checkpoint_interval_seconds: float = 0.0,
        policy_cooldown_seqs: int = 0,
        health_checkers: Mapping[str, HealthCheckerPort] | None = None,
        require_preflight: bool | None = None,
        health_cache_ttl_seconds: float = DEFAULT_HEALTH_CACHE_TTL_SECONDS,
        staleness: StalenessThresholds | None = None,
        monitor_staleness: bool = True,
        budget_reserve: BudgetReserve | None = None,
        recover_runs: bool = True,
        abandon_orphaned_runs: bool = False,
        workspace: WorkspacePort | None = None,
        bundle_archiver: Callable[[RunId, str, Sequence[Event], Mapping[str, Any]], Any]
        | None = None,
        bundle_resolver: Callable[[RunId, str], str] | None = None,
        diagnostic_configs: Mapping[str, Mapping[str, Any]] | None = None,
        ledger: LedgerPort | None = None,
        genome_store: GenomeStorePort | None = None,
        learning_config: LearningConfig | None = None,
        spawn_env_provider: Callable[[RunId, str], Mapping[str, str]] | None = None,
        on_session_spawned: Callable[[RunId, str, str], None] | None = None,
        surface_provider: Callable[[RunId, str, Mapping[str, Any]], AgentSurface | None]
        | None = None,
    ) -> None:
        self._storage = storage
        self._genome_store = genome_store
        self._bundle_resolver = bundle_resolver
        # Preflight is on when the daemon is given health checkers, unless explicitly set.
        self._preflight = (
            bool(health_checkers) if require_preflight is None else bool(require_preflight)
        )
        self._session_port = session_port
        self._drivers: dict[str, HarnessDriverPort] = dict(drivers) if drivers is not None else {}
        self._plugin_registry = (
            plugin_registry
            if plugin_registry is not None
            else PluginRegistry(
                (
                    *create_all_topology_plugins(),
                    *create_builtin_interaction_plugins(),
                    *create_all_decision_plugins(),
                    *create_builtin_diagnostic_plugins(),
                    *create_builtin_policy_plugins(),
                )
            )
        )

        # 1. Run kernel: CommandBus (+ resource governor) + KernelScheduler + composed
        #    post-commit EffectDispatcher.
        self._governor = ResourceGovernor(budget_reserve)
        self._bus = CommandBus(storage=storage, clock=clock, budget_hook=self._governor)
        self._governor.bind(self._bus.state_store.projections)
        self._scheduler = KernelScheduler(self._bus, auto_phase_transitions=True)
        self._limit_watcher = LimitWatcher(self._bus, self._scheduler)
        # Approval gates (M8-T5): supervised auto-approve timers + resume of granted approvals.
        self._approval_gate = ApprovalGate(self._bus, self._scheduler)

        # 2. Execution plane.
        self._agent_manager = AgentManager(
            self._bus,
            session_port,
            drivers=self._drivers,
            attach_dispatcher=False,
            require_preflight=self._preflight,
            spawn_env_provider=spawn_env_provider,
            on_session_spawned=on_session_spawned,
            surface_provider=surface_provider,
        )
        self._health_monitor = HealthMonitor(
            self._bus,
            checkers=health_checkers,
            scheduler=self._scheduler,
            cache_ttl_seconds=health_cache_ttl_seconds,
        )
        # On by default (M6 checker finding 1): exit/lost detection must not depend on the
        # caller remembering to pass thresholds. `monitor_staleness=False` opts out.
        self._staleness_monitor = (
            StalenessMonitor(self._bus, self._scheduler, thresholds=staleness)
            if monitor_staleness
            else None
        )
        self._report_dispatcher = ReportPersistEffectDispatcher(storage)
        # Run git forest (M7): tree.* / workspace.* primitives, view rebinds, cwd respawn.
        self._workspace_manager = (
            WorkspaceManager(
                self._bus,
                workspace,
                scheduler=self._scheduler,
                respawn_planner=self._agent_manager.plan_respawn,
                bundle_archiver=bundle_archiver,
            )
            if workspace is not None
            else None
        )
        # 4. Evaluation plane (create coordinator before wiring CompositeEffectDispatcher).
        self._evaluation_coordinator = EvaluationCoordinator(
            evaluator_lookup=lambda eid: self._evaluation_gateway.get_evaluator(eid),
            async_mode=async_evaluations,
        )
        dispatchers: list[EffectDispatcher] = []
        if self._workspace_manager is not None:
            dispatchers.append(self._workspace_manager.effect_dispatcher)
        dispatchers += [
            self._agent_manager.effect_dispatcher,
            self._evaluation_coordinator,
            self._report_dispatcher,
        ]
        self._bus.set_effect_dispatcher(CompositeEffectDispatcher(dispatchers))
        self._topology_service = TopologyService(
            self._bus,
            plugin_registry=self._plugin_registry,
        )
        self._router = MessageRouter(self._bus, self._topology_service)
        self._shared_state = SharedStateService(self._bus, self._router)
        self._interaction_engine = InteractionProtocolEngine(
            self._bus,
            self._plugin_registry,
            scheduler=self._scheduler,
            dispatch_proposals=False,
        )

        # 3. Control plane.
        # Learning (M10): post-run ledger ingest + distill; intake advisor for the control plane.
        self._learning = (
            LearningService(self._bus, ledger, config=learning_config, event_source=storage)
            if ledger is not None
            else None
        )
        self._objective_manager = ObjectiveManager(
            self._bus,
            scheduler=self._scheduler,
            auto_apply_approved_config=auto_apply_approved_config,
            preflight=self._preflight,
            advisor=self._learning.retriever if self._learning is not None else None,
        )
        self._decision_engine = DecisionEngine(
            self._bus,
            self._plugin_registry,
            scheduler=self._scheduler,
        )
        self._lifecycle_manager = LifecycleManager(
            self._bus,
            scheduler=self._scheduler,
            respawn_planner=self._agent_manager.plan_respawn,
        )
        self._policy_engine = ControlPolicyEngine(
            self._bus,
            self._plugin_registry,
            scheduler=self._scheduler,
            cooldown_seqs=policy_cooldown_seqs,
            auto_activate_from_config=auto_activate_policy,
        )
        # Counterfactual forks + decision sub-runs (M9-T3/T5, ADR 0018). The composition root
        # bridges the planes: forest restore (execution) and plugin re-activation.
        self._fork_service = ForkService(
            self._bus,
            scheduler=self._scheduler,
            restore_workspace=self._restore_fork_forest if workspace is not None else None,
            restore_runtime=self._restore_fork_runtime,
        )

        # 4. Evaluation plane.
        self._evaluation_gateway = EvaluationGateway(
            self._bus,
            evaluators=evaluators,
            default_evaluator_id=default_evaluator_id,
            scheduler=self._scheduler,
            auto_execute=auto_execute_evaluations,
            coordinator=self._evaluation_coordinator,
            storage=storage,
            max_checkpoints_per_run=max_checkpoints_per_run,
            min_checkpoint_interval_seconds=min_checkpoint_interval_seconds,
        )
        # Out-of-band process diagnostics on the trace (M9-T4, arch §12.3).
        self._diagnostics = DiagnosticEngine(
            self._bus,
            self._plugin_registry,
            scheduler=self._scheduler,
            configs=diagnostic_configs,
        )

        # 5. Crash recovery of in-memory runtime state (M6-T5, ADR 0013).
        self._recover_runs = recover_runs
        self._recovery: RunRecovery | None = (
            RunRecovery(
                bus=self._bus,
                scheduler=self._scheduler,
                storage=storage,
                agent_manager=self._agent_manager,
                interaction_engine=self._interaction_engine,
                decision_engine=self._decision_engine,
                policy_engine=self._policy_engine,
                objective_manager=self._objective_manager,
                health_monitor=self._health_monitor,
                limit_watcher=self._limit_watcher,
                staleness_monitor=self._staleness_monitor,
                workspace_manager=self._workspace_manager,
                approval_gate=self._approval_gate,
                evaluation_gateway=self._evaluation_gateway,
                abandon_orphaned=abandon_orphaned_runs,
            )
            if storage is not None
            else None
        )

        self._last_startup_report: StartupReconciliationReport | None = None
        if reconcile_on_startup:
            self._last_startup_report = self.startup_reconcile()

    @property
    def bus(self) -> CommandBus:
        return self._bus

    @property
    def scheduler(self) -> KernelScheduler:
        return self._scheduler

    @property
    def plugin_registry(self) -> PluginRegistry:
        return self._plugin_registry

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
    def objective_manager(self) -> ObjectiveManager:
        return self._objective_manager

    @property
    def decision_engine(self) -> DecisionEngine:
        return self._decision_engine

    @property
    def lifecycle_manager(self) -> LifecycleManager:
        return self._lifecycle_manager

    @property
    def policy_engine(self) -> ControlPolicyEngine:
        return self._policy_engine

    @property
    def health_monitor(self) -> HealthMonitor:
        return self._health_monitor

    @property
    def approval_gate(self) -> ApprovalGate:
        return self._approval_gate

    @property
    def governor(self) -> ResourceGovernor:
        return self._governor

    @property
    def limit_watcher(self) -> LimitWatcher:
        return self._limit_watcher

    @property
    def staleness_monitor(self) -> StalenessMonitor | None:
        return self._staleness_monitor

    @property
    def preflight_enabled(self) -> bool:
        return self._preflight

    @property
    def workspace_manager(self) -> WorkspaceManager | None:
        return self._workspace_manager

    @property
    def evaluation_gateway(self) -> EvaluationGateway:
        return self._evaluation_gateway

    @property
    def evaluation_coordinator(self) -> EvaluationCoordinator:
        return self._evaluation_coordinator

    @property
    def learning(self) -> LearningService | None:
        return self._learning

    @property
    def fork_service(self) -> ForkService:
        return self._fork_service

    @property
    def genome_store(self) -> GenomeStorePort | None:
        return self._genome_store

    def load_genome_plugins(self, genome_id: str) -> tuple[str, ...]:
        """Load certified Option-B plugins for `genome_id` into `PluginRegistry` (idempotent)."""
        if self._genome_store is None:
            msg = "no genome_store configured on SwarmDaemon"
            raise ValueError(msg)
        registered: list[str] = []
        for plugin in self._genome_store.load_certified_plugins(genome_id):
            if self._plugin_registry.get(plugin.kind, plugin.id) is None:
                self._plugin_registry.register(plugin)
            registered.append(f"{plugin.kind.value}:{plugin.id}")
        return tuple(registered)

    @property
    def diagnostics(self) -> DiagnosticEngine:
        return self._diagnostics

    def _restore_fork_forest(
        self, parent: RunId, child: RunId, at_seq: int, bundle_path: str
    ) -> list[dict[str, Any]]:
        assert self._workspace_manager is not None
        effective_bundle = (
            self._bundle_resolver(parent, bundle_path)
            if self._bundle_resolver is not None
            else bundle_path
        )
        trees = self._workspace_manager.restore_forest(
            parent, at_seq=at_seq, bundle_path=effective_bundle, target_run_id=child
        )
        return [t.to_dict() for t in trees]

    def _restore_fork_runtime(self, child: RunId) -> None:
        """Re-activate a freshly seeded fork's plugins from its copied log (as after a crash)."""
        self._interaction_engine.restore(child)
        self._decision_engine.restore(child)
        self._policy_engine.restore(child)
        self._diagnostics.restore(child)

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
        recovered: dict[RunId, RunRecoveryReport] = {}
        if self._storage is not None:
            # Rebind surviving sessions by label before pending effects are re-dispatched, so a
            # reconciled send/stop reaches the right session (M6-T5, ADR 0013).
            candidates = (
                tuple(active_run_ids)
                if active_run_ids is not None
                else self._discover_active_run_ids()
            )
            if self._recovery is not None and self._recover_runs:
                self._recovery.rebind_sessions(candidates)
            probe = (
                self._session_port if isinstance(self._session_port, ReconciliationProbe) else None
            )
            reconciler = RestartReconciler(
                self._storage,
                probe=probe,
                dispatcher=self._bus.effect_dispatcher,
            )
            storage_report = reconciler.reconcile()

        resolved_active = (
            tuple(active_run_ids) if active_run_ids is not None else self._discover_active_run_ids()
        )
        trust_reports = self._agent_manager.reconcile_trust(active_run_ids=resolved_active)
        if self._storage is not None and self._recovery is not None and self._recover_runs:
            for rid in resolved_active:
                if self._storage.last_seq(rid) > 0:
                    self._diagnostics.restore(rid)
                    recovered[rid] = self._recovery.recover(rid)
            # Finish forks a crash interrupted between `run.forked` and the child's seed.
            self._fork_service.reconcile(tuple(self._storage.list_runs()))
        report = StartupReconciliationReport(
            storage_report=storage_report,
            active_run_ids=resolved_active,
            trust_reports=trust_reports,
            recovered_runs=recovered,
        )
        self._last_startup_report = report
        return report

    def close(self) -> None:
        """Detach all runtime subscriptions cleanly."""
        if self._learning is not None:
            self._learning.close()
        self._evaluation_gateway.close()
        self._diagnostics.close()
        self._fork_service.close()
        self._policy_engine.close()
        self._lifecycle_manager.close()
        self._decision_engine.close()
        self._objective_manager.close()
        self._interaction_engine.close()
        self._health_monitor.close()
        if self._staleness_monitor is not None:
            self._staleness_monitor.close()
        self._limit_watcher.close()
        self._approval_gate.close()
        if self._workspace_manager is not None:
            self._workspace_manager.close()
        self._scheduler.close()


__all__ = ["StartupReconciliationReport", "SwarmDaemon", "SwarmExecutionDaemon"]
