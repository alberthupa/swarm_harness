"""SQLite `LedgerPort`: the cross-run analytical store `ledger.db` (M10-T1, arch §13.2-13.3).

The DDL is generated from `LEDGER_TABLES` so the schema the tests pin, the exports and the
database never drift apart. `PRAGMA user_version` holds `LEDGER_SCHEMA_VERSION`; opening a
database written by a newer schema is refused instead of silently misreading it.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import (
    LEDGER_PRIMARY_KEYS,
    LEDGER_SCHEMA_VERSION,
    LEDGER_TABLES,
    AdoptionRow,
    CompetenceRow,
    Distillation,
    EvaluationRow,
    LessonRow,
    PairingRow,
    PhaseRow,
    PriorRow,
    PromotionRow,
    RunLedgerEntry,
    RunRow,
    StorageError,
)

_SQL_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL"}
_RUN_CHILD_TABLES = ("agent_pairings", "phase_trajectories", "evaluations", "rsi_adoptions")


def ledger_ddl() -> str:
    """CREATE TABLE statements for every ledger table, derived from `LEDGER_TABLES`."""
    stmts: list[str] = []
    for table, columns in LEDGER_TABLES.items():
        cols = [
            f"    {c.name} {_SQL_TYPES[c.type]}{'' if c.nullable else ' NOT NULL'}" for c in columns
        ]
        cols.append(f"    PRIMARY KEY ({', '.join(LEDGER_PRIMARY_KEYS[table])})")
        stmts.append(f"CREATE TABLE IF NOT EXISTS {table} (\n" + ",\n".join(cols) + "\n);")
    for table in _RUN_CHILD_TABLES:
        stmts.append(f"CREATE INDEX IF NOT EXISTS idx_{table}_run ON {table} (run_id);")
    stmts.append("CREATE INDEX IF NOT EXISTS idx_runs_category ON runs (task_category);")
    return "\n".join(stmts)


def _insert_sql(table: str) -> str:
    names = [c.name for c in LEDGER_TABLES[table]]
    marks = ", ".join(f":{n}" for n in names)
    return f"INSERT OR REPLACE INTO {table} ({', '.join(names)}) VALUES ({marks})"


def _order_by(table: str) -> str:
    return ", ".join(LEDGER_PRIMARY_KEYS[table])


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
        # `executescript` manages its own transaction (it commits first), so it runs outside
        # `_tx`; every statement is `IF NOT EXISTS`, so re-running it is a no-op.
        with self._lock:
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
