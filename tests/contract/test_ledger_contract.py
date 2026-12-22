"""M10-T1 contract tests: LedgerPort conformance (memory + SQLite), ledger schema, exports.

The same kit runs against the in-memory fake and `SqliteLedgerAdapter`, so the fake the unit
and integration tests rely on cannot drift from the real store.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from swarmh.adapters.export_tabular import (
    CsvTableWriter,
    ParquetTableWriter,
    parquet_available,
    table_writer,
)
from swarmh.adapters.storage_memory import InMemoryLedgerAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter, ledger_ddl
from swarmh.core.domain import (
    LEDGER_PRIMARY_KEYS,
    LEDGER_SCHEMA_VERSION,
    LEDGER_TABLES,
    AdoptionRow,
    CompetenceRow,
    Distillation,
    EvaluationRow,
    GenomeRow,
    LedgerPort,
    LessonRow,
    MetaVerdictRow,
    PairingRow,
    PhaseRow,
    PriorRow,
    PromotionRow,
    ProposalRow,
    RunLedgerEntry,
    RunRow,
    StageTransitionRow,
    StorageError,
    TelemetrySyncCursorRow,
)
from swarmh.core.learning import export_ledger

GOLDEN = Path(__file__).resolve().parent / "golden" / "ledger_schema_v2.json"


def _run(run_id: str, *, category: str = "bugfix", t: int = 0) -> RunLedgerEntry:
    run = RunRow(
        run_id=run_id,
        parent_run_id=None,
        created_at_ms=1_000 + t,
        finished_at_ms=2_000 + t,
        task_category=category,
        repo_fingerprint="sha",
        raw_aim='aim, with "quotes"\nand a newline',
        hardened_charter="charter",
        control_model="rule_table",
        outcome="accepted",
        selected_candidate_id="c1",
        final_best_score=0.75,
        constraints_ok=True,
        verified=True,
        total_wall_ms=1_000,
        total_tokens=42,
        total_cost_usd=0.125,
        phase_count=1,
        trajectory_signature="a/b/c",
        seed=3,
        base_commit=None,
        last_seq=12,
        working_dir="/tmp/repo",
        genome_id="genome:builtin_default_v1",
        environment_fingerprint="env:0123456789abcdef",
        total_tool_calls=5,
        stall_count=0,
        escalation_count=0,
        protected_path_violations=0,
        authority_breaches=0,
        budget_breaches=0,
    )
    return RunLedgerEntry(
        run=run,
        pairings=(
            PairingRow(
                f"{run_id}:ada:1",
                run_id,
                "ada",
                "codex",
                "1",
                "p",
                "m",
                "high",
                "default",
                "{}",
                2,
                42,
                0.125,
                1,
                True,
                "explorer",
                5,
            ),
        ),
        phases=(
            PhaseRow(
                run_id,
                1,
                "phase_1",
                2,
                11,
                "a",
                "b",
                "c",
                "start",
                "t",
                None,
                0.75,
                0.75,
                1.0,
                0.125,
                900,
                '["e1"]',
            ),
        ),
        evaluations=(EvaluationRow("e1", run_id, 7, 1, "artifact", "eval:x", 0.75, "{}"),),
        adoptions=(AdoptionRow(f"{run_id}:prior:p1", run_id, "prior", "p1", "proposal", False),),
    )


def _distillation(category: str = "bugfix") -> Distillation:
    return Distillation(
        task_category=category,
        priors=(
            PriorRow("p1", category, "start", "a/b/c", 2, 0.5, 0.1, 0.2, 5.0, '["r1"]', False),
        ),
        lessons=(
            LessonRow(
                "l1", "r1", category, f"{category}:start->a/b/c", "text", "{}", 0, 0.0, False
            ),
        ),
        competence=(CompetenceRow(category, "codex", "m", "high", 2, 2, 2, 1, 0.7, 84, 0.25, 0.5),),
    )


def _populate_v2_tables(ledger: LedgerPort) -> None:
    ledger.upsert_genome(
        GenomeRow(
            genome_id="genome:1111222233334444",
            parent_genome_id="genome:builtin_default_v1",
            stage="hypothesis",
            task_category="bugfix",
            environment_fingerprint="env:0123456789abcdef",
            spec_json='{"schema_version":1}',
            created_at_ms=1000,
            updated_at_ms=2000,
        )
    )
    ledger.record_proposal(
        ProposalRow(
            proposal_id="prop:1",
            proposer_run_id="r1",
            genome_id="genome:1111222233334444",
            parent_genome_id="genome:builtin_default_v1",
            task_category="bugfix",
            rationale="reduce tool churn",
            status="registered",
            created_at_ms=1500,
        )
    )
    ledger.record_meta_verdict(
        MetaVerdictRow(
            verdict_id="verdict:1",
            genome_id="genome:1111222233334444",
            incumbent_genome_id="genome:builtin_default_v1",
            tier="anchors",
            accepted=True,
            rejection_reason=None,
            failing_dimension=None,
            pareto_json='{"delta_pass_rate":0.1}',
            created_at_ms=2500,
        )
    )
    ledger.record_stage_transition(
        StageTransitionRow(
            transition_id="tr:1",
            genome_id="genome:1111222233334444",
            from_stage="hypothesis",
            to_stage="fork_anchor_verified",
            reason="passed tier 1+2",
            verdict_id="verdict:1",
            environment_fingerprint="env:0123456789abcdef",
            created_at_ms=2600,
        )
    )
    ledger.upsert_sync_cursor(
        TelemetrySyncCursorRow(
            sink_id="neon",
            stream_kind="run_events",
            stream_key="r1",
            last_seq=12,
            updated_at_ms=3000,
        )
    )


@pytest.fixture(params=["memory", "sqlite"])
def make_ledger(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Callable[[], LedgerPort]]:
    opened: list[LedgerPort] = []

    def _make() -> LedgerPort:
        ledger: LedgerPort = (
            InMemoryLedgerAdapter()
            if request.param == "memory"
            else SqliteLedgerAdapter(tmp_path / "ledger.db")
        )
        opened.append(ledger)
        return ledger

    yield _make
    for ledger in opened:
        ledger.close()


def test_adapters_satisfy_the_port(make_ledger: Callable[[], LedgerPort]) -> None:
    assert isinstance(make_ledger(), LedgerPort)


def test_run_round_trip_and_replace(make_ledger: Callable[[], LedgerPort]) -> None:
    ledger = make_ledger()
    entry = _run("r1")
    ledger.upsert_run(entry)
    assert ledger.get_run("r1") == entry
    assert ledger.get_run("missing") is None
    # Upsert replaces every derived row of the run (no stale children).
    slim = replace(entry, pairings=(), adoptions=())
    ledger.upsert_run(slim)
    assert ledger.get_run("r1") == slim
    assert ledger.table_rows("agent_pairings") == ()


def test_listing_order_and_categories(make_ledger: Callable[[], LedgerPort]) -> None:
    ledger = make_ledger()
    ledger.upsert_run(_run("rb", t=5))
    ledger.upsert_run(_run("ra", t=5))
    ledger.upsert_run(_run("r0", category="docs", t=1))
    assert [e.run_id for e in ledger.run_entries()] == ["r0", "ra", "rb"]
    assert [e.run_id for e in ledger.run_entries(task_category="bugfix")] == ["ra", "rb"]
    assert list(ledger.categories()) == ["bugfix", "docs"]


def test_distillation_replace_keeps_counters_and_derives_promoted(
    make_ledger: Callable[[], LedgerPort],
) -> None:
    ledger = make_ledger()
    ledger.replace_distillation(_distillation("bugfix"))
    ledger.replace_distillation(Distillation("docs"))
    ledger.record_retrieval(["l1", "l1", "unknown"])
    ledger.record_promotion(
        PromotionRow("b:prior:p1", "b", "prior", "p1", "pass_rate", 0.2, 0.6, 0.4)
    )
    assert ledger.lessons()[0].times_retrieved == 2
    assert ledger.priors()[0].promoted
    ledger.replace_distillation(_distillation("bugfix"))
    assert ledger.lessons(task_category="bugfix")[0].times_retrieved == 2
    assert ledger.priors(task_category="bugfix")[0].promoted
    assert not ledger.lessons()[0].promoted
    assert ledger.competence(task_category="bugfix")[0].wins == 1
    assert ledger.priors(task_category="docs") == ()
    assert [p.promotion_id for p in ledger.promotions()] == ["b:prior:p1"]


def test_table_rows_cover_every_table_in_key_order(make_ledger: Callable[[], LedgerPort]) -> None:
    ledger = make_ledger()
    ledger.upsert_run(_run("r2"))
    ledger.upsert_run(_run("r1"))
    ledger.replace_distillation(_distillation())
    ledger.record_promotion(PromotionRow("b:prior:p1", "b", "prior", "p1", "pass_rate", 0, 1, 1))
    _populate_v2_tables(ledger)
    for table, columns in LEDGER_TABLES.items():
        rows = list(ledger.table_rows(table))
        assert rows, table
        assert all(list(r) == [c.name for c in columns] for r in rows), table
        keys = [tuple(r[k] for k in LEDGER_PRIMARY_KEYS[table]) for r in rows]
        assert keys == sorted(keys), table
    with pytest.raises(KeyError):
        ledger.table_rows("nope")


def test_memory_and_sqlite_agree_row_for_row(tmp_path: Path) -> None:
    mem = InMemoryLedgerAdapter()
    sql = SqliteLedgerAdapter(tmp_path / "l.db")
    try:
        for ledger in (mem, sql):
            ledger.upsert_run(_run("r1"))
            ledger.upsert_run(_run("r2", category="docs"))
            ledger.replace_distillation(_distillation())
            _populate_v2_tables(ledger)
        for table in LEDGER_TABLES:
            assert [dict(r) for r in mem.table_rows(table)] == [
                dict(r) for r in sql.table_rows(table)
            ], table
    finally:
        sql.close()


# -- schema --------------------------------------------------------------------------------------


@pytest.mark.schema
def test_ledger_schema_matches_golden() -> None:
    """Changing a ledger column is a contract change: bump LEDGER_SCHEMA_VERSION + golden."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    current = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "tables": {
            t: {
                "primary_key": list(LEDGER_PRIMARY_KEYS[t]),
                "columns": [c.to_dict() for c in cols],
            }
            for t, cols in LEDGER_TABLES.items()
        },
    }
    assert current == golden


