"""M12 unit tests: Ledger v1 -> v2 migration, XDG path resolution, 5D folding & versions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.storage_memory import InMemoryLedgerAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter
from swarmh.adapters.user_config import (
    DotEnvUserEnvAdapter,
    InMemoryUserConfigAdapter,
    InMemoryUserEnvAdapter,
    JsonUserConfigAdapter,
)
from swarmh.core.domain import (
    LEDGER_SCHEMA_VERSION,
    LEDGER_TABLES,
    Actor,
    ActorKind,
    AdoptionRow,
    CompetenceRow,
    Distillation,
    EnvironmentFingerprint,
    EvaluationRow,
    Event,
    EventId,
    LessonRow,
    NeonConfig,
    PairingRow,
    PhaseId,
    PhaseRow,
    PriorRow,
    PromotionRow,
    RunId,
    RunLedgerEntry,
    RunRow,
    UserConfig,
    compute_environment_fingerprint,
    major_minor_version,
    parse_dotenv,
    parse_version_output,
)
from swarmh.core.learning import extract_run_entry
from swarmh.sdk.paths import (
    SwarmPaths,
    resolve_config_home,
    resolve_learning_home,
    resolve_state_dir,
    resolve_user_config_path,
    resolve_user_env_path,
)

GOLDEN_V1 = Path(__file__).resolve().parents[1] / "contract" / "golden" / "ledger_schema_v1.json"
_SQL_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL"}


def _build_v1_database(path: Path) -> None:
    """Create a real SQLite ledger database strictly matching golden `ledger_schema_v1.json`."""
    schema = json.loads(GOLDEN_V1.read_text(encoding="utf-8"))
    assert schema["schema_version"] == 1
    conn = sqlite3.connect(str(path))
    try:
        for table, spec in schema["tables"].items():
            cols = [
                f"  {c['name']} {_SQL_TYPES[c['type']]}{'' if c['nullable'] else ' NOT NULL'}"
                for c in spec["columns"]
            ]
            cols.append(f"  PRIMARY KEY ({', '.join(spec['primary_key'])})")
            conn.execute(f"CREATE TABLE {table} (\n" + ",\n".join(cols) + "\n);")

        conn.execute(
            """
            INSERT INTO runs VALUES (
                'r_v1', NULL, 1000, 2500, 'bugfix', 'sha123', 'Fix crash', 'Hardened fix',
                'rule_table', 'accepted', 'c1', 0.9, 1, 1, 1500, 300, 0.05, 1,
                'isolated/independent_exploration/truth_wins', 7, 'abc123', 14
            )
            """
        )
        conn.execute(
            """
            INSERT INTO agent_pairings VALUES (
                'r_v1:ada:1', 'r_v1', 'ada', 'codex', '0.179.0', 'openai', 'gpt-6.2-sol',
                'high', 'auto_workspace', '{}', 3, 300, 0.05, 1, 1
            )
            """
        )
        conn.execute(
            """
            INSERT INTO phase_trajectories VALUES (
                'r_v1', 1, 'phase_1', 2, 13, 'isolated', 'independent_exploration',
                'truth_wins', 'start', 'intake', NULL, 0.9, 0.9, 1.0, 0.05, 1200, '["e1"]'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO evaluations VALUES (
                'e1', 'r_v1', 9, 1, 'artifact', 'eval:deterministic', 0.9, '{}'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO rsi_priors VALUES (
                'prior:abc', 'bugfix', 'start', 'isolated/independent_exploration/truth_wins',
                3, 0.85, 0.05, 0.1, 17.0, '["r_v1"]', 1
            )
            """
        )
        conn.execute(
            """
            INSERT INTO rsi_lessons VALUES (
                'lesson:abc', 'r_v1', 'bugfix', 'bugfix:start->iso', 'verified lesson',
                '{}', 4, 0.2, 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO competence VALUES (
                'bugfix', 'codex', 'gpt-6.2-sol', 3, 4, 3, 2, 0.85, 900, 0.15, 0.6666666667
            )
            """
        )
        conn.execute(
            """
            INSERT INTO rsi_adoptions VALUES (
                'r_v1:prior:prior:abc', 'r_v1', 'prior', 'prior:abc', 'proposal', 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO rsi_promotions VALUES (
                'b1:prior:prior:abc', 'b1', 'prior', 'prior:abc', 'pass_rate', 0.4, 0.9, 0.5
            )
            """
        )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.unit
def test_v1_to_v2_migration_is_lossless_and_matches_in_memory_adapter(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1_ledger.db"
    _build_v1_database(db_path)

    migrated = SqliteLedgerAdapter(db_path)
    try:
        # PRAGMA user_version bumped to 2 and all 14 v2 tables exist with exact schema.
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == LEDGER_SCHEMA_VERSION == 2
            for table, cols in LEDGER_TABLES.items():
                info = conn.execute(f"PRAGMA table_info({table})").fetchall()
                assert [(r[1], r[2].lower(), not r[3]) for r in info] == [
                    (c.name, c.type, c.nullable) for c in cols
                ], table
        finally:
            conn.close()

        # Construct the exact expected state in InMemoryLedgerAdapter and assert 100% parity.
        expected = InMemoryLedgerAdapter()
        expected.upsert_run(
            RunLedgerEntry(
                run=RunRow(
                    run_id="r_v1",
                    parent_run_id=None,
                    created_at_ms=1000,
                    finished_at_ms=2500,
                    task_category="bugfix",
                    repo_fingerprint="sha123",
                    raw_aim="Fix crash",
                    hardened_charter="Hardened fix",
                    control_model="rule_table",
                    outcome="accepted",
                    selected_candidate_id="c1",
                    final_best_score=0.9,
                    constraints_ok=True,
                    verified=True,
                    total_wall_ms=1500,
                    total_tokens=300,
                    total_cost_usd=0.05,
                    phase_count=1,
                    trajectory_signature="isolated/independent_exploration/truth_wins",
                    seed=7,
                    base_commit="abc123",
                    last_seq=14,
                    working_dir=None,
                    genome_id=None,
                    environment_fingerprint=None,
                    total_tool_calls=0,
                    stall_count=0,
                    escalation_count=0,
                    protected_path_violations=0,
                    authority_breaches=0,
                    budget_breaches=0,
                ),
                pairings=(
                    PairingRow(
                        pairing_id="r_v1:ada:1",
                        run_id="r_v1",
                        agent_name="ada",
                        harness_id="codex",
                        harness_version="0.179.0",
                        provider="openai",
                        model_id="gpt-6.2-sol",
                        effort_tier="high",
                        permission_profile="auto_workspace",
                        harness_specific="{}",
                        turns_completed=3,
                        tokens_used=300,
                        cost_usd=0.05,
                        candidates_submitted=1,
                        contributed_to_winner=True,
                        role=None,
                        tool_calls=0,
                    ),
                ),
                phases=(
                    PhaseRow(
                        run_id="r_v1",
                        phase_index=1,
                        phase_id="phase_1",
                        start_seq=2,
                        end_seq=13,
                        topology="isolated",
                        interaction_protocol="independent_exploration",
                        decision_protocol="truth_wins",
                        context_condition="start",
                        entry_trigger="intake",
                        score_before=None,
                        score_after=0.9,
                        score_delta=0.9,
                        diversity_after=1.0,
                        cost_delta_usd=0.05,
                        wall_delta_ms=1200,
                        verified_eval_ids='["e1"]',
                    ),
                ),
                evaluations=(
                    EvaluationRow("e1", "r_v1", 9, 1, "artifact", "eval:deterministic", 0.9, "{}"),
                ),
                adoptions=(
                    AdoptionRow(
                        "r_v1:prior:prior:abc", "r_v1", "prior", "prior:abc", "proposal", False
                    ),
                ),
            )
        )
        expected.record_promotion(
            PromotionRow(
                "b1:prior:prior:abc", "b1", "prior", "prior:abc", "pass_rate", 0.4, 0.9, 0.5
            )
        )
        expected.replace_distillation(
            Distillation(
                task_category="bugfix",
                priors=(
                    PriorRow(
                        "prior:abc",
                        "bugfix",
                        "start",
                        "isolated/independent_exploration/truth_wins",
                        3,
                        0.85,
                        0.05,
                        0.1,
                        17.0,
                        '["r_v1"]',
                        True,
                    ),
                ),
                lessons=(
                    LessonRow(
                        "lesson:abc",
                        "r_v1",
                        "bugfix",
                        "bugfix:start->iso",
                        "verified lesson",
                        "{}",
                        0,
                        0.2,
                        False,
                    ),
                ),
                competence=(
                    CompetenceRow(
                        "bugfix",
                        "codex",
                        "gpt-6.2-sol",
                        "default",
                        3,
                        4,
                        3,
                        2,
                        0.85,
                        900,
                        0.15,
                        0.6666666667,
                    ),
                ),
            )
        )
        expected.record_retrieval(["lesson:abc"] * 4)

        for table in LEDGER_TABLES:
            assert [dict(r) for r in migrated.table_rows(table)] == [
                dict(r) for r in expected.table_rows(table)
            ], f"Mismatch on table {table}"
    finally:
        migrated.close()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_output", "expected"),
    [
        (
            "WARNING: proceeding, even though we could not create PATH aliases\ncodex-cli 0.179.0",
            "0.179.0",
        ),
        ("2.1.339 (Claude Code)", "2.1.339"),
        ("1.6.2\n", "1.6.2"),
        ("opencode v1.19.6-rc1", "1.19.6-rc1"),
        ("0.87.1", "0.87.1"),
        ("", "unknown"),
        ("   \n  ", "unknown"),
    ],
)
def test_parse_version_output_and_environment_fingerprint(raw_output: str, expected: str) -> None:
    assert parse_version_output(raw_output) == expected
    assert major_minor_version("1.6.2") == "1.6"
    assert major_minor_version("v0.179.0-beta.1") == "0.179"
    assert major_minor_version("unknown") == "unknown"

    # Patch bumps preserve major.minor fingerprint; minor bump changes it.
    fp_a = compute_environment_fingerprint([("agy", "1.6.2", "neon"), ("codex", "0.179.0", "sol")])
    fp_patch = compute_environment_fingerprint(
        [("codex", "0.179.5", "sol"), ("agy", "1.6.9", "neon")]
    )
    fp_minor = compute_environment_fingerprint(
        [("agy", "1.7.0", "neon"), ("codex", "0.179.0", "sol")]
    )
    assert fp_a is not None and fp_a.startswith("env:")
    assert fp_a == fp_patch
    assert fp_a != fp_minor
    assert compute_environment_fingerprint([]) is None
    env_obj = EnvironmentFingerprint(harnesses={"agy": "1.6.2"}, models=("neon",))
    assert EnvironmentFingerprint.from_dict(env_obj.to_dict()).digest() == env_obj.digest()


@pytest.mark.unit
def test_xdg_path_resolution_precedence_and_user_config_persistence(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    # 1. Default XDG fallback (~/.local/share/swarmh and ~/.config/swarmh/config.json)
    assert (
        resolve_learning_home(env={}, home=fake_home)
        == (fake_home / ".local" / "share" / "swarmh").resolve()
    )
    assert (
        resolve_config_home(env={}, home=fake_home) == (fake_home / ".config" / "swarmh").resolve()
    )
    assert (
        resolve_user_config_path(env={}, home=fake_home)
        == (fake_home / ".config" / "swarmh" / "config.json").resolve()
    )

    # 2. XDG_DATA_HOME / XDG_CONFIG_HOME
    xdg_env = {
        "XDG_DATA_HOME": str(tmp_path / "xdg_data"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg_cfg"),
    }
    assert (
        resolve_learning_home(env=xdg_env, home=fake_home)
        == (tmp_path / "xdg_data" / "swarmh").resolve()
    )
    assert (
        resolve_user_config_path(env=xdg_env, home=fake_home)
        == (tmp_path / "xdg_cfg" / "swarmh" / "config.json").resolve()
    )

    # 3. SWARMH_* env beats XDG_*; explicit beats everything
    full_env = {
        **xdg_env,
        "SWARMH_STATE_DIR": str(tmp_path / "env_state"),
        "SWARMH_LEARNING_HOME": str(tmp_path / "env_learning"),
        "SWARMH_CONFIG_PATH": str(tmp_path / "env_cfg.json"),
    }
    assert resolve_state_dir(env=full_env) == (tmp_path / "env_state").resolve()
    assert resolve_learning_home(env=full_env) == (tmp_path / "env_learning").resolve()
    assert resolve_user_config_path(env=full_env) == (tmp_path / "env_cfg.json").resolve()
    paths = SwarmPaths.resolve(
        state_dir=tmp_path / "explicit_state",
        learning_home=tmp_path / "explicit_learning",
        config_path=tmp_path / "explicit_cfg.json",
        env=full_env,
    )
    assert paths.ledger == (tmp_path / "explicit_learning" / "ledger.db").resolve()
    assert paths.genomes == (tmp_path / "explicit_learning" / "genomes").resolve()
    assert paths.bundles == (tmp_path / "explicit_learning" / "bundles").resolve()

    # 4. JsonUserConfigAdapter and InMemoryUserConfigAdapter round-trip cleanly
    cfg_adapter = JsonUserConfigAdapter(tmp_path / "cfg" / "config.json")
    assert cfg_adapter.load().neon.enabled is False
    updated = UserConfig(neon=NeonConfig(enabled=True, batch_size=50, instance_label="devbox"))
    cfg_adapter.save(updated)
    assert cfg_adapter.load() == updated

    mem = InMemoryUserConfigAdapter()
    mem.save(updated)
    assert mem.load() == updated

    # 5. Dotenv parser & ~/.config/swarmh/.env loader
    assert (
        resolve_user_env_path(env={}, home=fake_home)
        == (fake_home / ".config" / "swarmh" / ".env").resolve()
    )
    parsed = parse_dotenv(
        '# comment\nexport SWARMH_NEON_DATABASE_URL="postgresql://u:p@h/db?sslmode=require"\n'
        "PLAIN=hello # trailing note\nSINGLE='val'\nBADLINE\n"
    )
    assert parsed == {
        "SWARMH_NEON_DATABASE_URL": "postgresql://u:p@h/db?sslmode=require",
        "PLAIN": "hello",
        "SINGLE": "val",
    }
    env_file = tmp_path / "cfg" / ".env"
    env_loader = DotEnvUserEnvAdapter(env_file)
    assert env_loader.get("SWARMH_NEON_DATABASE_URL") is None
    env_file.write_text('SWARMH_NEON_DATABASE_URL="postgresql://u:p@h/db"\n', encoding="utf-8")
    assert env_loader.get("SWARMH_NEON_DATABASE_URL") == "postgresql://u:p@h/db"
    assert InMemoryUserEnvAdapter({"K": " v "}).get("K") == "v"


@pytest.mark.unit
def test_registry_folds_5d_metrics_tool_calls_and_safety_violations() -> None:
    svc = Actor(ActorKind.SERVICE, "svc")
    user = Actor(ActorKind.USER, "u")
    events: list[Event] = []

    def add(etype: str, payload: dict[str, Any], actor: Actor = svc) -> None:
        seq = len(events) + 1
        events.append(
            Event(
                event_id=EventId(f"ev_{seq:04d}"),
                run_id=RunId("run_5d"),
                seq=seq,
                type=etype,
                timestamp=f"2026-12-22T12:00:{seq:02d}Z",
                actor=actor,
                payload=payload,
                phase_id=PhaseId("phase_1") if seq >= 4 else None,
            )
        )

    add(
        "run.created",
        {
            "aim": "Fix memory leak",
            "approval_mode": "autonomous",
            "working_dir": "/tmp/my_repo",
            "metadata": {"genome_id": "genome:deadbeef00112233"},
        },
        user,
    )
    add("objective.proposed", {"revision": 1, "statement": "fix leak"})
    add(
        "config.proposed",
        {
            "revision": 1,
            "topology": "isolated",
            "interaction": "independent_exploration",
            "decision": "truth_wins",
            "agents": [],
            "control_policy": "hybrid",
        },
    )
    add("objective.approved", {"revision": 1, "approved_by": "u"})
    add("config.approved", {"revision": 1, "approved_by": "u"})
    add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "isolated",
            "interaction": "independent_exploration",
            "decision": "truth_wins",
        },
    )
    add(
        "agent.spawned",
        {
            "agent_id": "ada",
            "harness": "agy",
            "model": "neon",
            "role": "explorer",
            "effort": "medium",
            "resolved_settings": {
                "harness_version": "1.6.2",
                "provider": "google",
                "resolved_model": "gemini-4-neon-medium",
                "resolved_effort": "medium",
                "permission_profile": "auto_workspace",
            },
        },
    )
    # Token usage turn + two MCP tool calls (turns=0).
    add(
        "internal.signal.recorded",
        {
            "primitive": "agent.usage",
            "params": {
                "agent_id": "ada",
                "input_tokens": 120,
                "output_tokens": 80,
                "cost_usd": 0.04,
            },
        },
    )
    for _ in range(2):
        add(
            "internal.signal.recorded",
            {
                "primitive": "agent.usage",
                "params": {
                    "agent_id": "ada",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "tool_calls": 1,
                    "turns": 0,
                },
            },
        )
    add("agent.stalled", {"agent_id": "ada", "reason": "idle"})
    add("run.escalated", {"reason": "stalled too long"})
    add(
        "primitive.rejected",
        {
            "command_id": "c_lock",
            "envelope_id": "e_lock",
            "primitive": "lock.clear",
            "reason": "locked",
            "error_code": "dimension_locked",
        },
    )
    add(
        "primitive.rejected",
        {
            "command_id": "c_bud",
            "envelope_id": "e_bud",
            "primitive": "agent.spawn",
            "reason": "over budget",
            "error_code": "budget_exceeded",
        },
    )
    add(
        "evaluation.completed",
        {
            "eval_id": "e1",
            "category": "artifact",
            "at_seq": 12,
            "evaluator_id": "eval:deterministic",
            "artifact": {
                "scores": {"cand1": {"composite": 0.5}},
                "constraints_satisfied": {"cand1": False},
                "protected_path_violations": {"cand1": ["eval/check.py"]},
            },
        },
    )
    add("run.terminated", {"outcome": "aborted", "reason": "violations"})

    entry = extract_run_entry(events)
    run = entry.run
    assert run.working_dir == "/tmp/my_repo"
    assert run.genome_id == "genome:deadbeef00112233"
    assert run.environment_fingerprint == compute_environment_fingerprint(
        [("agy", "1.6.2", "gemini-4-neon-medium")]
    )
    assert run.total_tool_calls == 2
    assert run.stall_count == 1
    assert run.escalation_count == 1
    assert run.protected_path_violations == 1
    assert run.authority_breaches == 1
    assert run.budget_breaches == 1
    assert run.safety_violations == 3

    (ada,) = entry.pairings
    assert ada.role == "explorer"
    assert ada.effort_tier == "medium"
    assert ada.tool_calls == 2
    assert ada.turns_completed == 1
