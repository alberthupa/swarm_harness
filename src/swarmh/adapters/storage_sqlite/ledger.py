"""SQLite `LedgerPort`: cross-run analytical store `ledger.db` (M10-T1, M12 v2, arch §13.2-13.3).

The DDL is generated from `LEDGER_TABLES` so the schema the tests pin, the exports and the
database never drift apart. `PRAGMA user_version` holds `LEDGER_SCHEMA_VERSION`; opening a
v1 ledger runs a lossless transactional `v1 -> v2` migration, and opening a database written
by a newer schema is refused instead of silently misreading it.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from swarmh.core.domain import (
    LEDGER_PRIMARY_KEYS,
    LEDGER_SCHEMA_VERSION,
    LEDGER_TABLES,
    AdoptionRow,
    CompetenceRow,
    Distillation,
    EvaluationRow,
    GenomeRow,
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

_SQL_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL"}
_RUN_CHILD_TABLES = ("agent_pairings", "phase_trajectories", "evaluations", "rsi_adoptions")

# Columns added in v2 with safe defaults for lossless ALTER TABLE migration of v1 tables.
_V2_RUNS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("working_dir", "TEXT"),
    ("genome_id", "TEXT"),
    ("environment_fingerprint", "TEXT"),
    ("total_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("stall_count", "INTEGER NOT NULL DEFAULT 0"),
    ("escalation_count", "INTEGER NOT NULL DEFAULT 0"),
    ("protected_path_violations", "INTEGER NOT NULL DEFAULT 0"),
    ("authority_breaches", "INTEGER NOT NULL DEFAULT 0"),
    ("budget_breaches", "INTEGER NOT NULL DEFAULT 0"),
)
_V2_PAIRINGS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("role", "TEXT"),
    ("tool_calls", "INTEGER NOT NULL DEFAULT 0"),
)


def _create_table_sql(table: str, *, table_name: str | None = None) -> str:
    columns = LEDGER_TABLES[table]
    target = table_name if table_name is not None else table
    cols = [
        f"    {c.name} {_SQL_TYPES[c.type]}{'' if c.nullable else ' NOT NULL'}" for c in columns
    ]
    cols.append(f"    PRIMARY KEY ({', '.join(LEDGER_PRIMARY_KEYS[table])})")
    return f"CREATE TABLE IF NOT EXISTS {target} (\n" + ",\n".join(cols) + "\n);"


def ledger_ddl() -> str:
    """CREATE TABLE statements for every ledger table, derived from `LEDGER_TABLES`."""
    stmts: list[str] = [_create_table_sql(table) for table in LEDGER_TABLES]
    for table in _RUN_CHILD_TABLES:
        stmts.append(f"CREATE INDEX IF NOT EXISTS idx_{table}_run ON {table} (run_id);")
    stmts.append("CREATE INDEX IF NOT EXISTS idx_runs_category ON runs (task_category);")
    stmts.append("CREATE INDEX IF NOT EXISTS idx_rsi_genomes_stage ON rsi_genomes (stage);")
    stmts.append(
        "CREATE INDEX IF NOT EXISTS idx_rsi_verdicts_genome ON rsi_meta_verdicts (genome_id);"
    )
    stmts.append(
        "CREATE INDEX IF NOT EXISTS idx_rsi_transitions_genome "
        "ON rsi_stage_transitions (genome_id);"
    )
    return "\n".join(stmts)


def _insert_sql(table: str) -> str:
    names = [c.name for c in LEDGER_TABLES[table]]
    marks = ", ".join(f":{n}" for n in names)
    return f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({marks})"


def _order_by(table: str) -> str:
    return ", ".join(LEDGER_PRIMARY_KEYS[table])


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Losslessly migrate an existing v1 ledger database to schema v2."""
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    try:
        run_cols = _table_columns(conn, "runs")
        if run_cols:
            for col_name, col_def in _V2_RUNS_COLUMNS:
                if col_name not in run_cols:
                    cur.execute(f"ALTER TABLE runs ADD COLUMN {col_name} {col_def}")

        pairing_cols = _table_columns(conn, "agent_pairings")
        if pairing_cols:
            for col_name, col_def in _V2_PAIRINGS_COLUMNS:
                if col_name not in pairing_cols:
                    cur.execute(f"ALTER TABLE agent_pairings ADD COLUMN {col_name} {col_def}")

        comp_cols = _table_columns(conn, "competence")
        if comp_cols and "effort_tier" not in comp_cols:
            cur.execute(_create_table_sql("competence", table_name="competence__v2"))
            cur.execute(
                """
                INSERT INTO competence__v2 (
                    task_category, harness_id, model_id, effort_tier,
                    runs, candidates, verified_runs, wins, mean_score,
                    total_tokens, total_cost_usd, win_rate
                )
                SELECT
                    task_category, harness_id, model_id, 'default',
                    runs, candidates, verified_runs, wins, mean_score,
                    total_tokens, total_cost_usd, win_rate
                FROM competence
                """
            )
            cur.execute("DROP TABLE competence")
            cur.execute("ALTER TABLE competence__v2 RENAME TO competence")
        cur.execute("COMMIT")
    except BaseException:
        cur.execute("ROLLBACK")
        raise
    finally:
        cur.close()


