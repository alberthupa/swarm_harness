"""Run kernel: primitive registry, validation, authority guard, event log, and command bus."""

from swarm_harness.core.kernel.authority import AuthorityGuard, InMemoryAuthorityStateView
from swarm_harness.core.kernel.bus import (
    CommandBus,
    CommandContext,
    CommandHandler,
    EmittedEvent,
    HandlerOutput,
    SystemClock,
)
from swarm_harness.core.kernel.eventlog import InMemoryEventLog
from swarm_harness.core.kernel.registry import (
    PrimitiveRegistry,
    default_primitives_yaml_path,
    load_primitive_registry,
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
    "PrimitiveRegistry",
    "SystemClock",
    "default_primitives_yaml_path",
    "load_primitive_registry",
    "parse_and_validate_envelope",
    "parse_envelope",
    "validate_expected_revision",
    "validate_params",
]
