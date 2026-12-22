"""Neon Serverless Postgres telemetry DDL and parameterized upsert statements (M12, §4.1)."""

from __future__ import annotations

NEON_SCHEMA_VERSION = 1

NEON_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS swarmh_instances (
        instance_id TEXT PRIMARY KEY,
        host_label TEXT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS swarmh_runs (
        run_id TEXT PRIMARY KEY,
        instance_id TEXT NOT NULL,
        working_dir TEXT,
        repo_fingerprint TEXT,
        task_category TEXT NOT NULL,
        genome_id TEXT,
        environment_fingerprint TEXT,
        outcome TEXT,
        verified BOOLEAN NOT NULL,
        passed BOOLEAN NOT NULL,
        deliverable_score DOUBLE PRECISION,
        total_cost_usd DOUBLE PRECISION NOT NULL,
        total_tokens BIGINT NOT NULL,
        total_tool_calls BIGINT NOT NULL,
        total_wall_ms BIGINT,
        stall_count INTEGER NOT NULL,
        escalation_count INTEGER NOT NULL,
        safety_violations INTEGER NOT NULL,
        trajectory_signature TEXT NOT NULL,
        created_at_ms BIGINT NOT NULL,
        finished_at_ms BIGINT,
        row_json JSONB NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS swarmh_events (
        run_id TEXT NOT NULL,
        seq BIGINT NOT NULL,
        event_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        actor_kind TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        phase_id TEXT,
        cause_id TEXT,
        payload_json JSONB NOT NULL,
        PRIMARY KEY (run_id, seq)
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS swarmh_rsi_genomes (
        genome_id TEXT PRIMARY KEY,
        parent_genome_id TEXT,
        stage TEXT NOT NULL,
        environment_fingerprint TEXT,
        spec_json JSONB NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS swarmh_rsi_verdicts (
        verdict_id TEXT PRIMARY KEY,
        genome_id TEXT NOT NULL,
        incumbent_genome_id TEXT,
        tier TEXT NOT NULL,
        accepted BOOLEAN NOT NULL,
        rejection_reason TEXT,
        pareto_json JSONB NOT NULL,
        created_at_ms BIGINT NOT NULL
    )
    """.strip(),
)

UPSERT_INSTANCE_SQL = """
INSERT INTO swarmh_instances (instance_id, host_label, updated_at_ms)
VALUES ($1, $2, $3)
ON CONFLICT (instance_id) DO UPDATE SET
    host_label = EXCLUDED.host_label,
    updated_at_ms = EXCLUDED.updated_at_ms
""".strip()

UPSERT_RUN_SQL = """
INSERT INTO swarmh_runs (
    run_id, instance_id, working_dir, repo_fingerprint, task_category,
    genome_id, environment_fingerprint, outcome, verified, passed,
    deliverable_score, total_cost_usd, total_tokens, total_tool_calls,
    total_wall_ms, stall_count, escalation_count, safety_violations,
    trajectory_signature, created_at_ms, finished_at_ms, row_json
) VALUES (
    $1, $2, $3, $4, $5,
    $6, $7, $8, $9, $10,
    $11, $12, $13, $14,
    $15, $16, $17, $18,
    $19, $20, $21, $22::jsonb
)
ON CONFLICT (run_id) DO UPDATE SET
    instance_id = EXCLUDED.instance_id,
    working_dir = EXCLUDED.working_dir,
    repo_fingerprint = EXCLUDED.repo_fingerprint,
    task_category = EXCLUDED.task_category,
    genome_id = EXCLUDED.genome_id,
    environment_fingerprint = EXCLUDED.environment_fingerprint,
    outcome = EXCLUDED.outcome,
    verified = EXCLUDED.verified,
    passed = EXCLUDED.passed,
    deliverable_score = EXCLUDED.deliverable_score,
    total_cost_usd = EXCLUDED.total_cost_usd,
    total_tokens = EXCLUDED.total_tokens,
    total_tool_calls = EXCLUDED.total_tool_calls,
    total_wall_ms = EXCLUDED.total_wall_ms,
    stall_count = EXCLUDED.stall_count,
    escalation_count = EXCLUDED.escalation_count,
    safety_violations = EXCLUDED.safety_violations,
    trajectory_signature = EXCLUDED.trajectory_signature,
    created_at_ms = EXCLUDED.created_at_ms,
    finished_at_ms = EXCLUDED.finished_at_ms,
    row_json = EXCLUDED.row_json
""".strip()

UPSERT_EVENT_SQL = """
INSERT INTO swarmh_events (
    run_id, seq, event_id, event_type, timestamp,
    actor_kind, actor_id, phase_id, cause_id, payload_json
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
ON CONFLICT (run_id, seq) DO NOTHING
""".strip()

UPSERT_GENOME_SQL = """
INSERT INTO swarmh_rsi_genomes (
    genome_id, parent_genome_id, stage, environment_fingerprint, spec_json, updated_at_ms
) VALUES ($1, $2, $3, $4, $5::jsonb, $6)
ON CONFLICT (genome_id) DO UPDATE SET
    parent_genome_id = EXCLUDED.parent_genome_id,
    stage = EXCLUDED.stage,
    environment_fingerprint = EXCLUDED.environment_fingerprint,
    spec_json = EXCLUDED.spec_json,
    updated_at_ms = EXCLUDED.updated_at_ms
""".strip()

UPSERT_VERDICT_SQL = """
INSERT INTO swarmh_rsi_verdicts (
    verdict_id, genome_id, incumbent_genome_id, tier,
    accepted, rejection_reason, pareto_json, created_at_ms
) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
ON CONFLICT (verdict_id) DO UPDATE SET
    genome_id = EXCLUDED.genome_id,
    incumbent_genome_id = EXCLUDED.incumbent_genome_id,
    tier = EXCLUDED.tier,
    accepted = EXCLUDED.accepted,
    rejection_reason = EXCLUDED.rejection_reason,
    pareto_json = EXCLUDED.pareto_json,
    created_at_ms = EXCLUDED.created_at_ms
""".strip()

__all__ = [
    "NEON_DDL_STATEMENTS",
    "NEON_SCHEMA_VERSION",
    "UPSERT_EVENT_SQL",
    "UPSERT_GENOME_SQL",
    "UPSERT_INSTANCE_SQL",
    "UPSERT_RUN_SQL",
    "UPSERT_VERDICT_SQL",
]
