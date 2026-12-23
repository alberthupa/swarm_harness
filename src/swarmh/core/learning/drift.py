"""Environment Fingerprinting & Live Performance Drift Expiration (M16, ADR 0026).

Two deterministic drift detectors:
1. **Version Drift Demotion (`check_environment_drift`):**
   Compares active harness `major.minor` versions and model IDs against each `promoted_default`
   genome's `proven_environment`. When a harness minor/major version bumps (e.g., `agy 1.5 -> 1.6`)
   or a model swaps, automatically demotes `promoted_default -> canary` with
   `reason="environment_version_drift"` and records an auditable `StageTransitionRow`.
2. **Live Performance Drift Rollback (`check_live_performance_drift`):**
   Inspects a rolling window (`W = 10` live runs) for a `promoted_default` genome. When pass rate
   drops below certified lower bound / floor, stall rate spikes, cost blows out, or any safety
   violation occurs, automatically transitions `promoted_default -> rolled_back` and restores the
   last clean `superseded` genome (falling back to `genome:builtin_default_v1` if none exists).

Pure learning module: imports only `swarmh.core.domain` + stdlib.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from swarmh.core.domain import (
    GenomeRow,
    LedgerPort,
    StageTransitionRow,
    SwarmGenome,
    major_minor_version,
)
from swarmh.core.learning.lifecycle import (
    STAGE_CANARY,
    STAGE_PROMOTED_DEFAULT,
    GenomeLifecycleManager,
)


@dataclass(frozen=True, slots=True)
class LiveDriftConfig:
    """Rolling-window live performance drift thresholds."""

    window_size: int = 10
    min_pass_rate_floor: float = 0.50
    pass_rate_drop_tolerance: float = 0.20
    max_stall_rate: float = 0.30
    max_cost_multiplier: float = 2.0


@dataclass(frozen=True, slots=True)
class DriftCheckResult:
    """Summary of one drift detection sweep."""

    demoted: tuple[StageTransitionRow, ...] = ()
    rolled_back: tuple[StageTransitionRow, ...] = ()
    restored: tuple[StageTransitionRow, ...] = ()


def detect_environment_mismatch(
    genome_row: GenomeRow,
    *,
    active_harnesses: Mapping[str, str],
    active_models: Sequence[str] = (),
) -> str | None:
    """Return a human-readable drift reason if `active_harnesses`/`active_models` diverged."""
    try:
        genome = SwarmGenome.from_dict(json.loads(genome_row.spec_json))
    except (ValueError, KeyError, json.JSONDecodeError):
        return None

    proven_harnesses = genome.proven_environment.harnesses
    proven_models = set(genome.proven_environment.models)
    active_model_set = {str(m).strip() for m in active_models if str(m).strip()}

    mismatches: list[str] = []
    for harness_id, proven_ver in sorted(proven_harnesses.items()):
        if harness_id not in active_harnesses:
            continue
        cur_mm = major_minor_version(str(active_harnesses[harness_id]))
        prev_mm = major_minor_version(str(proven_ver))
        if cur_mm != "unknown" and prev_mm != "unknown" and cur_mm != prev_mm:
            mismatches.append(f"harness {harness_id} {prev_mm}->{cur_mm}")

    if (
        proven_models
        and active_model_set
        and (not (proven_models & active_model_set) or (active_model_set - proven_models))
    ):
        # Flag model drift when the active model set replaces or diverges from the proven stamp.
        mismatches.append(f"models {sorted(proven_models)}->{sorted(active_model_set)}")

    return "; ".join(mismatches) if mismatches else None


def check_environment_drift(
    ledger: LedgerPort,
    lifecycle: GenomeLifecycleManager,
    *,
    active_harnesses: Mapping[str, str],
    active_models: Sequence[str] = (),
    active_environment_fingerprint: str | None = None,
    task_category: str | None = None,
) -> tuple[StageTransitionRow, ...]:
    """Demote any `promoted_default` genome whose `proven_environment` drifted -> `canary`."""
    demotions: list[StageTransitionRow] = []
    for row in ledger.genomes(stage=STAGE_PROMOTED_DEFAULT, task_category=task_category):
        mismatch = detect_environment_mismatch(
            row,
            active_harnesses=active_harnesses,
            active_models=active_models,
        )
        if mismatch is None:
            continue
        tr = lifecycle.transition(
            row.genome_id,
            STAGE_CANARY,
            reason=f"environment_version_drift: {mismatch}",
            environment_fingerprint=active_environment_fingerprint,
        )
        demotions.append(tr)
    return tuple(demotions)


def check_live_performance_drift(
    ledger: LedgerPort,
    lifecycle: GenomeLifecycleManager,
    *,
    genome_id: str,
    task_category: str | None = None,
    certified_pass_rate_lcb: float | None = None,
    certified_mean_cost_usd: float | None = None,
    config: LiveDriftConfig | None = None,
) -> DriftCheckResult:
    """Check rolling live window (`W=10`) for a `promoted_default` genome and rollback on drift."""
    cfg = config if config is not None else LiveDriftConfig()
    row = ledger.get_genome(genome_id)
    if row is None or row.stage != STAGE_PROMOTED_DEFAULT:
        return DriftCheckResult()

    eff_cat = task_category or row.task_category
    matching_runs = [
        entry.run
        for entry in ledger.run_entries(task_category=eff_cat)
        if entry.run.genome_id == genome_id
    ]
    if len(matching_runs) < cfg.window_size:
        return DriftCheckResult()

    window = matching_runs[-cfg.window_size :]
    n = len(window)
    pass_rate = sum(1 for r in window if r.passed) / n
    stall_rate = sum(1 for r in window if r.stall_count > 0) / n
    mean_cost = sum(r.total_cost_usd for r in window) / n
    safety_violations = sum(r.safety_violations for r in window)

    causes: list[str] = []
    if safety_violations > 0:
        causes.append(f"safety_violations={safety_violations}")

    eff_pass_floor = (
        max(0.0, certified_pass_rate_lcb - cfg.pass_rate_drop_tolerance)
        if certified_pass_rate_lcb is not None
        else cfg.min_pass_rate_floor
    )
    if pass_rate < eff_pass_floor:
        causes.append(f"pass_rate={pass_rate:.2f}<{eff_pass_floor:.2f}")

    if stall_rate > cfg.max_stall_rate:
        causes.append(f"stall_rate={stall_rate:.2f}>{cfg.max_stall_rate:.2f}")

    if (
        certified_mean_cost_usd is not None
        and certified_mean_cost_usd > 0.0
        and mean_cost > certified_mean_cost_usd * cfg.max_cost_multiplier
    ):
        causes.append(
            f"cost_blowout=${mean_cost:.4f}>{certified_mean_cost_usd * cfg.max_cost_multiplier:.4f}"
        )

    if not causes:
        return DriftCheckResult()

    reason = f"live_performance_drift: {'; '.join(causes)}"
    rolled, restored = lifecycle.rollback_default(genome_id, reason=reason)
    return DriftCheckResult(
        rolled_back=(rolled,),
        restored=(restored,) if restored is not None else (),
    )


__all__ = [
    "DriftCheckResult",
    "LiveDriftConfig",
    "check_environment_drift",
    "check_live_performance_drift",
    "detect_environment_mismatch",
]
