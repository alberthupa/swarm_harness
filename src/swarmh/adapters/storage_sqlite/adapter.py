"""SQLite + append-only events.jsonl StoragePort adapter (M2-T2, arch §8.5, §13.2)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from swarmh.core.domain import (
    BlobNotFoundError,
    CommandId,
    CommandOutcomeRecord,
    CommandStatus,
    CommitBatch,
    EnvelopeId,
    Event,
    EventId,
    PendingEffect,
    PendingEffectStatus,
    RunId,
    SequenceConflictError,
    StorageError,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    run_id          TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    event_id        TEXT NOT NULL,
    type            TEXT NOT NULL,
    schema_version  INTEGER NOT NULL,
    timestamp       TEXT NOT NULL,
    actor_json      TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    phase_id        TEXT,
    cause           TEXT,
    event_json      TEXT NOT NULL,
    PRIMARY KEY (run_id, seq),
    UNIQUE (run_id, event_id)
);

CREATE TABLE IF NOT EXISTS projections (
    run_id          TEXT NOT NULL,
    name            TEXT NOT NULL,
    data_json       TEXT NOT NULL,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE IF NOT EXISTS pending_effects (
    run_id          TEXT NOT NULL,
    effect_id       TEXT NOT NULL,
    at_seq          INTEGER NOT NULL,
    kind            TEXT NOT NULL,
    target_id       TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    supports_dedup  INTEGER NOT NULL,
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL,
    last_error      TEXT,
    revision        INTEGER NOT NULL,
    PRIMARY KEY (run_id, effect_id)
);

CREATE INDEX IF NOT EXISTS idx_pending_effects_status
    ON pending_effects (status, run_id, at_seq);

CREATE TABLE IF NOT EXISTS command_outcomes (
    run_id          TEXT NOT NULL,
    command_id      TEXT NOT NULL,
    idempotency_key TEXT,
    envelope_id     TEXT NOT NULL,
    status          TEXT NOT NULL,
    event_ids_json  TEXT NOT NULL,
    at_seq          INTEGER NOT NULL,
    reason          TEXT,
    error_code      TEXT,
    result_json     TEXT NOT NULL,
    PRIMARY KEY (run_id, command_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_command_outcomes_idem
    ON command_outcomes (run_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
"""


def _validate_run_id(run_id: RunId) -> str:
    raw = str(run_id)
    if (
        not raw.strip()
        or "/" in raw
        or "\\" in raw
        or "\x00" in raw
        or raw in {".", ".."}
        or ".." in raw
    ):
        msg = f"Invalid run_id for storage path: {raw!r}"
        raise StorageError(msg)
    return raw


def _validate_blob_key(key: str) -> str:
    cleaned = key.strip()
    if not cleaned or cleaned.startswith("/") or cleaned.startswith("\\") or "\x00" in cleaned:
        msg = f"Invalid blob key: {key!r}"
        raise StorageError(msg)
    parts = cleaned.replace("\\", "/").split("/")
    if any(part in {"", ".", ".."} for part in parts):
        msg = f"Invalid blob key path segment: {key!r}"
        raise StorageError(msg)
    return "/".join(parts)


