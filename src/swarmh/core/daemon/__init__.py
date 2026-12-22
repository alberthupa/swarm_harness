"""Composition root: wires concrete adapters and plugins into domain ports."""

from swarmh.core.daemon.learning import LearningConfig, LearningService
from swarmh.core.daemon.runtime import (
    StartupReconciliationReport,
    SwarmDaemon,
    SwarmExecutionDaemon,
)
from swarmh.core.daemon.telemetry import TelemetrySyncService, parse_neon_sync_flag

__all__ = [
    "LearningConfig",
    "LearningService",
    "StartupReconciliationReport",
    "SwarmDaemon",
    "SwarmExecutionDaemon",
    "TelemetrySyncService",
    "parse_neon_sync_flag",
]
