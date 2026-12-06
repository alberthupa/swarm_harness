"""Run kernel: primitive registry, validation, authority guard, event log, and command bus."""

from swarm_harness.core.kernel.authority import AuthorityGuard, InMemoryAuthorityStateView
from swarm_harness.core.kernel.bus import (
    CommandBus,
    CommandContext,
    CommandHandler,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
    SystemClock,
)
from swarm_harness.core.kernel.eventlog import InMemoryEventLog
from swarm_harness.core.kernel.launch import (
    SessionSpawnEffectDispatcher,
    register_agent_launch_handlers,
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
    ReconnectPayload,
    ReplayEngine,
    ReplayResult,
    replay,
)
from swarm_harness.core.kernel.state import KernelStateStore
from swarm_harness.core.kernel.validation import (
    parse_and_validate_envelope,
    parse_envelope,
    validate_expected_revision,
    validate_params,
)

__all__ = [
    "AuthorityGuard",
    "CommandBus",
    "CommandContext",
    "CommandHandler",
    "EmittedEvent",
    "HandlerOutput",
    "InMemoryAuthorityStateView",
    "InMemoryEventLog",
    "KernelStateStore",
    "PendingEffectSpec",
    "PrimitiveRegistry",
    "ReconnectPayload",
    "ReplayEngine",
    "ReplayResult",
    "RestartReconciler",
    "SessionSpawnEffectDispatcher",
    "SystemClock",
    "apply_event_to_projections",
    "default_primitives_yaml_path",
    "fold_events",
    "initial_projections",
    "load_primitive_registry",
    "load_projection_set",
    "parse_and_validate_envelope",
    "parse_envelope",
    "register_agent_launch_handlers",
    "replay",
    "save_projection_set",
    "validate_expected_revision",
    "validate_params",
]
