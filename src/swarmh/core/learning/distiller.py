"""Trajectory distiller: priors, competence tables and lessons from verified runs (M10-T2).

arch §13.5: "A post-run trajectory distiller computes per-phase marginal score_delta /
cost_delta, updates priors and (model x harness) competence tables, and extracts a small number
of lessons only when backed by a verified evaluation transition. It never stores unverified
agent opinion."

How that is enforced here:
- Inputs are ledger rows only, and the run registry puts a score in a row only when an
  independent `evaluation.completed` produced it (see `registry.py`).
- A phase counts as evidence only if it has `score_delta`, every id in its `verified_eval_ids`
  is an evaluation row of the same run from that phase or an earlier one, and its
  `score_after` is reproducible from what those evaluations recorded (M10-check N1). Rows
  that fail this are counted in `DistillationReport.rejected_phases` and never reach a prior
  or a lesson.
- Lesson text is generated from numbers and ids. No agent-written text (summaries, posts,
  messages, rationales) is ever copied into a lesson.
- Competence "wins" count only verified passes: the pairing contributed to the selected
  candidate and the run's selected artifact was independently verified to meet constraints.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from swarmh.core.domain import (
    CompetenceRow,
    Distillation,
    EvaluationRow,
    LedgerPort,
    LessonRow,
    PhaseRow,
    PriorRow,
    RunLedgerEntry,
)
from swarmh.core.learning.registry import SCORE_KEY


@dataclass(frozen=True, slots=True)
class DistillerConfig:
    """Evidence thresholds. Defaults are conservative: two runs before a prior exists."""

    min_support: int = 2
    lesson_min_delta: float = 0.05
    max_lessons_per_category: int = 20
    z: float = 1.96

    def __post_init__(self) -> None:
        if self.min_support < 1:
            msg = "min_support must be >= 1"
            raise ValueError(msg)
        if self.max_lessons_per_category < 0:
            msg = "max_lessons_per_category must be >= 0"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PhaseMarginal:
    """Per-phase marginal value: verified score gained per dollar spent in that phase."""

    run_id: str
    phase_index: int
    context_condition: str
    transition: str
    score_delta: float
    cost_delta_usd: float
    marginal: float | None  # score_delta / cost_delta_usd; None when the phase cost nothing

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "phase_index": self.phase_index,
            "context_condition": self.context_condition,
            "transition": self.transition,
            "score_delta": self.score_delta,
            "cost_delta_usd": self.cost_delta_usd,
            "marginal": self.marginal,
        }


@dataclass(frozen=True, slots=True)
class DistillationReport:
    distillation: Distillation
    marginals: tuple[PhaseMarginal, ...] = ()
    runs: int = 0
    verified_phases: int = 0
    rejected_phases: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        d = self.distillation
        return {
            "task_category": d.task_category,
            "runs": self.runs,
            "verified_phases": self.verified_phases,
            "rejected_phases": list(self.rejected_phases),
            "priors": [p.to_row() for p in d.priors],
            "lessons": [le.to_row() for le in d.lessons],
            "competence": [c.to_row() for c in d.competence],
            "marginals": [m.to_dict() for m in self.marginals],
        }


def _digest(*parts: object) -> str:
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def prior_id(task_category: str, context: str, transition: str) -> str:
    """Content-addressed: the same evidence key always has the same id across ledgers."""
    return f"prior:{_digest(task_category, context, transition)}"


def lesson_id(run_id: str, phase_index: int, transition: str) -> str:
    return f"lesson:{_digest(run_id, phase_index, transition)}"


_SCORE_TOLERANCE = 1e-9


def evaluation_outcomes(row: EvaluationRow) -> tuple[float, ...] | None:
    """The deliverable values one evaluation row can justify, or None if it is unreadable.

    Mirrors the registry's scoring of a candidate: its composite when its constraints were met
    and no protected path was violated, 0.0 when it shipped failing.
    """
    try:
        data = json.loads(row.result_json)
    except (TypeError, ValueError):
        return None
    artifact = data.get("artifact") if isinstance(data, dict) else None
    if not isinstance(artifact, dict):
        return None
    scores = artifact.get("scores")
    if not isinstance(scores, dict):
        return None
    constraints = artifact.get("constraints_satisfied")
    violations = artifact.get("protected_path_violations")
    values: list[float] = []
    for cid, cand in scores.items():
        if not isinstance(cand, dict) or not isinstance(cand.get(SCORE_KEY), int | float):
            continue
        ok = bool(constraints.get(cid, False)) if isinstance(constraints, dict) else False
        if isinstance(violations, dict) and violations.get(cid):
            ok = False
        values.append(float(cand[SCORE_KEY]) if ok else 0.0)
    return tuple(values)


def is_verified_phase(entry: RunLedgerEntry, phase: PhaseRow) -> bool:
    """A phase is evidence iff its delta is backed by, and consistent with, its own evaluations.

    1. It has a delta and cites at least one evaluation (`verified_eval_ids`).
    2. Every cited id is an evaluation row of this run, completed in this phase or an earlier
       one (the evaluation that scored a selection accepted here may predate the phase).
    3. `score_after` is reproducible from those rows: it equals a value one of them recorded
       for a candidate (0.0 for a constraint-failing one), or is unchanged from `score_before`.
       Ids that exist but recorded something else (a tampered or desynchronised row) fail
       (M10-check N1).

    Negative evidence counts too: a phase whose decision shipped a constraint-failing artifact
    has a verified (negative) delta, and priors must learn from it.
    """
    after = phase.score_after
    if phase.score_delta is None or after is None:
        return False
    eval_ids = set(phase.eval_ids())
    by_id = {e.eval_id: e for e in entry.evaluations}
    if not eval_ids or not eval_ids <= by_id.keys():
        return False
    cited = [by_id[i] for i in sorted(eval_ids)]
    if any(e.phase_index > phase.phase_index for e in cited):
        return False
    before = phase.score_before if phase.score_before is not None else 0.0
    if abs(phase.score_delta - (after - before)) > _SCORE_TOLERANCE:
        return False
    if phase.score_before is not None and abs(after - phase.score_before) <= _SCORE_TOLERANCE:
        return True
    for row in cited:
        values = evaluation_outcomes(row)
        if values is None:
            return False
        if any(abs(after - v) <= _SCORE_TOLERANCE for v in values):
            return True
    return False


def _r(value: float) -> float:
    return round(value, 10)


def _priors(
    category: str,
    samples: dict[tuple[str, str], dict[str, list[tuple[float, float]]]],
    config: DistillerConfig,
) -> tuple[PriorRow, ...]:
    out: list[PriorRow] = []
    for (context, transition), by_run in sorted(samples.items()):
        if len(by_run) < config.min_support:
            continue
        # One sample per run: a run that repeated the same transition is averaged first.
        per_run = [
            (
                statistics.fmean(d for d, _ in vals),
                statistics.fmean(c for _, c in vals),
            )
            for _, vals in sorted(by_run.items())
        ]
        deltas = [d for d, _ in per_run]
        costs = [c for _, c in per_run]
        n = len(per_run)
        mean_delta = statistics.fmean(deltas)
        mean_cost = statistics.fmean(costs)
        spread = statistics.stdev(deltas) if n >= 2 else abs(mean_delta)
        ci = config.z * spread / math.sqrt(n)
        out.append(
            PriorRow(
                prior_id=prior_id(category, context, transition),
                task_category=category,
                context_condition=context,
                recommended_transition=transition,
                supporting_runs=n,
                mean_score_delta=_r(mean_delta),
                mean_cost_usd=_r(mean_cost),
                confidence_interval=_r(ci),
                score_per_usd=_r(mean_delta / mean_cost) if mean_cost > 0 else None,
                evidence_run_ids=json.dumps(sorted(by_run)),
                promoted=False,
            )
        )
    return tuple(sorted(out, key=lambda p: p.prior_id))


def _competence(category: str, entries: Sequence[RunLedgerEntry]) -> tuple[CompetenceRow, ...]:
    acc: dict[tuple[str, str, str], dict[str, float]] = defaultdict(
        lambda: {
            "runs": 0,
            "candidates": 0,
            "verified_runs": 0,
            "wins": 0,
            "tokens": 0,
            "cost": 0.0,
            "score_sum": 0.0,
        }
    )
    for entry in entries:
        seen: set[tuple[str, str, str]] = set()
        for pr in entry.pairings:
            effort = pr.effort_tier if pr.effort_tier not in (None, "") else "default"
            key = (pr.harness_id, pr.model_id, effort)
            a = acc[key]
            a["candidates"] += pr.candidates_submitted
            a["tokens"] += pr.tokens_used
            a["cost"] = _r(a["cost"] + pr.cost_usd)
            if key in seen:  # runs/score count once per run per (harness, model, effort)
                continue
            seen.add(key)
            a["runs"] += 1
            verified = entry.run.verified and entry.run.final_best_score is not None
            if verified:
                a["verified_runs"] += 1
                a["score_sum"] += float(entry.run.final_best_score or 0.0)
        winners = {
            (pr.harness_id, pr.model_id, pr.effort_tier or "default")
            for pr in entry.pairings
            if pr.contributed_to_winner
        }
        if entry.run.passed:
            for key in winners:
                acc[key]["wins"] += 1
    rows: list[CompetenceRow] = []
    for (harness, model, effort), a in sorted(acc.items()):
        runs = int(a["runs"])
        vruns = int(a["verified_runs"])
        rows.append(
            CompetenceRow(
                task_category=category,
                harness_id=harness,
                model_id=model,
                effort_tier=effort,
                runs=runs,
                candidates=int(a["candidates"]),
                verified_runs=vruns,
                wins=int(a["wins"]),
                mean_score=_r(a["score_sum"] / vruns) if vruns else None,
                total_tokens=int(a["tokens"]),
                total_cost_usd=_r(a["cost"]),
                win_rate=_r(a["wins"] / runs) if runs else 0.0,
            )
        )
    return tuple(rows)


def _lift(lid: str, entries: Sequence[RunLedgerEntry]) -> float:
    """Mean verified final score of runs that adopted the lesson minus runs that adopted none."""
    adopters = [
        e.run.final_best_score or 0.0
        for e in entries
        if e.run.verified and any(a.kind == "lesson" and a.ref_id == lid for a in e.adoptions)
    ]
    cold = [e.run.final_best_score or 0.0 for e in entries if e.run.verified and not e.adoptions]
    if not adopters or not cold:
        return 0.0
    return _r(statistics.fmean(adopters) - statistics.fmean(cold))


def _lessons(
    category: str,
    candidates: list[tuple[RunLedgerEntry, PhaseRow]],
    entries: Sequence[RunLedgerEntry],
    config: DistillerConfig,
) -> tuple[LessonRow, ...]:
    ranked = sorted(
        candidates,
        key=lambda ep: (-(ep[1].score_delta or 0.0), ep[0].run_id, ep[1].phase_index),
    )[: config.max_lessons_per_category]
    out: list[LessonRow] = []
    for entry, ph in ranked:
        transition = ph.signature
        lid = lesson_id(entry.run_id, ph.phase_index, transition)
        eval_ids = list(ph.eval_ids())
        evaluators = sorted({e.evaluator_id for e in entry.evaluations if e.eval_id in eval_ids})
        before = ph.score_before if ph.score_before is not None else 0.0
        after = float(ph.score_after or 0.0)
        delta = float(ph.score_delta or 0.0)
        statement = (
            f"For {category} tasks, running {transition} after {ph.context_condition} "
            f"(trigger {ph.entry_trigger}) raised the independently verified score "
            f"{before:.3f} -> {after:.3f} (+{delta:.3f}) for ${ph.cost_delta_usd:.4f}."
        )
        basis = {
            "run_id": entry.run_id,
            "phase_index": ph.phase_index,
            "eval_ids": eval_ids,
            "evaluator_ids": evaluators,
            "score_before": ph.score_before,
            "score_after": ph.score_after,
            "score_delta": ph.score_delta,
        }
        out.append(
            LessonRow(
                lesson_id=lid,
                source_run_id=entry.run_id,
                task_category=category,
                scope=f"{category}:{ph.context_condition}->{transition}",
                statement=statement,
                verification_basis=json.dumps(basis, sort_keys=True),
                times_retrieved=0,
                empirical_lift=_lift(lid, entries),
                promoted=False,
            )
        )
    return tuple(sorted(out, key=lambda le: le.lesson_id))


def distill_entries(
    task_category: str,
    entries: Sequence[RunLedgerEntry],
    config: DistillerConfig | None = None,
) -> DistillationReport:
    """Pure distillation of one category's runs into priors, lessons and competence rows."""
    cfg = config if config is not None else DistillerConfig()
    in_cat = sorted(
        (e for e in entries if e.run.task_category == task_category),
        key=lambda e: (e.run.created_at_ms, e.run_id),
    )
    samples: dict[tuple[str, str], dict[str, list[tuple[float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    marginals: list[PhaseMarginal] = []
    lesson_candidates: list[tuple[RunLedgerEntry, PhaseRow]] = []
    rejected: list[str] = []
    verified_phases = 0
    for entry in in_cat:
        if entry.run.finished_at_ms is None:
            continue  # only finished runs teach anything
        for ph in entry.phases:
            if ph.score_delta is None:
                continue
            if not is_verified_phase(entry, ph):
                rejected.append(f"{entry.run_id}#{ph.phase_index}")
                continue
            verified_phases += 1
            delta = float(ph.score_delta)
            cost = float(ph.cost_delta_usd)
            samples[(ph.context_condition, ph.signature)][entry.run_id].append((delta, cost))
            marginals.append(
                PhaseMarginal(
                    run_id=entry.run_id,
                    phase_index=ph.phase_index,
                    context_condition=ph.context_condition,
                    transition=ph.signature,
                    score_delta=delta,
                    cost_delta_usd=cost,
                    marginal=_r(delta / cost) if cost > 0 else None,
                )
            )
            if delta >= cfg.lesson_min_delta:
                lesson_candidates.append((entry, ph))
    finished = [e for e in in_cat if e.run.finished_at_ms is not None]
    distillation = Distillation(
        task_category=task_category,
        priors=_priors(task_category, samples, cfg),
        lessons=_lessons(task_category, lesson_candidates, finished, cfg),
        competence=_competence(task_category, finished),
    )
    return DistillationReport(
        distillation=distillation,
        marginals=tuple(marginals),
        runs=len(finished),
        verified_phases=verified_phases,
        rejected_phases=tuple(rejected),
    )


class TrajectoryDistiller:
    """Recomputes a category's derived rows from the ledger and writes them back atomically.

    Distillation is a full recompute, not an incremental update: it is cheap at ledger scale,
    and it makes the derived tables a pure function of the run rows (idempotent, reproducible).
    """

    def __init__(self, ledger: LedgerPort, config: DistillerConfig | None = None) -> None:
        self._ledger = ledger
        self._config = config if config is not None else DistillerConfig()

    @property
    def config(self) -> DistillerConfig:
        return self._config

    def distill(self, task_category: str) -> DistillationReport:
        report = distill_entries(
            task_category, self._ledger.run_entries(task_category=task_category), self._config
        )
        self._ledger.replace_distillation(report.distillation)
        return report

    def distill_all(self) -> tuple[DistillationReport, ...]:
        return tuple(self.distill(cat) for cat in self._ledger.categories())


__all__ = [
    "DistillationReport",
    "DistillerConfig",
    "PhaseMarginal",
    "TrajectoryDistiller",
    "distill_entries",
    "evaluation_outcomes",
    "is_verified_phase",
    "lesson_id",
    "prior_id",
]