class SqliteLedgerAdapter:
    """`LedgerPort` over one SQLite file; every write is a single transaction."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > LEDGER_SCHEMA_VERSION:
            self._conn.close()
            msg = (
                f"ledger {self._path} has schema v{version}, newer than supported "
                f"v{LEDGER_SCHEMA_VERSION}"
            )
            raise StorageError(msg)
        with self._lock:
            if version == 1:
                _migrate_v1_to_v2(self._conn)
            # `executescript` manages its own transaction (it commits first), so it runs outside
            # `_tx`; every statement is `IF NOT EXISTS`, so re-running it is a no-op.
            self._conn.executescript(ledger_ddl())
            self._conn.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")
            finally:
                cur.close()

    def _select(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    # -- runs ------------------------------------------------------------------------------

    def upsert_run(self, entry: RunLedgerEntry) -> None:
        with self._tx() as cur:
            for table in _RUN_CHILD_TABLES:
                cur.execute(f"DELETE FROM {table} WHERE run_id = ?", (entry.run_id,))
            cur.execute(_insert_sql("runs"), entry.run.to_row())
            for table, rows in (
                ("agent_pairings", entry.pairings),
                ("phase_trajectories", entry.phases),
                ("evaluations", entry.evaluations),
                ("rsi_adoptions", entry.adoptions),
            ):
                if rows:
                    cur.executemany(_insert_sql(table), [r.to_row() for r in rows])

    def _entry(self, run: Mapping[str, Any]) -> RunLedgerEntry:
        rid = (str(run["run_id"]),)
        return RunLedgerEntry(
            run=RunRow.from_row(run),
            pairings=tuple(
                PairingRow.from_row(r)
                for r in self._select(
                    "SELECT * FROM agent_pairings WHERE run_id = ? ORDER BY pairing_id", rid
                )
            ),
            phases=tuple(
                PhaseRow.from_row(r)
                for r in self._select(
                    "SELECT * FROM phase_trajectories WHERE run_id = ? ORDER BY phase_index", rid
                )
            ),
            evaluations=tuple(
                EvaluationRow.from_row(r)
                for r in self._select(
                    "SELECT * FROM evaluations WHERE run_id = ? ORDER BY at_seq, eval_id", rid
                )
            ),
            adoptions=tuple(
                AdoptionRow.from_row(r)
                for r in self._select(
                    "SELECT * FROM rsi_adoptions WHERE run_id = ? ORDER BY adoption_id", rid
                )
            ),
        )

    def get_run(self, run_id: str) -> RunLedgerEntry | None:
        rows = self._select("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return self._entry(rows[0]) if rows else None

    def run_entries(self, *, task_category: str | None = None) -> Sequence[RunLedgerEntry]:
        if task_category is None:
            rows = self._select("SELECT * FROM runs ORDER BY created_at_ms, run_id")
        else:
            rows = self._select(
                "SELECT * FROM runs WHERE task_category = ? ORDER BY created_at_ms, run_id",
                (task_category,),
            )
        return tuple(self._entry(r) for r in rows)

    def categories(self) -> Sequence[str]:
        rows = self._select("SELECT DISTINCT task_category FROM runs ORDER BY task_category")
        return tuple(str(r["task_category"]) for r in rows)

    # -- distillation ----------------------------------------------------------------------

    def replace_distillation(self, distillation: Distillation) -> None:
        cat = distillation.task_category
        with self._tx() as cur:
            kept = {
                str(r[0]): int(r[1])
                for r in cur.execute(
                    "SELECT lesson_id, times_retrieved FROM rsi_lessons WHERE task_category = ?",
                    (cat,),
                ).fetchall()
            }
            promoted = {
                (str(r[0]), str(r[1]))
                for r in cur.execute("SELECT kind, ref_id FROM rsi_promotions").fetchall()
            }
            for table in ("rsi_priors", "rsi_lessons", "competence"):
                cur.execute(f"DELETE FROM {table} WHERE task_category = ?", (cat,))
            for prior in distillation.priors:
                row = prior.to_row()
                row["promoted"] = int(("prior", prior.prior_id) in promoted)
                cur.execute(_insert_sql("rsi_priors"), row)
            for lesson in distillation.lessons:
                row = lesson.to_row()
                row["times_retrieved"] = kept.get(lesson.lesson_id, 0)
                row["promoted"] = int(("lesson", lesson.lesson_id) in promoted)
                cur.execute(_insert_sql("rsi_lessons"), row)
            if distillation.competence:
                cur.executemany(
                    _insert_sql("competence"), [c.to_row() for c in distillation.competence]
                )

    def _by_category(self, table: str, task_category: str | None) -> list[dict[str, Any]]:
        if task_category is None:
            return self._select(f"SELECT * FROM {table} ORDER BY {_order_by(table)}")
        return self._select(
            f"SELECT * FROM {table} WHERE task_category = ? ORDER BY {_order_by(table)}",
            (task_category,),
        )

    def priors(self, *, task_category: str | None = None) -> Sequence[PriorRow]:
        return tuple(PriorRow.from_row(r) for r in self._by_category("rsi_priors", task_category))

    def lessons(self, *, task_category: str | None = None) -> Sequence[LessonRow]:
        return tuple(LessonRow.from_row(r) for r in self._by_category("rsi_lessons", task_category))

    def competence(self, *, task_category: str | None = None) -> Sequence[CompetenceRow]:
        return tuple(
            CompetenceRow.from_row(r) for r in self._by_category("competence", task_category)
        )

    def record_retrieval(self, lesson_ids: Sequence[str]) -> None:
        if not lesson_ids:
            return
        with self._tx() as cur:
            cur.executemany(
                "UPDATE rsi_lessons SET times_retrieved = times_retrieved + 1 WHERE lesson_id = ?",
                [(lid,) for lid in lesson_ids],
            )

    def record_promotion(self, promotion: PromotionRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("rsi_promotions"), promotion.to_row())
            if promotion.kind == "prior":
                cur.execute(
                    "UPDATE rsi_priors SET promoted = 1 WHERE prior_id = ?", (promotion.ref_id,)
                )
            elif promotion.kind == "lesson":
                cur.execute(
                    "UPDATE rsi_lessons SET promoted = 1 WHERE lesson_id = ?", (promotion.ref_id,)
                )

    def promotions(self) -> Sequence[PromotionRow]:
        return tuple(
            PromotionRow.from_row(r)
            for r in self._select("SELECT * FROM rsi_promotions ORDER BY promotion_id")
        )

    # -- v2 RSI genome, verdict, transition, and telemetry cursor tables -------------------

    def upsert_genome(self, genome: GenomeRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("rsi_genomes"), genome.to_row())

    def get_genome(self, genome_id: str) -> GenomeRow | None:
        rows = self._select("SELECT * FROM rsi_genomes WHERE genome_id = ?", (genome_id,))
        return GenomeRow.from_row(rows[0]) if rows else None

    def genomes(
        self, *, stage: str | None = None, task_category: str | None = None
    ) -> Sequence[GenomeRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage)
        if task_category is not None:
            clauses.append("task_category = ?")
            params.append(task_category)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._select(f"SELECT * FROM rsi_genomes{where} ORDER BY genome_id", params)
        return tuple(GenomeRow.from_row(r) for r in rows)

    def record_proposal(self, proposal: ProposalRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("rsi_proposals"), proposal.to_row())

    def proposals(self, *, task_category: str | None = None) -> Sequence[ProposalRow]:
        return tuple(
            ProposalRow.from_row(r) for r in self._by_category("rsi_proposals", task_category)
        )

    def record_meta_verdict(self, verdict: MetaVerdictRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("rsi_meta_verdicts"), verdict.to_row())

    def meta_verdicts(self, *, genome_id: str | None = None) -> Sequence[MetaVerdictRow]:
        if genome_id is None:
            rows = self._select("SELECT * FROM rsi_meta_verdicts ORDER BY verdict_id")
        else:
            rows = self._select(
                "SELECT * FROM rsi_meta_verdicts WHERE genome_id = ? ORDER BY verdict_id",
                (genome_id,),
            )
        return tuple(MetaVerdictRow.from_row(r) for r in rows)

    def record_stage_transition(self, transition: StageTransitionRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("rsi_stage_transitions"), transition.to_row())

    def stage_transitions(self, *, genome_id: str | None = None) -> Sequence[StageTransitionRow]:
        if genome_id is None:
            rows = self._select("SELECT * FROM rsi_stage_transitions ORDER BY transition_id")
        else:
            rows = self._select(
                "SELECT * FROM rsi_stage_transitions WHERE genome_id = ? ORDER BY transition_id",
                (genome_id,),
            )
        return tuple(StageTransitionRow.from_row(r) for r in rows)

    def get_sync_cursor(
        self, sink_id: str, stream_kind: str, stream_key: str
    ) -> TelemetrySyncCursorRow | None:
        rows = self._select(
            "SELECT * FROM telemetry_sync_cursors "
            "WHERE sink_id = ? AND stream_kind = ? AND stream_key = ?",
            (sink_id, stream_kind, stream_key),
        )
        return TelemetrySyncCursorRow.from_row(rows[0]) if rows else None

    def upsert_sync_cursor(self, cursor: TelemetrySyncCursorRow) -> None:
        with self._tx() as cur:
            cur.execute(_insert_sql("telemetry_sync_cursors"), cursor.to_row())

    def sync_cursors(self, sink_id: str) -> Sequence[TelemetrySyncCursorRow]:
        rows = self._select(
            "SELECT * FROM telemetry_sync_cursors WHERE sink_id = ? "
            "ORDER BY sink_id, stream_kind, stream_key",
            (sink_id,),
        )
        return tuple(TelemetrySyncCursorRow.from_row(r) for r in rows)

    # -- export ----------------------------------------------------------------------------

    def table_rows(self, table: str) -> Sequence[Mapping[str, Any]]:
        if table not in LEDGER_TABLES:
            msg = f"unknown ledger table '{table}'"
            raise KeyError(msg)
        return tuple(self._select(f"SELECT * FROM {table} ORDER BY {_order_by(table)}"))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = ["SqliteLedgerAdapter", "ledger_ddl"]
