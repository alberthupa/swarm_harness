"""Post-commit cloud telemetry sync service for swarmhd (M12, ADR 0024).

Streams committed run events, 5D run summaries, RSI genomes, and RSI verdicts to a
`TraceSinkPort` (by default `NeonTraceSinkAdapter` over stdlib HTTPS `/sql`), using durable
cursors stored in `ledger.telemetry_sync_cursors`.

Critical guarantees:
- **Zero-network when off:** When disabled (default), no worker thread runs, no sink is
  instantiated, and no socket or HTTP call is ever made.
- **Strictly post-commit & non-blocking:** Bus subscribers only trigger a wakeup; remote
  outages never slow down or fail local `CommandBus` commits.
- **Secret hygiene:** `SWARMH_NEON_DATABASE_URL` is read only from the environment/provider,
  never persisted to `config.json` or `ledger.db`, and always redacted from error strings.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from swarmh.adapters.telemetry_neon import NeonTraceSinkAdapter
from swarmh.core.domain import (
    Event,
    LedgerPort,
    NeonConfig,
    RunId,
    RunLedgerEntry,
    RunTelemetrySummary,
    StoragePort,
    TelemetryFlushResult,
    TelemetryStatus,
    TelemetrySyncCursorRow,
    TraceSinkError,
    TraceSinkPort,
    UserConfigPort,
    redact_secrets,
)
from swarmh.core.kernel import CommandBus

_MAX_BACKOFF_SECONDS = 60.0
_INITIAL_BACKOFF_SECONDS = 1.0
_IDLE_RESCAN_SECONDS = 60.0
_STREAM_RUN_EVENTS = "run_events"
_STREAM_RUN_SUMMARY = "run_summary"
_STREAM_RSI_GENOME = "rsi_genome"
_STREAM_RSI_VERDICT = "rsi_verdict"


def parse_neon_sync_flag(raw: str | None) -> bool | None:
    """Parse `on`/`off`/`true`/`false`/`1`/`0` from CLI or `SWARMH_NEON_SYNC`."""
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val in {"on", "true", "1", "yes"}:
        return True
    if val in {"off", "false", "0", "no"}:
        return False
    msg = f"invalid neon sync value '{raw}' (expected 'on' or 'off')"
    raise ValueError(msg)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _instance_id(host_label: str, state_dir: str) -> str:
    raw = f"{host_label}|{state_dir}".encode()
    return f"inst:{hashlib.sha256(raw).hexdigest()[:12]}"


def _summary_from_entry(entry: RunLedgerEntry, instance_id: str) -> RunTelemetrySummary:
    r = entry.run
    return RunTelemetrySummary(
        run_id=r.run_id,
        instance_id=instance_id,
        working_dir=r.working_dir,
        repo_fingerprint=r.repo_fingerprint,
        task_category=r.task_category,
        genome_id=r.genome_id,
        environment_fingerprint=r.environment_fingerprint,
        outcome=r.outcome,
        verified=r.verified,
        passed=r.passed,
        deliverable_score=r.final_best_score,
        total_cost_usd=r.total_cost_usd,
        total_tokens=r.total_tokens,
        total_tool_calls=r.total_tool_calls,
        total_wall_ms=r.total_wall_ms,
        stall_count=r.stall_count,
        escalation_count=r.escalation_count,
        safety_violations=r.safety_violations,
        trajectory_signature=r.trajectory_signature,
        created_at_ms=r.created_at_ms,
        finished_at_ms=r.finished_at_ms,
        row_json=r.to_row(),
    )


class TelemetrySyncService:
    """Switchable post-commit trace/ledger sync orchestrator."""

    def __init__(
        self,
        *,
        bus: CommandBus,
        ledger: LedgerPort,
        user_config: UserConfigPort,
        state_dir: str,
        storage: StoragePort | None = None,
        env_sync_override: bool | None = None,
        database_url_provider: Callable[[], str | None] | None = None,
        sink_factory: Callable[[str, NeonConfig], TraceSinkPort] | None = None,
    ) -> None:
        self._bus = bus
        self._ledger = ledger
        self._user_config = user_config
        self._storage = storage
        self._state_dir = state_dir
        self._env_sync_override = env_sync_override
        self._database_url_provider = (
            database_url_provider
            if database_url_provider is not None
            else (lambda: os.environ.get("SWARMH_NEON_DATABASE_URL"))
        )
        self._sink_factory = (
            sink_factory
            if sink_factory is not None
            else (lambda url, cfg: NeonTraceSinkAdapter(url, timeout_seconds=cfg.timeout_seconds))
        )

        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._wakeup = threading.Event()
        self._closed = threading.Event()
        self._worker: threading.Thread | None = None
        self._dirty = True
        self._last_drain_truncated = False

        self._config = self._load_config_safe()
        self._sink: TraceSinkPort | None = None
        self._sink_url: str | None = None
        self._instance_synced = False
        self._synced_events = 0
        self._synced_runs = 0
        self._synced_genomes = 0
        self._synced_verdicts = 0
        self._last_sync_at_ms: int | None = None
        self._last_error: str | None = None
        self._backoff_seconds = 0.0
        self._next_retry_monotonic = 0.0

        self._unsubscribe = bus.subscribe(self._on_bus_event)
        if self.enabled:
            self._ensure_worker_started()

    def _load_config_safe(self) -> NeonConfig:
        try:
            return self._user_config.load().neon
        except Exception:
            return NeonConfig()

    @property
    def enabled(self) -> bool:
        with self._lock:
            if self._env_sync_override is not None:
                return self._env_sync_override
            return self._config.enabled

    @property
    def host_label(self) -> str:
        with self._lock:
            return self._config.instance_label or platform.node() or "localhost"

    @property
    def instance_id(self) -> str:
        return _instance_id(self.host_label, self._state_dir)

    def _active_url(self) -> str | None:
        raw = self._database_url_provider()
        if raw is None:
            return None
        stripped = raw.strip()
        return stripped if stripped else None

    def _sink_id_for_cursors(self) -> str:
        with self._lock:
            return self._sink.sink_id if self._sink is not None else "neon"

    def _ensure_worker_started(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="swarmhd-telemetry-sync",
                daemon=True,
            )
            self._worker.start()

    def _on_bus_event(self, event: Event) -> None:
        del event
        if not self.enabled:
            return
        with self._lock:
            self._dirty = True
        self._wakeup.set()

    def _worker_loop(self) -> None:
        while not self._closed.is_set():
            if not self.enabled:
                self._wakeup.wait(timeout=5.0)
                self._wakeup.clear()
                continue
            now = time.monotonic()
            with self._lock:
                wait_for = max(0.0, self._next_retry_monotonic - now)
                interval = self._config.flush_interval_seconds
            if wait_for > 0:
                self._wakeup.wait(timeout=min(wait_for, interval))
                self._wakeup.clear()
                continue
            with self._lock:
                self._dirty = False
            self._wakeup.clear()
            result = self._drain_once(force=False)
            if self._closed.is_set():
                break
            with self._lock:
                retry_wait = max(0.0, self._next_retry_monotonic - time.monotonic())
                dirty = self._dirty
                truncated = self._last_drain_truncated
                interval = self._config.flush_interval_seconds
            if result.error is not None and retry_wait > 0:
                self._wakeup.wait(timeout=min(retry_wait, interval))
            elif truncated or dirty:
                self._wakeup.wait(timeout=interval)
            else:
                # Caught up cleanly: avoid periodic O(N) rescans; wake immediately on new bus
                # events or perform a low-frequency sweep for external ledger.db writers.
                self._wakeup.wait(timeout=max(interval, _IDLE_RESCAN_SECONDS))

    def _get_or_create_sink(self, url: str) -> TraceSinkPort:
        with self._lock:
            if self._sink is not None and self._sink_url == url:
                return self._sink
            if self._sink is not None:
                with contextlib.suppress(Exception):
                    self._sink.close()
            self._sink = self._sink_factory(url, self._config)
            self._sink_url = url
            self._instance_synced = False
            return self._sink

    def _list_run_ids(self) -> tuple[RunId, ...]:
        ids: set[RunId] = set(self._bus.event_log.run_ids())
        if self._storage is not None:
            ids.update(self._storage.list_runs())
        return tuple(sorted(ids, key=str))

    def _load_events_after(self, run_id: RunId, after_seq: int) -> Sequence[Event]:
        if self._storage is not None:
            if self._storage.last_seq(run_id) <= after_seq:
                return ()
            return tuple(self._storage.load_events(run_id, after_seq=after_seq))
        return tuple(self._bus.event_log.events(run_id, after_seq=after_seq))

    def _record_error(self, message: str, *, url: str | None) -> str:
        secrets = (url,) if url else ()
        safe = redact_secrets(message, secrets=secrets)
        with self._lock:
            self._last_error = safe
            self._backoff_seconds = (
                _INITIAL_BACKOFF_SECONDS
                if self._backoff_seconds <= 0
                else min(_MAX_BACKOFF_SECONDS, self._backoff_seconds * 2.0)
            )
            self._next_retry_monotonic = time.monotonic() + self._backoff_seconds
        return safe

    def _drain_once(self, *, force: bool) -> TelemetryFlushResult:
        with self._flush_lock:
            if not self.enabled:
                return TelemetryFlushResult(enabled=False)
            url = self._active_url()
            if url is None:
                err = "SWARMH_NEON_DATABASE_URL is not set"
                with self._lock:
                    self._last_error = err
                return TelemetryFlushResult(enabled=True, error=err)

            events_pushed = 0
            runs_pushed = 0
            genomes_pushed = 0
            verdicts_pushed = 0
            truncated = False
            try:
                sink = self._get_or_create_sink(url)
                sink_id = sink.sink_id
                sink.ensure_schema()
                if not self._instance_synced:
                    sink.upsert_instance(self.instance_id, self.host_label, _now_ms())
                    self._instance_synced = True

                batch_size = self._config.batch_size
                # 1. Stream committed run events in strict seq order.
                for run_id in self._list_run_ids():
                    rid = str(run_id)
                    cursor = self._ledger.get_sync_cursor(sink_id, _STREAM_RUN_EVENTS, rid)
                    last_seq = cursor.last_seq if cursor is not None else 0
                    pending = self._load_events_after(run_id, last_seq)
                    if not pending:
                        continue
                    idx = 0
                    while idx < len(pending):
                        chunk = pending[idx : idx + batch_size]
                        pushed = sink.push_events(rid, chunk)
                        new_seq = chunk[-1].seq
                        self._ledger.upsert_sync_cursor(
                            TelemetrySyncCursorRow(
                                sink_id=sink_id,
                                stream_kind=_STREAM_RUN_EVENTS,
                                stream_key=rid,
                                last_seq=new_seq,
                                updated_at_ms=_now_ms(),
                            )
                        )
                        events_pushed += pushed
                        idx += batch_size
                        if not force:
                            if idx < len(pending):
                                truncated = True
                            break

                # 2. Stream 5D run summaries from ledger.
                for entry in self._ledger.run_entries():
                    rid = entry.run_id
                    cursor = self._ledger.get_sync_cursor(sink_id, _STREAM_RUN_SUMMARY, rid)
                    if cursor is not None and cursor.last_seq >= entry.run.last_seq:
                        continue
                    sink.push_run_summary(_summary_from_entry(entry, self.instance_id))
                    self._ledger.upsert_sync_cursor(
                        TelemetrySyncCursorRow(
                            sink_id=sink_id,
                            stream_kind=_STREAM_RUN_SUMMARY,
                            stream_key=rid,
                            last_seq=entry.run.last_seq,
                            updated_at_ms=_now_ms(),
                        )
                    )
                    runs_pushed += 1

                # 3. Stream RSI genomes.
                for genome in self._ledger.genomes():
                    cursor = self._ledger.get_sync_cursor(
                        sink_id, _STREAM_RSI_GENOME, genome.genome_id
                    )
                    if cursor is not None and cursor.last_seq >= genome.updated_at_ms:
                        continue
                    sink.push_genome(
                        genome_id=genome.genome_id,
                        parent_genome_id=genome.parent_genome_id,
                        stage=genome.stage,
                        environment_fingerprint=genome.environment_fingerprint,
                        spec_json=genome.spec_json,
                        updated_at_ms=genome.updated_at_ms,
                    )
                    self._ledger.upsert_sync_cursor(
                        TelemetrySyncCursorRow(
                            sink_id=sink_id,
                            stream_kind=_STREAM_RSI_GENOME,
                            stream_key=genome.genome_id,
                            last_seq=genome.updated_at_ms,
                            updated_at_ms=_now_ms(),
                        )
                    )
                    genomes_pushed += 1

                # 4. Stream RSI meta verdicts.
                for verdict in self._ledger.meta_verdicts():
                    cursor = self._ledger.get_sync_cursor(
                        sink_id, _STREAM_RSI_VERDICT, verdict.verdict_id
                    )
                    if cursor is not None and cursor.last_seq >= verdict.created_at_ms:
                        continue
                    sink.push_verdict(
                        verdict_id=verdict.verdict_id,
                        genome_id=verdict.genome_id,
                        incumbent_genome_id=verdict.incumbent_genome_id,
                        tier=verdict.tier,
                        accepted=verdict.accepted,
                        rejection_reason=verdict.rejection_reason,
                        pareto_json=verdict.pareto_json,
                        created_at_ms=verdict.created_at_ms,
                    )
                    self._ledger.upsert_sync_cursor(
                        TelemetrySyncCursorRow(
                            sink_id=sink_id,
                            stream_kind=_STREAM_RSI_VERDICT,
                            stream_key=verdict.verdict_id,
                            last_seq=verdict.created_at_ms,
                            updated_at_ms=_now_ms(),
                        )
                    )
                    verdicts_pushed += 1

            except (TraceSinkError, ValueError, OSError) as exc:
                safe_err = self._record_error(str(exc), url=url)
                return TelemetryFlushResult(
                    enabled=True,
                    events_pushed=events_pushed,
                    runs_pushed=runs_pushed,
                    genomes_pushed=genomes_pushed,
                    verdicts_pushed=verdicts_pushed,
                    error=safe_err,
                )

            with self._lock:
                self._synced_events += events_pushed
                self._synced_runs += runs_pushed
                self._synced_genomes += genomes_pushed
                self._synced_verdicts += verdicts_pushed
                self._last_drain_truncated = truncated
                if events_pushed or runs_pushed or genomes_pushed or verdicts_pushed or force:
                    self._last_sync_at_ms = _now_ms()
                self._last_error = None
                self._backoff_seconds = 0.0
                self._next_retry_monotonic = 0.0
            return TelemetryFlushResult(
                enabled=True,
                events_pushed=events_pushed,
                runs_pushed=runs_pushed,
                genomes_pushed=genomes_pushed,
                verdicts_pushed=verdicts_pushed,
                error=None,
            )

    # -- public wire API -------------------------------------------------------------------

    def _pending_runs_count(self) -> int:
        sink_id = self._sink_id_for_cursors()
        pending = 0
        for run_id in self._list_run_ids():
            rid = str(run_id)
            last_event_seq = (
                self._storage.last_seq(run_id)
                if self._storage is not None
                else self._bus.event_log.last_seq(run_id)
            )
            if last_event_seq <= 0:
                continue
            cursor = self._ledger.get_sync_cursor(sink_id, _STREAM_RUN_EVENTS, rid)
            if cursor is None or cursor.last_seq < last_event_seq:
                pending += 1
        return pending

    def status(self) -> dict[str, Any]:
        with self._lock:
            enabled = self.enabled
            cfg = self._config
            configured = self._active_url() is not None
            sink_kind = (
                self._sink.sink_id if self._sink is not None else ("neon" if enabled else "noop")
            )
            st = TelemetryStatus(
                enabled=enabled,
                configured=configured,
                sink_kind=sink_kind,
                instance_id=self.instance_id,
                host_label=self.host_label,
                batch_size=cfg.batch_size,
                flush_interval_seconds=cfg.flush_interval_seconds,
                pending_runs=self._pending_runs_count(),
                synced_events=self._synced_events,
                synced_runs=self._synced_runs,
                synced_genomes=self._synced_genomes,
                synced_verdicts=self._synced_verdicts,
                last_sync_at_ms=self._last_sync_at_ms,
                last_error=self._last_error,
                backoff_seconds=self._backoff_seconds,
            )
        return st.to_dict()

    def configure(self, params: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            current_user_cfg = self._user_config.load()
            neon = current_user_cfg.neon
            enabled = bool(params["enabled"]) if "enabled" in params else neon.enabled
            batch_size = (
                int(params["batch_size"])
                if params.get("batch_size") is not None
                else neon.batch_size
            )
            flush_interval = (
                float(params["flush_interval_seconds"])
                if params.get("flush_interval_seconds") is not None
                else neon.flush_interval_seconds
            )
            timeout_s = (
                float(params["timeout_seconds"])
                if params.get("timeout_seconds") is not None
                else neon.timeout_seconds
            )
            instance_label = (
                (str(params["instance_label"]).strip() or None)
                if "instance_label" in params
                else neon.instance_label
            )
            updated_neon = NeonConfig(
                enabled=enabled,
                batch_size=batch_size,
                flush_interval_seconds=flush_interval,
                timeout_seconds=timeout_s,
                instance_label=instance_label,
            )
            self._user_config.save(replace(current_user_cfg, neon=updated_neon))
            self._config = updated_neon
            # Explicit runtime configure supersedes any startup env override.
            self._env_sync_override = None
            if not enabled:
                self._last_error = None
                self._backoff_seconds = 0.0
                self._next_retry_monotonic = 0.0
            else:
                self._dirty = True
                self._ensure_worker_started()
                self._wakeup.set()
        return self.status()

    def has_pending_work(self) -> bool:
        """Return True iff telemetry sync is enabled and at least one run has unsynced events."""
        with self._lock:
            if not self.enabled:
                return False
            return self._pending_runs_count() > 0

    def flush(self) -> dict[str, Any]:
        result = self._drain_once(force=True)
        return {
            **result.to_dict(),
            "status": self.status(),
        }

    def close(self) -> None:
        self._closed.set()
        self._unsubscribe()
        self._wakeup.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        with self._lock:
            if self._sink is not None:
                with contextlib.suppress(Exception):
                    self._sink.close()
                self._sink = None


__all__ = ["TelemetrySyncService", "parse_neon_sync_flag"]
