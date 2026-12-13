"""Composition root: wires concrete adapters and plugins into domain ports."""

from swarmh.core.daemon.learning import LearningConfig, LearningService
from swarmh.core.daemon.runtime import (
    StartupReconciliationReport,
    SwarmDaemon,
    SwarmExecutionDaemon,
)

__all__ = [
    "LearningConfig",
    "LearningService",
    "StartupReconciliationReport",
    "SwarmDaemon",
    "SwarmExecutionDaemon",
]
