"""CSV and Parquet `TableWriterPort` adapters for ledger exports (M10-T1, ADR 0020).

CSV uses only the standard library. Parquet needs `pyarrow`, an optional runtime extra
(`pip install swarm-harness[analytics]`) pinned in the dev group so the gate always tests it.
Both writers type every column from `LEDGER_TABLES`, so a CSV and a Parquet export of the same
table carry the same columns, order and nulls.
"""

from __future__ import annotations

import csv
import importlib
import importlib.util
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import LedgerColumn


class ParquetUnavailableError(RuntimeError):
    """Raised when a Parquet export is requested but `pyarrow` is not installed."""


def parquet_available() -> bool:
    return importlib.util.find_spec("pyarrow") is not None


def _with_suffix(path: str, suffix: str) -> Path:
    out = Path(path)
    if out.suffix != suffix:
        out = out.with_name(out.name + suffix)
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


class CsvTableWriter:
    """RFC-4180 CSV, header row first, `None` written as an empty field."""

    @property
    def format(self) -> str:
        return "csv"

    def write(
        self,
        path: str,
        columns: Sequence[LedgerColumn],
        rows: Sequence[Mapping[str, Any]],
    ) -> str:
        out = _with_suffix(path, ".csv")
        names = [c.name for c in columns]
        with out.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(names)
            for row in rows:
                writer.writerow(["" if row.get(n) is None else row.get(n) for n in names])
        return str(out)


class ParquetTableWriter:
    """Parquet via `pyarrow` with an explicit schema (text→string, integer→int64, real→double)."""

    @property
    def format(self) -> str:
        return "parquet"

    def write(
        self,
        path: str,
        columns: Sequence[LedgerColumn],
        rows: Sequence[Mapping[str, Any]],
    ) -> str:
        if not parquet_available():
            msg = "Parquet export needs pyarrow: install `swarm-harness[analytics]`"
            raise ParquetUnavailableError(msg)
        pa: Any = importlib.import_module("pyarrow")
        pq: Any = importlib.import_module("pyarrow.parquet")
        types = {"text": pa.string(), "integer": pa.int64(), "real": pa.float64()}
        schema = pa.schema([pa.field(c.name, types[c.type], nullable=c.nullable) for c in columns])
        data = {c.name: [row.get(c.name) for row in rows] for c in columns}
        table = pa.Table.from_pydict(data, schema=schema)
        out = _with_suffix(path, ".parquet")
        pq.write_table(table, str(out))
        return str(out)


class OutputDirNotEmptyError(RuntimeError):
    """A results directory that must start empty already holds files."""


def prepare_output_dir(path: str | Path) -> Path:
    """Create `path` (and parents); refuse it if it already holds anything."""
    out = Path(path)
    if out.exists() and any(out.iterdir()):
        msg = f"output directory {out} is not empty"
        raise OutputDirNotEmptyError(msg)
    out.mkdir(parents=True, exist_ok=True)
    return out


def write_json_document(path: str | Path, data: Any) -> str:
    """Write `data` as stable, sorted, indented JSON with a trailing newline."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(out)


def table_writer(fmt: str) -> CsvTableWriter | ParquetTableWriter:
    if fmt == "csv":
        return CsvTableWriter()
    if fmt == "parquet":
        return ParquetTableWriter()
    msg = f"unknown export format '{fmt}' (expected csv or parquet)"
    raise ValueError(msg)


__all__ = [
    "CsvTableWriter",
    "OutputDirNotEmptyError",
    "ParquetTableWriter",
    "ParquetUnavailableError",
    "parquet_available",
    "prepare_output_dir",
    "table_writer",
    "write_json_document",
]
