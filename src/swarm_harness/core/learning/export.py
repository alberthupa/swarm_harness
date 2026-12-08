"""Ledger exports: every ledger table to CSV or Parquet (M10-T1, arch §13.1 research dataset)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from swarm_harness.core.domain import LEDGER_TABLES, LedgerPort, TableWriterPort


def export_ledger(
    ledger: LedgerPort,
    writer: TableWriterPort,
    out_dir: str | Path,
    *,
    tables: Sequence[str] | None = None,
) -> dict[str, str]:
    """Write each requested table to `<out_dir>/<table>.<format>`; return table -> path.

    Column order and types come from `LEDGER_TABLES`, rows are in primary-key order, so two
    exports of the same ledger are byte-identical (CSV) or schema-identical (Parquet).
    """
    selected = tuple(tables) if tables else tuple(LEDGER_TABLES)
    unknown = [t for t in selected if t not in LEDGER_TABLES]
    if unknown:
        msg = f"unknown ledger table(s): {', '.join(unknown)}"
        raise KeyError(msg)
    out = Path(out_dir)
    written: dict[str, str] = {}
    for table in selected:
        written[table] = writer.write(
            str(out / table), LEDGER_TABLES[table], ledger.table_rows(table)
        )
    return written


__all__ = ["export_ledger"]
