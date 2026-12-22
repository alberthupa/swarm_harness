"""Standalone zero-dependency Neon Serverless HTTPS telemetry adapter leaf (M12)."""

from swarmh.adapters.telemetry_neon.adapter import (
    FakeTraceSinkAdapter,
    NeonTraceSinkAdapter,
    NoopTraceSinkAdapter,
    parse_neon_endpoint,
)
from swarmh.adapters.telemetry_neon.schema import (
    NEON_DDL_STATEMENTS,
    NEON_SCHEMA_VERSION,
    UPSERT_EVENT_SQL,
    UPSERT_GENOME_SQL,
    UPSERT_INSTANCE_SQL,
    UPSERT_RUN_SQL,
    UPSERT_VERDICT_SQL,
)

__all__ = [
    "NEON_DDL_STATEMENTS",
    "NEON_SCHEMA_VERSION",
    "UPSERT_EVENT_SQL",
    "UPSERT_GENOME_SQL",
    "UPSERT_INSTANCE_SQL",
    "UPSERT_RUN_SQL",
    "UPSERT_VERDICT_SQL",
    "FakeTraceSinkAdapter",
    "NeonTraceSinkAdapter",
    "NoopTraceSinkAdapter",
    "parse_neon_endpoint",
]
