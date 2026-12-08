"""Run kernel: primitive registry, validation, authority guard, event log, and command bus."""

from swarm_harness.core.kernel.approvals import (
    APPROVAL_GATE_PRINCIPAL,
    APPROVAL_TIMEOUT_KIND,
    ApprovalGate,
    approval_timer_id,
)
from swarm_harness.core.kernel.authority import AuthorityGuard, InMemoryAuthorityStateView
from swarm_harness.core.kernel.bus import (
    ALLOWED_PLUGIN_EMIT_EVENTS,
    CommandBus,
    CommandContext,
    CommandHandler,
    EmittedEvent,
    EventSubscriber,
    HandlerOutput,
    PendingEffectSpec,
    SystemClock,
)
from swarm_harness.core.kernel.eventlog import InMemoryEventLog
from swarm_harness.core.kernel.governor import (
    PROVIDER_DISPATCH_PRIMITIVES,
    BudgetReserve,
    ResourceGovernor,
)
from swarm_harness.core.kernel.ids import (
    approved_command_ids,
    fork_command_ids,
    internal_command_ids,
)
from swarm_harness.core.kernel.launch import (
    CompositeEffectDispatcher,
    ReportPersistEffectDispatcher,
    SessionSpawnEffectDispatcher,
    build_launch_request,
    deserialize_spawn_spec,
    register_agent_launch_handlers,
    serialize_spawn_spec,
)
from swarm_harness.core.kernel.plugins import (
    PluginRegistry,
    ReadOnlyPluginContext,
    validate_plugin_effects,
)
from swarm_harness.core.kernel.projections import (
    apply_event_to_projections,
    fold_events,
    initial_projections,
    load_projection_set,
    save_projection_set,
)
from swarm_harness.core.kernel.reconciliation import RestartReconciler
from swarm_harness.core.kernel.registry import (
    PrimitiveRegistry,
    default_primitives_yaml_path,
    load_primitive_registry,
)
from swarm_harness.core.kernel.replay import (
    TIMELINE_LANDMARKS,
    ReconnectPayload,
    ReplayEngine,
    ReplayResult,
    ReplayScrubber,
    ScrubFrame,
    replay,
)
from swarm_harness.core.kernel.scheduler import (
    KernelScheduler,
    ManualClock,
    ScheduledTimer,
    SchedulerListener,
)
from swarm_harness.core.kernel.state import KernelStateStore
from swarm_harness.core.kernel.validation import (
    parse_and_validate_envelope,
    parse_envelope,
    validate_expected_revision,
    validate_params,
)

__all__ = [
    "ALLOWED_PLUGIN_EMIT_EVENTS",
    "APPROVAL_GATE_PRINCIPAL",
    "APPROVAL_TIMEOUT_KIND",
    "PROVIDER_DISPATCH_PRIMITIVES",
    "TIMELINE_LANDMARKS",
    "ApprovalGate",
    "AuthorityGuard",
    "BudgetReserve",
    "CommandBus",
    "CommandContext",
    "CommandHandler",
    "CompositeEffectDispatcher",
    "EmittedEvent",
    "EventSubscriber",
    "HandlerOutput",
    "InMemoryAuthorityStateView",
    "InMemoryEventLog",
    "KernelScheduler",
    "KernelStateStore",
    "ManualClock",
    "PendingEffectSpec",
    "PluginRegistry",
    "PrimitiveRegistry",
    "ReadOnlyPluginContext",
    "ReconnectPayload",
    "ReplayEngine",
    "ReplayResult",
    "ReplayScrubber",
    "ReportPersistEffectDispatcher",
    "ResourceGovernor",
    "RestartReconciler",
    "ScheduledTimer",
    "SchedulerListener",
    "ScrubFrame",
    "SessionSpawnEffectDispatcher",
    "SystemClock",
    "apply_event_to_projections",
    "approval_timer_id",
    "approved_command_ids",
    "build_launch_request",
    "default_primitives_yaml_path",
    "deserialize_spawn_spec",
    "fold_events",
    "fork_command_ids",
    "initial_projections",
    "internal_command_ids",
    "load_primitive_registry",
    "load_projection_set",
    "parse_and_validate_envelope",
    "parse_envelope",
    "register_agent_launch_handlers",
    "replay",
    "save_projection_set",
    "serialize_spawn_spec",
    "validate_expected_revision",
    "validate_params",
    "validate_plugin_effects",
]
