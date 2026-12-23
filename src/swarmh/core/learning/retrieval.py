"""Prior and lesson retrieval at intake, with an exploration floor (M10-T3, arch §13.5).

"Intake retrieves top priors for the inferred task category while reserving a configurable
exploration probability, so under-sampled pairings and transitions are still tested."

- Priors offered at intake are the category's `start`-context priors (what to run first),
  ranked by the lower confidence bound of their verified score gain, then score per dollar.
- Lessons are ranked promoted-first, then by measured lift, then by their verified delta.
- A promoted prior/lesson (one a bench showed improves verified pass rate or score per dollar)
  is offered in `default` mode; everything else is a `proposal`. Neither is ever applied by the
  retriever: the advice is recorded as an event and the intake agent decides, recording what it
  adopted in `config.propose(rsi_adoptions=...)`.
- Exploration: one seeded uniform draw per run, `Random(f"{seed}:{run_id}")`. With probability
  `exploration_rate` the suggestion is the least-sampled candidate transition (the request's
  `options` plus every known transition below `min_support` runs) instead of the top prior.
  The draw is recorded with the advice, so the choice is reproducible and auditable.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from swarmh.core.domain import (
    ADVICE_DEFAULT,
    ADVICE_PROPOSAL,
    BUILTIN_DEFAULT_GENOME_ID,
    START_CONTEXT,
    AdviceItem,
    AdviceRequest,
    IntakeAdvice,
    LedgerPort,
    LessonRow,
    PriorRow,
    parse_transition_signature,
)
from swarmh.core.learning.lifecycle import GenomeLifecycleManager
from swarmh.core.learning.taxonomy import resolve_category


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    exploration_rate: float = 0.1
    canary_rate: float = 0.15
    top_k_priors: int = 3
    top_k_lessons: int = 3
    min_support: int = 2
    record_retrievals: bool = True

    def __post_init__(self) -> None:
        if not 0.0 <= self.exploration_rate <= 1.0:
            msg = "exploration_rate must be within [0, 1]"
            raise ValueError(msg)
        if not 0.0 <= self.canary_rate <= 1.0:
            msg = "canary_rate must be within [0, 1]"
            raise ValueError(msg)
        if self.top_k_priors < 0 or self.top_k_lessons < 0:
            msg = "top_k values must be >= 0"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class GenomeRouteDecision:
    """Deterministic intake routing decision (`canary` | `explore` | `default` | `fallback`)."""

    mode: str
    genome_id: str
    stage: str
    task_category: str
    draw: float


def exploration_draw(seed: int, run_id: str) -> float:
    """The run's reproducible uniform draw in [0, 1)."""
    return random.Random(f"{seed}:{run_id}").random()


def rank_priors(priors: Sequence[PriorRow]) -> list[PriorRow]:
    return sorted(
        priors,
        key=lambda p: (
            -p.lower_bound,
            -(p.score_per_usd if p.score_per_usd is not None else 0.0),
            -p.supporting_runs,
            p.prior_id,
        ),
    )


def _lesson_delta(lesson: LessonRow) -> float:
    try:
        basis = json.loads(lesson.verification_basis)
    except json.JSONDecodeError:
        return 0.0
    value = basis.get("score_delta") if isinstance(basis, dict) else None
    return float(value) if isinstance(value, (int, float)) else 0.0


def rank_lessons(lessons: Sequence[LessonRow]) -> list[LessonRow]:
    return sorted(
        lessons,
        key=lambda le: (
            not le.promoted,
            -le.empirical_lift,
            -_lesson_delta(le),
            le.lesson_id,
        ),
    )