class SqliteStorageAdapter:
    """Durable StoragePort backed by SQLite (WAL) + append-only runs/<run_id>/events.jsonl.

    Atomicity model (arch_summary.md §8.5, §13.2):
    - SQLite `BEGIN IMMEDIATE ... COMMIT` is the single atomic commit point for events,
      projections, pending effects, and durable command outcomes.
    - Every committed event is mirrored to `runs/<run_id>/events.jsonl` with fsync.
    - On startup (and via `sync_events_jsonl()`), any truncated trailing JSONL line or
      unmirrored SQLite-committed events are deterministically repaired so SQLite and
      `events.jsonl` remain strictly consistent across crashes.
    """

    def __init__(
        self,
        base_dir: Path | str,
        *,
        on_commit_stage: Callable[[str], None] | None = None,
        sync_on_open: bool = True,
    ) -> None:
        self._base_dir = Path(base_dir).resolve()
        self._runs_dir = self._base_dir / "runs"
        self._db_path = self._base_dir / "ledger.db"
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._runs_dir.mkdir(parents=True, exist_ok=True)
        self._on_commit_stage = on_commit_stage
        self._lock = threading.RLock()

        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = FULL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.executescript(_SCHEMA_SQL)

        if sync_on_open:
            self.sync_events_jsonl()

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    @property
    def db_path(self) -> Path:
        return self._db_path

    def run_dir(self, run_id: RunId) -> Path:
        return self._runs_dir / _validate_run_id(run_id)

    def events_jsonl_path(self, run_id: RunId) -> Path:
        return self.run_dir(run_id) / "events.jsonl"

    def artifacts_dir(self, run_id: RunId) -> Path:
        return self.run_dir(run_id) / "artifacts"

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteStorageAdapter:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _append_jsonl_lines(self, run_id: RunId, events: Sequence[Event]) -> None:
        if not events:
            return
        jsonl_path = self.events_jsonl_path(run_id)
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(f"{ev.to_json()}\n" for ev in events).encode("utf-8")
        with open(jsonl_path, "ab") as fh:
            fh.write(lines)
            fh.flush()
            os.fsync(fh.fileno())

    def sync_events_jsonl(self, run_id: RunId | None = None) -> int:
        """Repair and synchronize `events.jsonl` against committed SQLite events.

        Returns the total number of events appended or repaired across synced runs.
        """
        with self._lock:
            run_ids = (run_id,) if run_id is not None else self.list_runs()
            repaired_count = 0
            for rid in run_ids:
                committed = self.load_events(rid)
                if not committed:
                    continue
                jsonl_path = self.events_jsonl_path(rid)
                jsonl_path.parent.mkdir(parents=True, exist_ok=True)

                valid_prefix_seq = 0
                valid_byte_offset = 0
                needs_truncate = False

                if jsonl_path.exists():
                    with open(jsonl_path, "rb") as fh:
                        while True:
                            line_start = fh.tell()
                            raw_line = fh.readline()
                            if not raw_line:
                                break
                            if not raw_line.endswith(b"\n"):
                                needs_truncate = True
                                valid_byte_offset = line_start
                                break
                            try:
                                ev = Event.from_json(raw_line.decode("utf-8"))
                            except Exception:
                                needs_truncate = True
                                valid_byte_offset = line_start
                                break
                            expected_seq = valid_prefix_seq + 1
                            if (
                                ev.run_id != rid
                                or ev.seq != expected_seq
                                or expected_seq > len(committed)
                                or ev.to_json() != committed[expected_seq - 1].to_json()
                            ):
                                needs_truncate = True
                                valid_byte_offset = line_start
                                break
                            valid_prefix_seq = expected_seq
                            valid_byte_offset = fh.tell()

                if needs_truncate:
                    with open(jsonl_path, "r+b") as fh:
                        fh.truncate(valid_byte_offset)
                        fh.flush()
                        os.fsync(fh.fileno())

                missing = committed[valid_prefix_seq:]
                if missing:
                    self._append_jsonl_lines(rid, missing)
                    repaired_count += len(missing)
                elif needs_truncate:
                    repaired_count += 1
            return repaired_count

    def load_events_from_jsonl(
        self,
        run_id: RunId,
        *,
        after_seq: int = 0,
        up_to_seq: int | None = None,
    ) -> tuple[Event, ...]:
        """Load events directly from `runs/<run_id>/events.jsonl` (standalone log replay)."""
        if after_seq < 0:
            msg = f"after_seq must be >= 0, got {after_seq}"
            raise ValueError(msg)
        if up_to_seq is not None and up_to_seq < 0:
            msg = f"up_to_seq must be >= 0, got {up_to_seq}"
            raise ValueError(msg)
        jsonl_path = self.events_jsonl_path(run_id)
        if not jsonl_path.exists():
            return ()
        events: list[Event] = []
        with open(jsonl_path, encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                ev = Event.from_json(stripped)
                if ev.seq <= after_seq:
                    continue
                if up_to_seq is not None and ev.seq > up_to_seq:
                    break
                events.append(ev)
        return tuple(events)

    def _insert_events_in_tx(
        self,
        run_id: RunId,
        events: Sequence[Event],
        *,
        expected_last_seq: int | None = None,
    ) -> None:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM events WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
        actual_last_seq = int(row["last_seq"]) if row is not None else 0
        if expected_last_seq is not None and actual_last_seq != expected_last_seq:
            raise SequenceConflictError(str(run_id), expected_last_seq, actual_last_seq)

        next_seq = actual_last_seq + 1
        for ev in events:
            if ev.run_id != run_id:
                msg = f"Event run_id '{ev.run_id}' does not match target run_id '{run_id}'"
                raise StorageError(msg)
            if ev.seq != next_seq:
                raise SequenceConflictError(str(run_id), next_seq, ev.seq)
            self._conn.execute(
                """
                INSERT INTO events (
                    run_id, seq, event_id, type, schema_version, timestamp,
                    actor_json, payload_json, phase_id, cause, event_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(ev.run_id),
                    ev.seq,
                    str(ev.event_id),
                    ev.type,
                    ev.schema_version,
                    ev.timestamp,
                    json.dumps(ev.actor.to_dict(), sort_keys=True),
                    json.dumps(ev.payload, sort_keys=True),
                    str(ev.phase_id) if ev.phase_id is not None else None,
                    str(ev.cause) if ev.cause is not None else None,
                    ev.to_json(),
                ),
            )
            next_seq += 1

    def append_events(self, run_id: RunId, events: Sequence[Event]) -> None:
        _validate_run_id(run_id)
        if not events:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._insert_events_in_tx(run_id, events)
                self._conn.execute("COMMIT")
            except (SequenceConflictError, StorageError):
                self._conn.execute("ROLLBACK")
                raise
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise StorageError(f"Integrity error appending events: {exc}") from exc
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._append_jsonl_lines(run_id, events)

    def load_events(
        self,
        run_id: RunId,
        *,
        after_seq: int = 0,
        up_to_seq: int | None = None,
    ) -> tuple[Event, ...]:
        _validate_run_id(run_id)
        if after_seq < 0:
            msg = f"after_seq must be >= 0, got {after_seq}"
            raise ValueError(msg)
        if up_to_seq is not None and up_to_seq < 0:
            msg = f"up_to_seq must be >= 0, got {up_to_seq}"
            raise ValueError(msg)
        with self._lock:
            if up_to_seq is None:
                rows = self._conn.execute(
                    """
                    SELECT event_json FROM events
                    WHERE run_id = ? AND seq > ?
                    ORDER BY seq ASC
                    """,
                    (str(run_id), after_seq),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT event_json FROM events
                    WHERE run_id = ? AND seq > ? AND seq <= ?
                    ORDER BY seq ASC
                    """,
                    (str(run_id), after_seq, up_to_seq),
                ).fetchall()
            return tuple(Event.from_json(str(row["event_json"])) for row in rows)

    def last_seq(self, run_id: RunId) -> int:
        _validate_run_id(run_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS last_seq FROM events WHERE run_id = ?",
                (str(run_id),),
            ).fetchone()
            return int(row["last_seq"]) if row is not None else 0

    def list_runs(self) -> tuple[RunId, ...]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id FROM events
                UNION
                SELECT run_id FROM projections
                UNION
                SELECT run_id FROM pending_effects
                UNION
                SELECT run_id FROM command_outcomes
                ORDER BY run_id ASC
                """
            ).fetchall()
            return tuple(RunId(str(row["run_id"])) for row in rows)

    def save_projection(self, run_id: RunId, name: str, data: Mapping[str, Any]) -> None:
        _validate_run_id(run_id)
        if not name.strip():
            msg = "Projection name must be non-empty"
            raise StorageError(msg)
        serialized = json.dumps(dict(data), sort_keys=True)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO projections (run_id, name, data_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(run_id, name) DO UPDATE SET data_json = excluded.data_json
                    """,
                    (str(run_id), name, serialized),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def load_projection(self, run_id: RunId, name: str) -> Mapping[str, Any] | None:
        _validate_run_id(run_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM projections WHERE run_id = ? AND name = ?",
                (str(run_id), name),
            ).fetchone()
            if row is None:
                return None
            loaded: dict[str, Any] = json.loads(str(row["data_json"]))
            return loaded

    def delete_projections(self, run_id: RunId) -> None:
        _validate_run_id(run_id)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM projections WHERE run_id = ?", (str(run_id),))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def save_blob(self, run_id: RunId, key: str, content: bytes) -> str:
        _validate_run_id(run_id)
        normalized = _validate_blob_key(key)
        artifacts = self.artifacts_dir(run_id).resolve()
        target = (artifacts / normalized).resolve()
        if artifacts not in target.parents:
            msg = f"Blob path escapes artifacts directory: {key!r}"
            raise StorageError(msg)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".blob_tmp_")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return str(target)

    def load_blob(self, run_id: RunId, key: str) -> bytes:
        _validate_run_id(run_id)
        normalized = _validate_blob_key(key)
        artifacts = self.artifacts_dir(run_id).resolve()
        target = (artifacts / normalized).resolve()
        if artifacts not in target.parents:
            msg = f"Blob path escapes artifacts directory: {key!r}"
            raise StorageError(msg)
        if not target.is_file():
            raise BlobNotFoundError(str(run_id), normalized)
        return target.read_bytes()

    def commit(self, batch: CommitBatch) -> None:
        """Atomically commit events + projections + pending effects + command outcome in one tx."""
        _validate_run_id(batch.run_id)
        for name in batch.projections:
            if not name.strip():
                msg = "Projection name in CommitBatch must be non-empty"
                raise StorageError(msg)
        for eff in batch.pending_effects:
            if eff.run_id != batch.run_id:
                msg = (
                    f"PendingEffect '{eff.effect_id}' run_id '{eff.run_id}' does not match "
                    f"batch run_id '{batch.run_id}'"
                )
                raise StorageError(msg)
        if batch.command_outcome is not None and batch.command_outcome.run_id != batch.run_id:
            msg = (
                f"CommandOutcomeRecord run_id '{batch.command_outcome.run_id}' does not "
                f"match batch run_id '{batch.run_id}'"
            )
            raise StorageError(msg)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._insert_events_in_tx(
                    batch.run_id,
                    batch.events,
                    expected_last_seq=batch.expected_last_seq,
                )
                if self._on_commit_stage is not None:
                    self._on_commit_stage("after_events")

                for name, data in batch.projections.items():
                    self._conn.execute(
                        """
                        INSERT INTO projections (run_id, name, data_json)
                        VALUES (?, ?, ?)
                        ON CONFLICT(run_id, name) DO UPDATE SET data_json = excluded.data_json
                        """,
                        (str(batch.run_id), name, json.dumps(dict(data), sort_keys=True)),
                    )
                if self._on_commit_stage is not None:
                    self._on_commit_stage("after_projections")

                for eff in batch.pending_effects:
                    self._conn.execute(
                        """
                        INSERT INTO pending_effects (
                            run_id, effect_id, at_seq, kind, target_id,
                            payload_json, supports_dedup, status, attempts,
                            last_error, revision
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(eff.run_id),
                            eff.effect_id,
                            eff.at_seq,
                            eff.kind,
                            eff.target_id,
                            json.dumps(dict(eff.payload), sort_keys=True),
                            1 if eff.supports_dedup else 0,
                            eff.status.value,
                            eff.attempts,
                            eff.last_error,
                            eff.revision,
                        ),
                    )

                if batch.command_outcome is not None:
                    out = batch.command_outcome
                    self._conn.execute(
                        """
                        INSERT INTO command_outcomes (
                            run_id, command_id, idempotency_key, envelope_id,
                            status, event_ids_json, at_seq, reason, error_code, result_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(out.run_id),
                            str(out.command_id),
                            out.idempotency_key,
                            str(out.envelope_id),
                            out.status.value,
                            json.dumps([str(eid) for eid in out.event_ids]),
                            out.at_seq,
                            out.reason,
                            out.error_code,
                            json.dumps(dict(out.result), sort_keys=True),
                        ),
                    )

                if self._on_commit_stage is not None:
                    self._on_commit_stage("before_commit")

                self._conn.execute("COMMIT")
            except (SequenceConflictError, StorageError):
                self._conn.execute("ROLLBACK")
                raise
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise StorageError(f"Integrity error during atomic commit: {exc}") from exc
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

            if self._on_commit_stage is not None:
                self._on_commit_stage("after_sqlite_before_jsonl")

            self._append_jsonl_lines(batch.run_id, batch.events)

    def _row_to_pending_effect(self, row: sqlite3.Row) -> PendingEffect:
        return PendingEffect(
            effect_id=str(row["effect_id"]),
            run_id=RunId(str(row["run_id"])),
            at_seq=int(row["at_seq"]),
            kind=str(row["kind"]),
            target_id=str(row["target_id"]),
            payload=json.loads(str(row["payload_json"])),
            supports_dedup=bool(int(row["supports_dedup"])),
            status=PendingEffectStatus(str(row["status"])),
            attempts=int(row["attempts"]),
            last_error=str(row["last_error"]) if row["last_error"] is not None else None,
            revision=int(row["revision"]),
        )

    def load_pending_effects(
        self,
        run_id: RunId | None = None,
        *,
        statuses: Sequence[PendingEffectStatus] | None = None,
    ) -> tuple[PendingEffect, ...]:
        clauses: list[str] = []
        params: list[Any] = []
        if run_id is not None:
            _validate_run_id(run_id)
            clauses.append("run_id = ?")
            params.append(str(run_id))
        if statuses is not None:
            status_values = [s.value for s in statuses]
            if not status_values:
                return ()
            placeholders = ", ".join("?" for _ in status_values)
            clauses.append(f"status IN ({placeholders})")
            params.extend(status_values)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM pending_effects {where} ORDER BY run_id ASC, at_seq ASC, effect_id ASC"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return tuple(self._row_to_pending_effect(row) for row in rows)

    def update_pending_effect(
        self,
        run_id: RunId,
        effect_id: str,
        *,
        status: PendingEffectStatus,
        attempts: int | None = None,
        last_error: str | None = None,
    ) -> PendingEffect:
        _validate_run_id(run_id)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM pending_effects WHERE run_id = ? AND effect_id = ?",
                    (str(run_id), effect_id),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    msg = f"PendingEffect '{effect_id}' not found for run '{run_id}'"
                    raise StorageError(msg)

                new_attempts = attempts if attempts is not None else int(row["attempts"])
                new_error = last_error if last_error is not None else row["last_error"]
                self._conn.execute(
                    """
                    UPDATE pending_effects
                    SET status = ?, attempts = ?, last_error = ?
                    WHERE run_id = ? AND effect_id = ?
                    """,
                    (status.value, new_attempts, new_error, str(run_id), effect_id),
                )
                updated_row = self._conn.execute(
                    "SELECT * FROM pending_effects WHERE run_id = ? AND effect_id = ?",
                    (str(run_id), effect_id),
                ).fetchone()
                self._conn.execute("COMMIT")
            except StorageError:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            assert updated_row is not None
            return self._row_to_pending_effect(updated_row)

    def _row_to_outcome(self, row: sqlite3.Row) -> CommandOutcomeRecord:
        event_ids = tuple(EventId(str(eid)) for eid in json.loads(str(row["event_ids_json"])))
        return CommandOutcomeRecord(
            command_id=CommandId(str(row["command_id"])),
            envelope_id=EnvelopeId(str(row["envelope_id"])),
            run_id=RunId(str(row["run_id"])),
            status=CommandStatus(str(row["status"])),
            event_ids=event_ids,
            at_seq=int(row["at_seq"]),
            idempotency_key=(
                str(row["idempotency_key"]) if row["idempotency_key"] is not None else None
            ),
            reason=str(row["reason"]) if row["reason"] is not None else None,
            error_code=str(row["error_code"]) if row["error_code"] is not None else None,
            result=json.loads(str(row["result_json"])),
        )

    def load_command_outcome(
        self,
        run_id: RunId,
        *,
        command_id: CommandId | None = None,
        idempotency_key: str | None = None,
    ) -> CommandOutcomeRecord | None:
        _validate_run_id(run_id)
        with self._lock:
            row: sqlite3.Row | None = None
            if command_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM command_outcomes WHERE run_id = ? AND command_id = ?",
                    (str(run_id), str(command_id)),
                ).fetchone()
            if row is None and idempotency_key is not None:
                row = self._conn.execute(
                    "SELECT * FROM command_outcomes WHERE run_id = ? AND idempotency_key = ?",
                    (str(run_id), idempotency_key),
                ).fetchone()
            return self._row_to_outcome(row) if row is not None else None


def seed_archived_run_events(
    storage: SqliteStorageAdapter,
    run_id: RunId,
    events: Sequence[Event],
) -> None:
    """Seed an isolated bench/replay SQLite store from an archived XDG `events.jsonl` (M15)."""
    storage.append_events(run_id, events)


__all__ = ["SqliteStorageAdapter", "seed_archived_run_events"]
