"""4-stage SwarmGenome promotion state machine & negative memory (M16, ADR 0026).

Enforces strict monotone promotion with zero stage skips:

    hypothesis -> fork_anchor_verified -> canary -> promoted_default
         |                 |                 |              |
         v                 v                 v              +-> superseded (on newer promotion)
      rejected          rejected        rejected /          +-> canary (version drift demotion)
                                        rolled_back         +-> rolled_back (live perf drift)

Every failed verification records full 5D Pareto deltas, `rejection_reason`, and
`failing_dimension` into `rsi_meta_verdicts` (Negative Memory) so future Meta-Swarm
proposals do not repeat failed hypotheses.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME_ID,
    GenomeRow,
    LedgerPort,
    MetaVerdictRow,
    StageTransitionRow,
    SwarmGenome,
)
from swarmh.core.learning.pareto import ParetoDecision

STAGE_HYPOTHESIS = "hypothesis"
STAGE_FORK_ANCHOR_VERIFIED = "fork_anchor_verified"
STAGE_CANARY = "canary"
STAGE_PROMOTED_DEFAULT = "promoted_default"
STAGE_SUPERSEDED = "superseded"
STAGE_REJECTED = "rejected"
STAGE_ROLLED_BACK = "rolled_back"

ALL_GENOME_STAGES: frozenset[str] = frozenset(
    {
        STAGE_HYPOTHESIS,
        STAGE_FORK_ANCHOR_VERIFIED,
        STAGE_CANARY,
        STAGE_PROMOTED_DEFAULT,
        STAGE_SUPERSEDED,
        STAGE_REJECTED,
        STAGE_ROLLED_BACK,
    }
)

ALLOWED_STAGE_TRANSITIONS: Mapping[str, frozenset[str]] = {
    STAGE_HYPOTHESIS: frozenset({STAGE_FORK_ANCHOR_VERIFIED, STAGE_REJECTED}),
    STAGE_FORK_ANCHOR_VERIFIED: frozenset({STAGE_CANARY, STAGE_REJECTED}),
    STAGE_CANARY: frozenset({STAGE_PROMOTED_DEFAULT, STAGE_REJECTED, STAGE_ROLLED_BACK}),
    STAGE_PROMOTED_DEFAULT: frozenset({STAGE_SUPERSEDED, STAGE_CANARY, STAGE_ROLLED_BACK}),
    STAGE_SUPERSEDED: frozenset({STAGE_PROMOTED_DEFAULT}),
    STAGE_REJECTED: frozenset(),
    STAGE_ROLLED_BACK: frozenset(),
}


class InvalidPromotionTransitionError(ValueError):
    """Raised when attempting an illegal genome stage skip or transition."""


@dataclass(frozen=True, slots=True)
class ActiveGenomeRouting:
    """Currently active `promoted_default` and `canary` genome rows for a category."""

    task_category: str
    promoted_default: GenomeRow | None = None
    canary: GenomeRow | None = None


def _stable_id(prefix: str, *parts: str) -> str:
    raw = "|".join(parts)
    return f"{prefix}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


class GenomeLifecycleManager:
    """Manages 4-stage genome promotions, negative memory, and rollback via `LedgerPort`."""

    def __init__(
        self,
        ledger: LedgerPort,
        *,
        min_canary_runs: int = 5,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._ledger = ledger
        self._min_canary_runs = max(1, int(min_canary_runs))
        self._now_ms = now_ms if now_ms is not None else (lambda: int(time.time() * 1000))
        self._seq = 0

    @property
    def min_canary_runs(self) -> int:
        return self._min_canary_runs

    def _next_id(self, prefix: str, *parts: str) -> str:
        self._seq += 1
        return _stable_id(prefix, *parts, str(self._now_ms()), str(self._seq))

    def register_hypothesis(
        self,
        genome: SwarmGenome,
        *,
        task_category: str,
        environment_fingerprint: str | None = None,
    ) -> GenomeRow:
        """Persist a new candidate genome at stage `hypothesis`."""
        now = self._now_ms()
        row = GenomeRow(
            genome_id=genome.genome_id,
            parent_genome_id=genome.parent_genome_id,
            stage=STAGE_HYPOTHESIS,
            task_category=task_category,
            environment_fingerprint=environment_fingerprint,
            spec_json=genome.to_json(),
            created_at_ms=now,
            updated_at_ms=now,
        )
        self._ledger.upsert_genome(row)
        return row

    def transition(
        self,
        genome_id: str,
        to_stage: str,
        *,
        reason: str,
        verdict_id: str | None = None,
        environment_fingerprint: str | None = None,
    ) -> StageTransitionRow:
        """Execute a validated stage transition and record it in the ledger."""
        if to_stage not in ALL_GENOME_STAGES:
            msg = f"Unknown genome stage '{to_stage}'"
            raise InvalidPromotionTransitionError(msg)
        row = self._ledger.get_genome(genome_id)
        if row is None:
            msg = f"Genome '{genome_id}' is not registered in ledger"
            raise InvalidPromotionTransitionError(msg)
        allowed = ALLOWED_STAGE_TRANSITIONS.get(row.stage, frozenset())
        if to_stage not in allowed:
            msg = (
                f"Illegal genome promotion transition for '{genome_id}': "
                f"'{row.stage}' -> '{to_stage}' (allowed: {sorted(allowed)})"
            )
            raise InvalidPromotionTransitionError(msg)

        now = self._now_ms()
        # Promoting a new default supersedes any existing promoted_default in the same category.
        if to_stage == STAGE_PROMOTED_DEFAULT and row.task_category:
            for existing in self._ledger.genomes(
                stage=STAGE_PROMOTED_DEFAULT, task_category=row.task_category
            ):
                if existing.genome_id == genome_id:
                    continue
                self._apply_transition_unchecked(
                    existing,
                    STAGE_SUPERSEDED,
                    reason=f"superseded_by:{genome_id}",
                    verdict_id=verdict_id,
                    environment_fingerprint=existing.environment_fingerprint,
                    now_ms=now,
                )

        return self._apply_transition_unchecked(
            row,
            to_stage,
            reason=reason,
            verdict_id=verdict_id,
            environment_fingerprint=(
                environment_fingerprint
                if environment_fingerprint is not None
                else row.environment_fingerprint
            ),
            now_ms=now,
        )

    def _apply_transition_unchecked(
        self,
        row: GenomeRow,
        to_stage: str,
        *,
        reason: str,
        verdict_id: str | None,
        environment_fingerprint: str | None,
        now_ms: int,
    ) -> StageTransitionRow:
        updated = GenomeRow(
            genome_id=row.genome_id,
            parent_genome_id=row.parent_genome_id,
            stage=to_stage,
            task_category=row.task_category,
            environment_fingerprint=environment_fingerprint,
            spec_json=row.spec_json,
            created_at_ms=row.created_at_ms,
            updated_at_ms=now_ms,
        )
        self._ledger.upsert_genome(updated)
        tr = StageTransitionRow(
            transition_id=self._next_id("tr", row.genome_id, row.stage, to_stage),
            genome_id=row.genome_id,
            from_stage=row.stage,
            to_stage=to_stage,
            reason=reason,
            verdict_id=verdict_id,
            environment_fingerprint=environment_fingerprint,
            created_at_ms=now_ms,
        )
        self._ledger.record_stage_transition(tr)
        return tr

    def record_verdict_and_advance(
        self,
        genome_id: str,
        *,
        incumbent_genome_id: str | None,
        tier: str,
        decision: ParetoDecision,
        live_canary_runs: int | None = None,
        environment_fingerprint: str | None = None,
    ) -> tuple[MetaVerdictRow, StageTransitionRow]:
        """Record a 5D `MetaVerdictRow` (including Negative Memory) and advance/reject stage."""
        row = self._ledger.get_genome(genome_id)
        if row is None:
            msg = f"Genome '{genome_id}' is not registered in ledger"
            raise InvalidPromotionTransitionError(msg)

        now = self._now_ms()
        verdict = MetaVerdictRow(
            verdict_id=self._next_id("vrd", genome_id, tier),
            genome_id=genome_id,
            incumbent_genome_id=incumbent_genome_id,
            tier=tier,
            accepted=decision.accepted,
            rejection_reason=None if decision.accepted else f"{decision.code}: {decision.reason}",
            failing_dimension=decision.failing_dimension,
            pareto_json=json.dumps(decision.to_dict(), sort_keys=True, separators=(",", ":")),
            created_at_ms=now,
        )
        self._ledger.record_meta_verdict(verdict)

        if not decision.accepted:
            tr = self.transition(
                genome_id,
                STAGE_REJECTED,
                reason=f"{tier}:{decision.code}",
                verdict_id=verdict.verdict_id,
                environment_fingerprint=environment_fingerprint,
            )
            return verdict, tr

        # Determine required next stage from tier & current stage (no skips permitted!).
        if tier in {"forks", "anchors", "forks_and_anchors"}:
            target = STAGE_FORK_ANCHOR_VERIFIED
        elif tier == "holdouts":
            target = STAGE_CANARY
        elif tier == "live_canary":
            runs_count = live_canary_runs if live_canary_runs is not None else 0
            if runs_count < self._min_canary_runs:
                msg = (
                    f"Cannot promote canary '{genome_id}' to promoted_default: "
                    f"{runs_count} live canary runs < min_canary_runs={self._min_canary_runs}"
                )
                raise InvalidPromotionTransitionError(msg)
            target = STAGE_PROMOTED_DEFAULT
        else:
            msg = f"Unsupported verification tier '{tier}'"
            raise InvalidPromotionTransitionError(msg)

        tr = self.transition(
            genome_id,
            target,
            reason=f"{tier}:{decision.code}",
            verdict_id=verdict.verdict_id,
            environment_fingerprint=environment_fingerprint,
        )
        return verdict, tr

    def rollback_default(
        self,
        genome_id: str,
        *,
        reason: str,
        environment_fingerprint: str | None = None,
    ) -> tuple[StageTransitionRow, StageTransitionRow | None]:
        """Roll back `genome_id` and restore the most recent clean `superseded` default."""
        row = self._ledger.get_genome(genome_id)
        if row is None:
            msg = f"Genome '{genome_id}' is not registered in ledger"
            raise InvalidPromotionTransitionError(msg)
        rolled = self.transition(
            genome_id,
            STAGE_ROLLED_BACK,
            reason=reason,
            environment_fingerprint=environment_fingerprint,
        )
        restored: StageTransitionRow | None = None
        if row.task_category:
            superseded = sorted(
                self._ledger.genomes(stage=STAGE_SUPERSEDED, task_category=row.task_category),
                key=lambda g: (g.updated_at_ms, g.genome_id),
                reverse=True,
            )
            if superseded:
                restored = self.transition(
                    superseded[0].genome_id,
                    STAGE_PROMOTED_DEFAULT,
                    reason=f"restored_after_rollback:{genome_id}",
                    environment_fingerprint=superseded[0].environment_fingerprint,
                )
        return rolled, restored

    def active_routing(self, task_category: str) -> ActiveGenomeRouting:
        """Return the active `promoted_default` and newest `canary` genome for `task_category`."""
        defaults = sorted(
            self._ledger.genomes(stage=STAGE_PROMOTED_DEFAULT, task_category=task_category),
            key=lambda g: (g.updated_at_ms, g.genome_id),
            reverse=True,
        )
        canaries = sorted(
            self._ledger.genomes(stage=STAGE_CANARY, task_category=task_category),
            key=lambda g: (g.updated_at_ms, g.genome_id),
            reverse=True,
        )
        return ActiveGenomeRouting(
            task_category=task_category,
            promoted_default=defaults[0] if defaults else None,
            canary=canaries[0] if canaries else None,
        )

    def negative_memory(self, *, genome_id: str | None = None) -> tuple[MetaVerdictRow, ...]:
        """All rejected `MetaVerdictRow` records (optionally filtered by `genome_id`)."""
        return tuple(v for v in self._ledger.meta_verdicts(genome_id=genome_id) if not v.accepted)


__all__ = [
    "ALLOWED_STAGE_TRANSITIONS",
    "ALL_GENOME_STAGES",
    "BUILTIN_DEFAULT_GENOME_ID",
    "STAGE_CANARY",
    "STAGE_FORK_ANCHOR_VERIFIED",
    "STAGE_HYPOTHESIS",
    "STAGE_PROMOTED_DEFAULT",
    "STAGE_REJECTED",
    "STAGE_ROLLED_BACK",
    "STAGE_SUPERSEDED",
    "ActiveGenomeRouting",
    "GenomeLifecycleManager",
    "InvalidPromotionTransitionError",
]