class PriorRetriever:
    """`IntakeAdvisorPort` over a `LedgerPort`."""

    def __init__(self, ledger: LedgerPort, config: RetrievalConfig | None = None) -> None:
        self._ledger = ledger
        self._config = config if config is not None else RetrievalConfig()

    @property
    def config(self) -> RetrievalConfig:
        return self._config

    def _first_phase_counts(self, category: str) -> tuple[Counter[str], int]:
        entries = self._ledger.run_entries(task_category=category)
        counts: Counter[str] = Counter()
        for entry in entries:
            if entry.run.trajectory_signature:
                counts[entry.run.trajectory_signature.split(">")[0]] += 1
        return counts, len(entries)

    def advise(self, request: AdviceRequest) -> IntakeAdvice:
        cfg = self._config
        category = resolve_category(explicit=request.task_category, aim=request.aim)
        for option in request.options:
            parse_transition_signature(option)  # reject malformed options early

        start_priors = [
            p
            for p in self._ledger.priors(task_category=category)
            if p.context_condition == START_CONTEXT
        ]
        ranked = rank_priors(start_priors)
        lessons = rank_lessons(self._ledger.lessons(task_category=category))[: cfg.top_k_lessons]

        items: list[AdviceItem] = []
        for prior in ranked[: cfg.top_k_priors]:
            items.append(
                AdviceItem(
                    kind="prior",
                    ref_id=prior.prior_id,
                    mode=ADVICE_DEFAULT if prior.promoted else ADVICE_PROPOSAL,
                    summary=(
                        f"start with {prior.recommended_transition}: +{prior.mean_score_delta:.3f}"
                        f" verified score (±{prior.confidence_interval:.3f}) over "
                        f"{prior.supporting_runs} runs, ${prior.mean_cost_usd:.4f} mean cost"
                    ),
                    transition=prior.recommended_transition,
                    supporting_runs=prior.supporting_runs,
                    mean_score_delta=prior.mean_score_delta,
                    score_per_usd=prior.score_per_usd,
                )
            )
        for lesson in lessons:
            items.append(
                AdviceItem(
                    kind="lesson",
                    ref_id=lesson.lesson_id,
                    mode=ADVICE_DEFAULT if lesson.promoted else ADVICE_PROPOSAL,
                    summary=lesson.statement,
                    transition=lesson.scope.split("->", 1)[1] if "->" in lesson.scope else None,
                    supporting_runs=1,
                    mean_score_delta=_lesson_delta(lesson),
                )
            )

        counts, ledger_runs = self._first_phase_counts(category)
        known = set(counts) | {p.recommended_transition for p in start_priors}
        candidates = set(request.options) | known
        under_sampled = tuple(sorted(t for t in candidates if counts[t] < cfg.min_support))

        draw = exploration_draw(request.seed, str(request.run_id))
        explore = draw < cfg.exploration_rate
        suggested: str | None = None
        suggested_ref: str | None = None
        if explore and under_sampled:
            least = min(counts[t] for t in under_sampled)
            pool = sorted(t for t in under_sampled if counts[t] == least)
            suggested = random.Random(f"{request.seed}:{request.run_id}:explore").choice(pool)
        elif ranked:
            suggested = ranked[0].recommended_transition
            suggested_ref = ranked[0].prior_id

        if cfg.record_retrievals and lessons:
            self._ledger.record_retrieval([le.lesson_id for le in lessons])

        return IntakeAdvice(
            task_category=category,
            seed=request.seed,
            exploration_rate=cfg.exploration_rate,
            draw=round(draw, 12),
            explore=explore,
            items=tuple(items),
            suggested_transition=suggested,
            suggested_ref=suggested_ref,
            under_sampled=under_sampled,
            ledger_runs=ledger_runs,
        )

    def route_genome(self, request: AdviceRequest) -> GenomeRouteDecision:
        """Route a live run deterministically to `canary`, `explore`, `default`, or baseline."""
        cfg = self._config
        category = resolve_category(explicit=request.task_category, aim=request.aim)
        draw = exploration_draw(request.seed, str(request.run_id))
        active = GenomeLifecycleManager(self._ledger).active_routing(category)

        if active.canary is not None and draw < cfg.canary_rate:
            return GenomeRouteDecision(
                mode="canary",
                genome_id=active.canary.genome_id,
                stage=active.canary.stage,
                task_category=category,
                draw=round(draw, 12),
            )
        canary_band = cfg.canary_rate if active.canary is not None else 0.0
        if draw < canary_band + cfg.exploration_rate:
            fallback_id = (
                active.promoted_default.genome_id
                if active.promoted_default is not None
                else BUILTIN_DEFAULT_GENOME_ID
            )
            return GenomeRouteDecision(
                mode="explore",
                genome_id=fallback_id,
                stage="explore",
                task_category=category,
                draw=round(draw, 12),
            )
        if active.promoted_default is not None:
            return GenomeRouteDecision(
                mode="default",
                genome_id=active.promoted_default.genome_id,
                stage=active.promoted_default.stage,
                task_category=category,
                draw=round(draw, 12),
            )
        return GenomeRouteDecision(
            mode="fallback",
            genome_id=BUILTIN_DEFAULT_GENOME_ID,
            stage="builtin_default",
            task_category=category,
            draw=round(draw, 12),
        )


__all__ = [
    "GenomeRouteDecision",
    "PriorRetriever",
    "RetrievalConfig",
    "exploration_draw",
    "rank_lessons",
    "rank_priors",
]