@pytest.mark.schema
def test_sqlite_ddl_matches_the_schema(tmp_path: Path) -> None:
    path = tmp_path / "l.db"
    SqliteLedgerAdapter(path).close()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == LEDGER_SCHEMA_VERSION
        for table, cols in LEDGER_TABLES.items():
            info = conn.execute(f"PRAGMA table_info({table})").fetchall()
            assert [(r[1], r[2].lower(), not r[3]) for r in info] == [
                (c.name, c.type, c.nullable) for c in cols
            ], table
    finally:
        conn.close()
    assert "CREATE TABLE IF NOT EXISTS runs" in ledger_ddl()


def test_newer_ledger_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "l.db"
    SqliteLedgerAdapter(path).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(StorageError, match="newer"):
        SqliteLedgerAdapter(path)


def test_sqlite_ledger_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "l.db"
    first = SqliteLedgerAdapter(path)
    first.upsert_run(_run("r1"))
    first.close()
    again = SqliteLedgerAdapter(path)
    try:
        assert again.get_run("r1") == _run("r1")
    finally:
        again.close()


# -- exports -------------------------------------------------------------------------------------


def _filled() -> InMemoryLedgerAdapter:
    ledger = InMemoryLedgerAdapter()
    ledger.upsert_run(_run("r1"))
    ledger.upsert_run(_run("r2", category="docs"))
    ledger.replace_distillation(_distillation())
    return ledger


