"""In-memory `LedgerPort` for unit, module and integration tests (M10-T1, M12 v2)."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from swarmh.core.domain import (
    LEDGER_PRIMARY_KEYS,
    LEDGER_TABLES,
    CompetenceRow,
    Distillation,
    GenomeRow,
    LessonRow,
    MetaVerdictRow,
    PriorRow,
    PromotionRow,
    ProposalRow,
    RunLedgerEntry,
    StageTransitionRow,
    TelemetrySyncCursorRow,
)


class InMemoryLedgerAdapter:
    """Dict-backed ledger with the exact same semantics as `SqliteLedgerAdapter`."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, RunLedgerEntry] = {}
        self._priors: dict[str, PriorRow] = {}
        self._lessons: dict[str, LessonRow] = {}
        self._competence: dict[tuple[str, str, str, str], CompetenceRow] = {}
        self._promotions: dict[str, PromotionRow] = {}
        self._genomes: dict[str, GenomeRow] = {}
        self._proposals: dict[str, ProposalRow] = {}
        self._meta_verdicts: dict[str, MetaVerdictRow] = {}
        self._stage_transitions: dict[str, StageTransitionRow] = {}
        self._sync_cursors: dict[tuple[str, str, str], TelemetrySyncCursorRow] = {}

    # -- runs ------------------------------------------------------------------------------

    def upsert_run(self, entry: RunLedgerEntry) -> None:
        with self._lock:
            self._runs[entry.run_id] = entry

    def get_run(self, run_id: str) -> RunLedgerEntry | None:
        with self._lock:
            return self._runs.get(run_id)

    def run_entries(self, *, task_category: str | None = None) -> Sequence[RunLedgerEntry]:
        with self._lock:
            entries = [
                e
                for e in self._runs.values()
                if task_category is None or e.run.task_category == task_category
            ]
        return tuple(sorted(entries, key=lambda e: (e.run.created_at_ms, e.run_id)))

    def categories(self) -> Sequence[str]:
        with self._lock:
            return tuple(sorted({e.run.task_category for e in self._runs.values()}))

    # -- distillation ----------------------------------------------------------------------

    def _promoted(self, kind: str, ref_id: str) -> bool:
        return any(p.kind == kind and p.ref_id == ref_id for p in self._promotions.values())

    def replace_distillation(self, distillation: Distillation) -> None:
        cat = distillation.task_category
        with self._lock:
            old_lessons = {k: v for k, v in self._lessons.items() if v.task_category == cat}
            self._priors = {k: v for k, v in self._priors.items() if v.task_category != cat}
            self._lessons = {k: v for k, v in self._lessons.items() if v.task_category != cat}
            self._competence = {k: v for k, v in self._competence.items() if v.task_category != cat}
            for prior in distillation.priors:
                self._priors[prior.prior_id] = replace(
                    prior, promoted=self._promoted("prior", prior.prior_id)
                )
            for lesson in distillation.lessons:
                kept = old_lessons.get(lesson.lesson_id)
                self._lessons[lesson.lesson_id] = replace(
                    lesson,
                    times_retrieved=kept.times_retrieved if kept is not None else 0,
                    promoted=self._promoted("lesson", lesson.lesson_id),
                )
            for row in distillation.competence:
                self._competence[
                    (row.task_category, row.harness_id, row.model_id, row.effort_tier)
                ] = row

    def priors(self, *, task_category: str | None = None) -> Sequence[PriorRow]:
        with self._lock:
            rows = [
                p
                for p in self._priors.values()
                if task_category is None or p.task_category == task_category
            ]
        return tuple(sorted(rows, key=lambda r: r.prior_id))

    def lessons(self, *, task_category: str | None = None) -> Sequence[LessonRow]:
        with self._lock:
            rows = [
                le
                for le in self._lessons.values()
                if task_category is None or le.task_category == task_category
            ]
        return tuple(sorted(rows, key=lambda r: r.lesson_id))

    def competence(self, *, task_category: str | None = None) -> Sequence[CompetenceRow]:
        with self._lock:
            rows = [
                c
                for c in self._competence.values()
                if task_category is None or c.task_category == task_category
            ]
        return tuple(
            sorted(rows, key=lambda r: (r.task_category, r.harness_id, r.model_id, r.effort_tier))
        )

    def record_retrieval(self, lesson_ids: Sequence[str]) -> None:
        with self._lock:
            for lid in lesson_ids:
                row = self._lessons.get(lid)
                if row is not None:
                    self._lessons[lid] = replace(row, times_retrieved=row.times_retrieved + 1)

    def record_promotion(self, promotion: PromotionRow) -> None:
        with self._lock:
            self._promotions[promotion.promotion_id] = promotion
            if promotion.kind == "prior" and promotion.ref_id in self._priors:
                self._priors[promotion.ref_id] = replace(
                    self._priors[promotion.ref_id], promoted=True
                )
            if promotion.kind == "lesson" and promotion.ref_id in self._lessons:
                self._lessons[promotion.ref_id] = replace(
                    self._lessons[promotion.ref_id], promoted=True
                )

    def promotions(self) -> Sequence[PromotionRow]:
        with self._lock:
            return tuple(self._promotions[k] for k in sorted(self._promotions))

    # -- v2 RSI genome, verdict, transition, and telemetry cursor tables -------------------

    def upsert_genome(self, genome: GenomeRow) -> None:
        with self._lock:
            self._genomes[genome.genome_id] = genome

    def get_genome(self, genome_id: str) -> GenomeRow | None:
        with self._lock:
            return self._genomes.get(genome_id)

    def genomes(
        self, *, stage: str | None = None, task_category: str | None = None
    ) -> Sequence[GenomeRow]:
        with self._lock:
            rows = [
                g
                for g in self._genomes.values()
                if (stage is None or g.stage == stage)
                and (task_category is None or g.task_category == task_category)
            ]
        return tuple(sorted(rows, key=lambda r: r.genome_id))

    def record_proposal(self, proposal: ProposalRow) -> None:
        with self._lock:
            self._proposals[proposal.proposal_id] = proposal

    def proposals(self, *, task_category: str | None = None) -> Sequence[ProposalRow]:
        with self._lock:
            rows = [
                p
                for p in self._proposals.values()
                if task_category is None or p.task_category == task_category
            ]
        return tuple(sorted(rows, key=lambda r: r.proposal_id))

    def record_meta_verdict(self, verdict: MetaVerdictRow) -> None:
        with self._lock:
            self._meta_verdicts[verdict.verdict_id] = verdict

    def meta_verdicts(self, *, genome_id: str | None = None) -> Sequence[MetaVerdictRow]:
        with self._lock:
            rows = [
                v
                for v in self._meta_verdicts.values()
                if genome_id is None or v.genome_id == genome_id
            ]
        return tuple(sorted(rows, key=lambda r: r.verdict_id))

    def record_stage_transition(self, transition: StageTransitionRow) -> None:
        with self._lock:
            self._stage_transitions[transition.transition_id] = transition

    def stage_transitions(self, *, genome_id: str | None = None) -> Sequence[StageTransitionRow]:
        with self._lock:
            rows = [
                t
                for t in self._stage_transitions.values()
                if genome_id is None or t.genome_id == genome_id
            ]
        return tuple(sorted(rows, key=lambda r: r.transition_id))

    def get_sync_cursor(
        self, sink_id: str, stream_kind: str, stream_key: str
    ) -> TelemetrySyncCursorRow | None:
        with self._lock:
            return self._sync_cursors.get((sink_id, stream_kind, stream_key))

    def upsert_sync_cursor(self, cursor: TelemetrySyncCursorRow) -> None:
        with self._lock:
            self._sync_cursors[(cursor.sink_id, cursor.stream_kind, cursor.stream_key)] = cursor

    def sync_cursors(self, sink_id: str) -> Sequence[TelemetrySyncCursorRow]:
        with self._lock:
            rows = [c for c in self._sync_cursors.values() if c.sink_id == sink_id]
        return tuple(sorted(rows, key=lambda r: (r.sink_id, r.stream_kind, r.stream_key)))

    # -- export ----------------------------------------------------------------------------

    def table_rows(self, table: str) -> Sequence[Mapping[str, Any]]:
        if table not in LEDGER_TABLES:
            msg = f"unknown ledger table '{table}'"
            raise KeyError(msg)
        with self._lock:
            entries = list(self._runs.values())
            rows: list[dict[str, Any]]
            if table == "runs":
                rows = [e.run.to_row() for e in entries]
            elif table == "agent_pairings":
                rows = [p.to_row() for e in entries for p in e.pairings]
            elif table == "phase_trajectories":
                rows = [p.to_row() for e in entries for p in e.phases]
            elif table == "evaluations":
                rows = [v.to_row() for e in entries for v in e.evaluations]
            elif table == "rsi_adoptions":
                rows = [a.to_row() for e in entries for a in e.adoptions]
            elif table == "rsi_priors":
                rows = [p.to_row() for p in self._priors.values()]
            elif table == "rsi_lessons":
                rows = [le.to_row() for le in self._lessons.values()]
            elif table == "competence":
                rows = [c.to_row() for c in self._competence.values()]
            elif table == "rsi_promotions":
                rows = [p.to_row() for p in self._promotions.values()]
            elif table == "rsi_genomes":
                rows = [g.to_row() for g in self._genomes.values()]
            elif table == "rsi_proposals":
                rows = [p.to_row() for p in self._proposals.values()]
            elif table == "rsi_meta_verdicts":
                rows = [v.to_row() for v in self._meta_verdicts.values()]
            elif table == "rsi_stage_transitions":
                rows = [t.to_row() for t in self._stage_transitions.values()]
            else:
                rows = [c.to_row() for c in self._sync_cursors.values()]
        keys = LEDGER_PRIMARY_KEYS[table]
        return tuple(sorted(rows, key=lambda r: tuple(r[k] for k in keys)))

    def close(self) -> None:
        return None


__all__ = ["InMemoryLedgerAdapter"]
