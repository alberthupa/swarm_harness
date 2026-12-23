"""Learning wiring for swarmhd: post-run ingest + distill, intake advisor, ledger queries (M10).

`LearningService` is composition-root glue. It owns no learning logic (that is
`core.learning`); it connects the bus's post-commit stream to the run registry and
distiller, and hands the retriever to the control plane as its `IntakeAdvisorPort`.

The ledger is derived data. Ingest runs strictly *after* the terminal events are committed
and never writes to a run's event log, so a ledger failure can never change a run. Failures
are kept in `last_error` and reported through `ledger.status`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from swarmh.adapters.export_tabular import table_writer
from swarmh.core.domain import (
    LEDGER_SCHEMA_VERSION,
    LEDGER_TABLES,
    Actor,
    ActorKind,
    AdviceRequest,
    Event,
    LedgerPort,
    RunId,
)
from swarmh.core.kernel import CommandBus
from swarmh.core.learning import (
    DistillationReport,
    DistillerConfig,
    GenomeLifecycleManager,
    LiveDriftConfig,
    PriorRetriever,
    RetrievalConfig,
    RunRegistry,
    TrajectoryDistiller,
    aggregate_failure_clusters,
    build_rsi_frontier,
    build_rsi_memory_lookup,
    check_environment_drift,
    check_live_performance_drift,
    dry_run_validate_genome,
    export_ledger,
    redact_ledger_rows_for_actor,
)


@dataclass(frozen=True, slots=True)
class LearningConfig:
    distiller: DistillerConfig = field(default_factory=DistillerConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    live_drift: LiveDriftConfig = field(default_factory=LiveDriftConfig)
    auto_ingest: bool = True


class _BusEventSource:
    """`EventSource` over the in-process event log (used when the bus has no storage)."""

    def __init__(self, bus: CommandBus) -> None:
        self._bus = bus

    def load_events(self, run_id: RunId) -> Sequence[Event]:
        return tuple(self._bus.event_log.events(run_id))

    def list_runs(self) -> Sequence[RunId]:
        return tuple(self._bus.event_log.run_ids())


class LearningService:
    def __init__(
        self,
        bus: CommandBus,
        ledger: LedgerPort,
        *,
        config: LearningConfig | None = None,
        event_source: Any = None,
    ) -> None:
        self._bus = bus
        self._ledger = ledger
        self._config = config if config is not None else LearningConfig()
        self._registry = RunRegistry(
            event_source if event_source is not None else _BusEventSource(bus), ledger
        )
        self._distiller = TrajectoryDistiller(ledger, self._config.distiller)
        self._retriever = PriorRetriever(ledger, self._config.retrieval)
        self._lifecycle = GenomeLifecycleManager(ledger)
        self._lock = threading.Lock()
        self.last_error: str | None = None
        self.ingested: list[str] = []
        self._unsubscribe: Callable[[], None] | None = (
            bus.subscribe(self._on_event) if self._config.auto_ingest else None
        )

    @property
    def ledger(self) -> LedgerPort:
        return self._ledger

    @property
    def retriever(self) -> PriorRetriever:
        return self._retriever

    @property
    def distiller(self) -> TrajectoryDistiller:
        return self._distiller

    @property
    def registry(self) -> RunRegistry:
        return self._registry

    @property
    def lifecycle(self) -> GenomeLifecycleManager:
        return self._lifecycle

    def check_environment_drift(
        self,
        *,
        active_harnesses: Mapping[str, str],
        active_models: Sequence[str] = (),
        active_environment_fingerprint: str | None = None,
        task_category: str | None = None,
    ) -> int:
        """Demote any `promoted_default` genome whose harness/model stamp drifted -> `canary`."""
        with self._lock:
            transitions = check_environment_drift(
                self._ledger,
                self._lifecycle,
                active_harnesses=active_harnesses,
                active_models=active_models,
                active_environment_fingerprint=active_environment_fingerprint,
                task_category=task_category,
            )
            return len(transitions)

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    # -- post-run pipeline -----------------------------------------------------------------

    def _on_event(self, event: Event) -> None:
        if event.type != "run.terminated":
            return
        try:
            self.ingest(event.run_id)
        except Exception as exc:  # derived data must never break the bus
            self.last_error = f"ingest {event.run_id}: {type(exc).__name__}: {exc}"

    def ingest(self, run_id: RunId) -> DistillationReport | None:
        """Ingest one finished run, re-distill its category, and check live genome drift."""
        with self._lock:
            entry = self._registry.ingest(run_id)
            if entry is None:
                return None
            self.ingested.append(entry.run_id)
            report = self._distiller.distill(entry.run.task_category)
            if entry.run.genome_id:
                check_live_performance_drift(
                    self._ledger,
                    self._lifecycle,
                    genome_id=entry.run.genome_id,
                    task_category=entry.run.task_category,
                    config=self._config.live_drift,
                )
            return report

    def rebuild(self) -> dict[str, Any]:
        """Re-ingest every finished run from the event store, then distill every category."""
        with self._lock:
            entries = self._registry.ingest_all()
            reports = self._distiller.distill_all()
        return {
            "ingested": [e.run_id for e in entries],
            "categories": [r.distillation.task_category for r in reports],
        }

    def distill(self, task_category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            reports = (
                (self._distiller.distill(task_category),)
                if task_category is not None
                else self._distiller.distill_all()
            )
        return [r.to_dict() for r in reports]

    # -- queries ---------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "runs": len(self._ledger.table_rows("runs")),
            "categories": list(self._ledger.categories()),
            "priors": len(self._ledger.priors()),
            "lessons": len(self._ledger.lessons()),
            "promotions": len(self._ledger.promotions()),
            "last_error": self.last_error,
            "exploration_rate": self._config.retrieval.exploration_rate,
        }

    def query(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        table = str(params.get("table", "runs"))
        if table not in LEDGER_TABLES:
            msg = f"unknown ledger table '{table}' (one of {', '.join(LEDGER_TABLES)})"
            raise ValueError(msg)
        rows = list(self._ledger.table_rows(table))
        for key in ("task_category", "run_id"):
            if params.get(key) is not None:
                rows = [r for r in rows if r.get(key) == params[key]]
        limit = params.get("limit")
        if limit is not None:
            rows = rows[: max(0, int(limit))]
        actor_kind = actor.kind if actor is not None else ActorKind.USER
        quarantined_ids = self._quarantined_run_ids()
        sanitized = redact_ledger_rows_for_actor(
            table,
            rows,
            actor_kind,
            quarantined_run_ids=quarantined_ids,
        )
        return {
            "table": table,
            "columns": [c.name for c in LEDGER_TABLES[table]],
            "rows": sanitized,
        }

    def _quarantined_run_ids(self) -> frozenset[str]:
        found: set[str] = set()
        for run_id in self._bus.event_log.run_ids():
            for ev in self._bus.event_log.events(run_id):
                if ev.type == "run.created":
                    raw_meta = ev.payload.get("metadata")
                    if isinstance(raw_meta, Mapping) and bool(raw_meta.get("quarantined", False)):
                        found.add(str(run_id))
                    break
        return frozenset(found)

    def export(self, params: Mapping[str, Any]) -> dict[str, Any]:
        out_dir = params.get("out_dir")
        if not out_dir:
            msg = "ledger.export needs 'out_dir'"
            raise ValueError(msg)
        fmt = str(params.get("format", "csv"))
        raw_tables = params.get("tables")
        tables = [str(t) for t in raw_tables] if isinstance(raw_tables, list) else None
        written = export_ledger(self._ledger, table_writer(fmt), Path(str(out_dir)), tables=tables)
        return {"format": fmt, "files": written}

    def advise_preview(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """What intake would be offered for an aim (read-only: retrievals are not counted)."""
        preview = PriorRetriever(
            self._ledger,
            RetrievalConfig(
                exploration_rate=self._config.retrieval.exploration_rate,
                top_k_priors=self._config.retrieval.top_k_priors,
                top_k_lessons=self._config.retrieval.top_k_lessons,
                min_support=self._config.retrieval.min_support,
                record_retrievals=False,
            ),
        )
        advice = preview.advise(
            AdviceRequest(
                run_id=RunId(str(params.get("run_id", "preview"))),
                aim=str(params.get("aim", "")),
                task_category=(
                    str(params["task_category"]) if params.get("task_category") else None
                ),
                seed=int(params.get("seed", 0) or 0),
            )
        )
        return advice.to_dict()

    def wire_methods(self) -> dict[str, Callable[[Mapping[str, Any]], Any]]:
        """JSON-RPC methods swarmhd exposes for the ledger (read + export + rebuild)."""
        return {
            "ledger.status": lambda _p: self.status(),
            "ledger.query": self.query,
            "ledger.export": self.export,
            "ledger.rebuild": lambda _p: self.rebuild(),
            "ledger.distill": lambda p: {
                "reports": self.distill(str(p["task_category"]) if p.get("task_category") else None)
            },
            "ledger.advise": self.advise_preview,
        }

    # -- RSI proposer & frontier read/control queries (M17) --------------------------------

    def failure_clusters(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        del actor  # quarantined holdouts are always excluded from failure clusters
        cat = str(params["task_category"]) if params.get("task_category") else None
        limit = int(params.get("limit", 20) or 20)
        clusters = aggregate_failure_clusters(
            self._ledger,
            task_category=cat,
            quarantined_run_ids=self._quarantined_run_ids(),
            limit=limit,
        )
        return {"task_category": cat, "clusters": clusters}

    def memory_lookup(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        cat = str(params["task_category"]) if params.get("task_category") else None
        limit = int(params.get("limit", 50) or 50)
        actor_kind = actor.kind if actor is not None else ActorKind.SWARM_AGENT
        return build_rsi_memory_lookup(
            self._ledger,
            task_category=cat,
            actor_kind=actor_kind,
            quarantined_run_ids=self._quarantined_run_ids(),
            limit=limit,
        )

    def validate_genome(self, params: Mapping[str, Any]) -> dict[str, Any]:
        raw_genome = params.get("genome")
        if not isinstance(raw_genome, Mapping):
            msg = "rsi.validate_genome requires a 'genome' JSON object"
            raise ValueError(msg)
        raw_overlays = params.get("overlay_sources")
        overlays = (
            {str(k): str(v) for k, v in raw_overlays.items()}
            if isinstance(raw_overlays, Mapping)
            else None
        )
        return dry_run_validate_genome(
            self._ledger,
            genome_payload=raw_genome,
            overlay_sources=overlays,
        )

    def rsi_frontier(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        cat = str(params["task_category"]) if params.get("task_category") else None
        actor_kind = actor.kind if actor is not None else ActorKind.USER
        return build_rsi_frontier(
            self._ledger,
            task_category=cat,
            actor_kind=actor_kind,
            quarantined_run_ids=self._quarantined_run_ids(),
        )

    def rsi_status(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        frontier = self.rsi_frontier(params, actor=actor)
        return {
            "categories": frontier["categories"],
            "stage_counts": frontier["stage_counts"],
            "active_by_category": frontier["active_by_category"],
            "genomes_count": len(frontier["genomes"]),
            "frontier_count": len(frontier["frontier"]),
            "negative_memory_count": len(frontier["negative_memory"]),
            "proposals_count": len(self._ledger.proposals()),
            "verdicts_count": len(self._ledger.meta_verdicts()),
        }

    def rsi_genomes(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        del actor
        cat = str(params["task_category"]) if params.get("task_category") else None
        stage = str(params["stage"]) if params.get("stage") else None
        rows = [g.to_row() for g in self._ledger.genomes(stage=stage, task_category=cat)]
        return {"genomes": rows}

    def rsi_verdicts(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        gid = str(params["genome_id"]) if params.get("genome_id") else None
        accepted_param = params.get("accepted")
        accepted_filter = bool(accepted_param) if accepted_param is not None else None
        rows = [
            v.to_row()
            for v in self._ledger.meta_verdicts(genome_id=gid)
            if accepted_filter is None or bool(v.accepted) is accepted_filter
        ]
        actor_kind = actor.kind if actor is not None else ActorKind.USER
        sanitized = redact_ledger_rows_for_actor(
            "rsi_meta_verdicts",
            rows,
            actor_kind,
            quarantined_run_ids=self._quarantined_run_ids(),
        )
        return {"verdicts": sanitized}

    def rsi_rollback(self, params: Mapping[str, Any]) -> dict[str, Any]:
        gid = str(params.get("genome_id") or "").strip()
        if not gid:
            msg = "rsi.rollback requires 'genome_id'"
            raise ValueError(msg)
        reason = str(params.get("reason") or "manual_user_rollback").strip()
        with self._lock:
            rolled, restored = self._lifecycle.rollback_default(gid, reason=reason)
        return {
            "rolled_back": rolled.to_row(),
            "restored": restored.to_row() if restored is not None else None,
        }


__all__ = ["LearningConfig", "LearningService"]