def test_csv_export_round_trips_and_is_byte_stable(tmp_path: Path) -> None:
    ledger = _filled()
    first = export_ledger(ledger, CsvTableWriter(), tmp_path / "a")
    second = export_ledger(ledger, CsvTableWriter(), tmp_path / "b")
    assert set(first) == set(LEDGER_TABLES)
    for table, path in first.items():
        assert Path(path).read_bytes() == Path(second[table]).read_bytes()
    with Path(first["runs"]).open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["run_id"] for r in rows] == ["r1", "r2"]
    assert rows[0]["raw_aim"] == 'aim, with "quotes"\nand a newline'
    assert rows[0]["base_commit"] == ""  # None -> empty field
    assert rows[0]["verified"] == "1"


@pytest.mark.skipif(not parquet_available(), reason="pyarrow not installed")
def test_parquet_export_has_typed_schema_and_same_rows(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    ledger = _filled()
    written = export_ledger(ledger, ParquetTableWriter(), tmp_path, tables=["runs", "rsi_priors"])
    assert set(written) == {"runs", "rsi_priors"}
    table = pq.read_table(written["runs"])
    assert table.column_names == [c.name for c in LEDGER_TABLES["runs"]]
    assert str(table.schema.field("total_cost_usd").type) == "double"
    assert str(table.schema.field("total_tokens").type) == "int64"
    assert table.to_pylist() == [dict(r) for r in ledger.table_rows("runs")]


def test_export_rejects_unknown_tables_and_formats(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        export_ledger(_filled(), CsvTableWriter(), tmp_path, tables=["nope"])
    with pytest.raises(ValueError):
        table_writer("xlsx")
