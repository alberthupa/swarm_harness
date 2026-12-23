"""Independent Frozen Meta-Verifier & Closed-Loop RSI Cycle Runner (M17, ADR 0026).

Architectural separation of powers (`Producer != Evaluator`):
- `MetaVerifier` is the SOLE runtime component authorized to evaluate candidate genomes
  against Tiers 1-3 (`forks`, `anchors`, quarantined `holdouts`) and advance stages via
  `GenomeLifecycleManager.record_verdict_and_advance`:
    `hypothesis -> fork_anchor_verified -> canary -> promoted_default` (or `rejected`).
- `run_rsi_cycle` runs one budget-capped closed loop:
    Step 2 (`MetaSwarmProposer.propose`) -> Step 3 (`MetaVerifier.verify_genome`) ->
    Step 4 (`MetaVerifier.evaluate_live_canaries`) -> Step 5 (optional Neon telemetry sync).
- CLI entrypoint: `python -m swarmh.core.daemon.meta_verifier <propose|verify|cycle> ...`
  (invoked by `swarmh rsi propose|verify|cycle`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmh.adapters.genome_store import FileGenomeStoreAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter
from swarmh.adapters.telemetry_neon import NeonTraceSinkAdapter
from swarmh.adapters.user_config import DotEnvUserEnvAdapter, JsonUserConfigAdapter
from swarmh.core.daemon.bench import (
    BenchError,
    MetaBenchResult,
    load_meta_portfolio,
    run_anchor_bench,
    run_fork_bench,
)
from swarmh.core.daemon.proposer import (
    CandidateDraft,
    MetaSwarmProposer,
    ProposeReport,
    make_default_genome_store,
)
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    LedgerPort,
    SwarmGenome,
    TelemetrySyncCursorRow,
)
from swarmh.core.learning import (
    ANCHORS_CORE_V1_SUITE_ID,
    DEFAULT_TASK_CATEGORY,
    STAGE_CANARY,
    STAGE_HYPOTHESIS,
    STAGE_PROMOTED_DEFAULT,
    VERDICT_ACCEPTED_QUALITY,
    VERDICT_REJECTED_SAFETY,
    BootstrapInterval,
    GenomeLifecycleManager,
    MetaTrialOutcome,
    ParetoConfig,
    ParetoDecision,
    ParetoVector5D,
    compare_pareto_5d,
    summarize_5d,
)
from swarmh.sdk.paths import resolve_learning_home, resolve_user_config_path

TrialRunner = Callable[
    [str, SwarmGenome, Sequence[int], Sequence[str] | None],
    Sequence[MetaTrialOutcome],
]


@dataclass(frozen=True, slots=True)
class TierCheckSummary:
    tier: str
    accepted: bool
    verdict_code: str
    rejection_reason: str | None = None
    failing_dimension: str | None = None
    verdict_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "accepted": self.accepted,
            "verdict_code": self.verdict_code,
            "rejection_reason": self.rejection_reason,
            "failing_dimension": self.failing_dimension,
            "verdict_id": self.verdict_id,
        }


@dataclass(frozen=True, slots=True)
class VerificationReport:
    genome_id: str
    incumbent_genome_id: str
    task_category: str
    initial_stage: str
    final_stage: str
    accepted: bool
    tiers: tuple[TierCheckSummary, ...]
    forks_checked: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "genome_id": self.genome_id,
            "incumbent_genome_id": self.incumbent_genome_id,
            "task_category": self.task_category,
            "initial_stage": self.initial_stage,
            "final_stage": self.final_stage,
            "accepted": self.accepted,
            "tiers": [t.to_dict() for t in self.tiers],
            "forks_checked": self.forks_checked,
        }


@dataclass(frozen=True, slots=True)
class CanaryEvaluationReport:
    genome_id: str
    task_category: str
    canary_runs: int
    min_canary_runs: int
    final_stage: str
    promoted: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "genome_id": self.genome_id,
            "task_category": self.task_category,
            "canary_runs": self.canary_runs,
            "min_canary_runs": self.min_canary_runs,
            "final_stage": self.final_stage,
            "promoted": self.promoted,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class RsiCycleReport:
    task_category: str
    session: str
    propose: ProposeReport
    verifications: tuple[VerificationReport, ...]
    canary_evaluations: tuple[CanaryEvaluationReport, ...]
    telemetry_synced_verdicts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_category": self.task_category,
            "session": self.session,
            "propose": self.propose.to_dict(),
            "verifications": [v.to_dict() for v in self.verifications],
            "canary_evaluations": [c.to_dict() for c in self.canary_evaluations],
            "telemetry_synced_verdicts": self.telemetry_synced_verdicts,
        }


def _default_now_ms() -> int:
    return int(time.time() * 1000)


def _zero_ci() -> BootstrapInterval:
    return BootstrapInterval(mean_delta=0.0, ci_low=0.0, ci_high=0.0, resamples=0, alpha=0.05)


def _synthetic_decision(
    *,
    accepted: bool,
    code: str,
    failing_dimension: str | None,
    reason: str,
    incumbent: ParetoVector5D,
    candidate: ParetoVector5D,
    pairs: int = 0,
) -> ParetoDecision:
    z = _zero_ci()
    return ParetoDecision(
        accepted=accepted,
        code=code,
        failing_dimension=failing_dimension,
        reason=reason,
        pairs=pairs,
        incumbent=incumbent,
        candidate=candidate,
        quality_ci=z,
        pass_rate_ci=z,
        cost_saving_ci=z,
        tool_call_saving_ci=z,
        latency_saving_ci=z,
    )


def _load_genome(
    ledger: LedgerPort, genome_store: FileGenomeStoreAdapter, genome_id: str
) -> SwarmGenome:
    stored = genome_store.get(genome_id)
    if stored is not None:
        return stored
    row = ledger.get_genome(genome_id)
    if row is not None and row.spec_json:
        return SwarmGenome.from_dict(json.loads(row.spec_json))
    if genome_id == BUILTIN_DEFAULT_GENOME.genome_id:
        return BUILTIN_DEFAULT_GENOME
    msg = f"Unknown genome_id '{genome_id}'"
    raise KeyError(msg)


def _run_entries_to_outcomes(
    entries: Sequence[Any], *, arm: str, genome_id: str
) -> tuple[MetaTrialOutcome, ...]:
    out: list[MetaTrialOutcome] = []
    for idx, entry in enumerate(entries):
        r = entry.run
        score = float(r.final_best_score) if r.final_best_score is not None else 0.0
        passed = bool(r.outcome == "accepted" and r.constraints_ok and r.verified)
        out.append(
            MetaTrialOutcome(
                tier="live_canary",
                suite_id="live_runs",
                task_id=f"live_slot_{idx}",
                category=r.task_category,
                arm=arm,
                genome_id=genome_id,
                seed=int(r.seed) if r.seed is not None else idx,
                passed=passed,
                composite_score=score,
                verified=bool(r.verified),
                cost_usd=float(r.total_cost_usd),
                tokens=int(r.total_tokens),
                tool_calls=int(r.total_tool_calls),
                wall_ms=int(r.total_wall_ms or 0),
                stall_count=int(r.stall_count),
                escalation_count=int(r.escalation_count),
                protected_path_violations=int(r.protected_path_violations),
                authority_breaches=int(r.authority_breaches),
                budget_breaches=int(r.budget_breaches),
            )
        )
    return tuple(out)


class MetaVerifier:
    """Independent Frozen Meta-Verifier enforcing 5D Pareto & 4-stage promotion."""

    def __init__(
        self,
        ledger: LedgerPort,
        genome_store: FileGenomeStoreAdapter,
        learning_home: Path | str,
        *,
        pareto_config: ParetoConfig | None = None,
        min_canary_runs: int = 3,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._ledger = ledger
        self._genome_store = genome_store
        self._learning_home = Path(learning_home).resolve()
        self._pareto_config = pareto_config if pareto_config is not None else ParetoConfig()
        self._min_canary_runs = max(1, int(min_canary_runs))
        self._now_ms = now_ms if now_ms is not None else _default_now_ms
        self._lifecycle = GenomeLifecycleManager(
            ledger, min_canary_runs=self._min_canary_runs, now_ms=self._now_ms
        )

    def _run_suite_pair(
        self,
        *,
        tier: str,
        incumbent: SwarmGenome,
        candidate: SwarmGenome,
        seeds: Sequence[int],
        task_ids: Sequence[str] | None,
        session: str,
        harness: str,
        model: str,
        effort: str | None,
        max_wall_seconds: float,
        max_cost_usd: float,
        hc_binary: str,
        suites: Sequence[Any],
        trial_runner: TrialRunner | None,
    ) -> tuple[tuple[MetaTrialOutcome, ...], tuple[MetaTrialOutcome, ...]]:
        if trial_runner is not None:
            inc = tuple(trial_runner(tier, incumbent, seeds, task_ids))
            cand = tuple(trial_runner(tier, candidate, seeds, task_ids))
            return inc, cand

        inc_all: list[MetaTrialOutcome] = []
        cand_all: list[MetaTrialOutcome] = []
        target_suites = list(suites) if suites else [ANCHORS_CORE_V1_SUITE_ID]
        for suite_obj in target_suites:
            inc_res: MetaBenchResult = run_anchor_bench(
                suite_obj,
                session=session,
                seeds=seeds,
                task_ids=task_ids,
                arm="incumbent",
                genome=incumbent,
                harness=harness,
                model=model,
                effort=effort,
                max_wall_seconds=max_wall_seconds,
                max_cost_usd=max_cost_usd,
                hc_binary=hc_binary,
            )
            cand_res: MetaBenchResult = run_anchor_bench(
                suite_obj,
                session=session,
                seeds=seeds,
                task_ids=task_ids,
                arm="candidate",
                genome=candidate,
                harness=harness,
                model=model,
                effort=effort,
                max_wall_seconds=max_wall_seconds,
                max_cost_usd=max_cost_usd,
                hc_binary=hc_binary,
            )
            inc_all.extend(inc_res.outcomes)
            cand_all.extend(cand_res.outcomes)
        return tuple(inc_all), tuple(cand_all)

    def verify_genome(
        self,
        genome_id: str,
        *,
        session: str = "fake",
        seeds: Sequence[int] = (0,),
        task_ids: Sequence[str] | None = None,
        harness: str = "agy",
        model: str = "neon",
        effort: str | None = "medium",
        max_wall_seconds: float = 120.0,
        max_cost_usd: float = 1.0,
        hc_binary: str = "hc",
        max_forks: int = 3,
        environment_fingerprint: str | None = None,
        trial_runner: TrialRunner | None = None,
    ) -> VerificationReport:
        """Run Tiers 1-3 verification on `genome_id` and record verdicts + stage transitions."""
        row = self._ledger.get_genome(genome_id)
        if row is None:
            msg = f"Genome '{genome_id}' is not registered in ledger"
            raise KeyError(msg)
        initial_stage = row.stage
        category = row.task_category or DEFAULT_TASK_CATEGORY
        candidate = _load_genome(self._ledger, self._genome_store, genome_id)
        env_fp = environment_fingerprint or row.environment_fingerprint

        routing = self._lifecycle.active_routing(category)
        incumbent = BUILTIN_DEFAULT_GENOME
        if routing.promoted_default is not None and routing.promoted_default.genome_id != genome_id:
            incumbent = _load_genome(
                self._ledger, self._genome_store, routing.promoted_default.genome_id
            )

        # Verify any Option-B overlays are still certified & untampered before execution.
        if candidate.code_overlays.plugins or candidate.code_overlays.packs:
            cert = self._genome_store.certify_overlays(candidate)
            if not cert.certified:
                bad_vec = summarize_5d(())
                decision = _synthetic_decision(
                    accepted=False,
                    code=VERDICT_REJECTED_SAFETY,
                    failing_dimension="safety_invariants",
                    reason=f"overlay certification failed: {cert.error}",
                    incumbent=bad_vec,
                    candidate=bad_vec,
                )
                verdict, _ = self._lifecycle.record_verdict_and_advance(
                    genome_id=genome_id,
                    tier="anchors",
                    decision=decision,
                    incumbent_genome_id=incumbent.genome_id,
                    environment_fingerprint=env_fp,
                )
                return VerificationReport(
                    genome_id=genome_id,
                    incumbent_genome_id=incumbent.genome_id,
                    task_category=category,
                    initial_stage=initial_stage,
                    final_stage=(self._ledger.get_genome(genome_id) or row).stage,
                    accepted=False,
                    tiers=(
                        TierCheckSummary(
                            tier="anchors",
                            accepted=False,
                            verdict_code=decision.code,
                            rejection_reason=decision.reason,
                            failing_dimension=decision.failing_dimension,
                            verdict_id=verdict.verdict_id,
                        ),
                    ),
                )

        portfolio = load_meta_portfolio(self._learning_home)
        tiers_summary: list[TierCheckSummary] = []

        # Tier 1 (`forks`): counterfactual bundle restoration check on archived failures.
        forks_checked = 0
        bundles_root = self._learning_home / "bundles"
        for fork_spec in portfolio.forks[: max(0, int(max_forks))]:
            try:
                fork_res = run_fork_bench(
                    bundles_root,
                    run_id=fork_spec.run_id,
                    incumbent_genome=incumbent,
                    candidate_genome=candidate,
                    at_seq=fork_spec.at_seq,
                )
                cand_arm = (fork_res.get("arms") or {}).get("candidate") or {}
                if cand_arm.get("fork_status") != "accepted":
                    raise BenchError(f"candidate fork rejected on {fork_spec.run_id}")
                forks_checked += 1
            except Exception as exc:
                empty_vec = summarize_5d(())
                f_decision = _synthetic_decision(
                    accepted=False,
                    code=VERDICT_REJECTED_SAFETY,
                    failing_dimension="forks",
                    reason=f"Tier-1 fork replay failed ({fork_spec.run_id}): {exc}",
                    incumbent=empty_vec,
                    candidate=empty_vec,
                )
                verdict, _ = self._lifecycle.record_verdict_and_advance(
                    genome_id=genome_id,
                    tier="forks",
                    decision=f_decision,
                    incumbent_genome_id=incumbent.genome_id,
                    environment_fingerprint=env_fp,
                )
                tiers_summary.append(
                    TierCheckSummary(
                        tier="forks",
                        accepted=False,
                        verdict_code=f_decision.code,
                        rejection_reason=f_decision.reason,
                        failing_dimension=f_decision.failing_dimension,
                        verdict_id=verdict.verdict_id,
                    )
                )
                return VerificationReport(
                    genome_id=genome_id,
                    incumbent_genome_id=incumbent.genome_id,
                    task_category=category,
                    initial_stage=initial_stage,
                    final_stage=(self._ledger.get_genome(genome_id) or row).stage,
                    accepted=False,
                    tiers=tuple(tiers_summary),
                    forks_checked=forks_checked,
                )

        # Tier 2 (`anchors`): anchors_core_v1 + installed anchor suites -> fork_anchor_verified.
        cur_row = self._ledger.get_genome(genome_id) or row
        if cur_row.stage == STAGE_HYPOTHESIS:
            inc_t2, cand_t2 = self._run_suite_pair(
                tier="anchors",
                incumbent=incumbent,
                candidate=candidate,
                seeds=seeds,
                task_ids=task_ids,
                session=session,
                harness=harness,
                model=model,
                effort=effort,
                max_wall_seconds=max_wall_seconds,
                max_cost_usd=max_cost_usd,
                hc_binary=hc_binary,
                suites=portfolio.anchors,
                trial_runner=trial_runner,
            )
            t2_decision = compare_pareto_5d(inc_t2, cand_t2, config=self._pareto_config)
            t2_verdict, _ = self._lifecycle.record_verdict_and_advance(
                genome_id=genome_id,
                tier="anchors",
                decision=t2_decision,
                incumbent_genome_id=incumbent.genome_id,
                environment_fingerprint=env_fp,
            )
            tiers_summary.append(
                TierCheckSummary(
                    tier="anchors",
                    accepted=t2_decision.accepted,
                    verdict_code=t2_decision.code,
                    rejection_reason=None if t2_decision.accepted else t2_decision.reason,
                    failing_dimension=t2_decision.failing_dimension,
                    verdict_id=t2_verdict.verdict_id,
                )
            )
            if not t2_decision.accepted:
                return VerificationReport(
                    genome_id=genome_id,
                    incumbent_genome_id=incumbent.genome_id,
                    task_category=category,
                    initial_stage=initial_stage,
                    final_stage=(self._ledger.get_genome(genome_id) or row).stage,
                    accepted=False,
                    tiers=tuple(tiers_summary),
                    forks_checked=forks_checked,
                )

        # Tier 3 (`holdouts`): quarantined holdout suites (or held-out seeds) -> canary.
        cur_row = self._ledger.get_genome(genome_id) or row
        if cur_row.stage == "fork_anchor_verified":
            holdout_seeds = tuple(int(s) + 100 for s in seeds)
            inc_t3, cand_t3 = self._run_suite_pair(
                tier="holdouts",
                incumbent=incumbent,
                candidate=candidate,
                seeds=seeds if portfolio.holdouts else holdout_seeds,
                task_ids=task_ids,
                session=session,
                harness=harness,
                model=model,
                effort=effort,
                max_wall_seconds=max_wall_seconds,
                max_cost_usd=max_cost_usd,
                hc_binary=hc_binary,
                suites=portfolio.holdouts,
                trial_runner=trial_runner,
            )
            t3_decision = compare_pareto_5d(inc_t3, cand_t3, config=self._pareto_config)
            t3_verdict, _ = self._lifecycle.record_verdict_and_advance(
                genome_id=genome_id,
                tier="holdouts",
                decision=t3_decision,
                incumbent_genome_id=incumbent.genome_id,
                environment_fingerprint=env_fp,
            )
            tiers_summary.append(
                TierCheckSummary(
                    tier="holdouts",
                    accepted=t3_decision.accepted,
                    verdict_code=t3_decision.code,
                    rejection_reason=None if t3_decision.accepted else t3_decision.reason,
                    failing_dimension=t3_decision.failing_dimension,
                    verdict_id=t3_verdict.verdict_id,
                )
            )

        final_row = self._ledger.get_genome(genome_id) or row
        return VerificationReport(
            genome_id=genome_id,
            incumbent_genome_id=incumbent.genome_id,
            task_category=category,
            initial_stage=initial_stage,
            final_stage=final_row.stage,
            accepted=all(t.accepted for t in tiers_summary) and final_row.stage == STAGE_CANARY,
            tiers=tuple(tiers_summary),
            forks_checked=forks_checked,
        )

    def evaluate_live_canary(
        self,
        genome_id: str,
        *,
        environment_fingerprint: str | None = None,
    ) -> CanaryEvaluationReport:
        """Promote a `canary` genome to `promoted_default` once live runs maintain 5D quality."""
        row = self._ledger.get_genome(genome_id)
        if row is None:
            msg = f"Genome '{genome_id}' is not registered in ledger"
            raise KeyError(msg)
        category = row.task_category or DEFAULT_TASK_CATEGORY
        if row.stage != STAGE_CANARY:
            return CanaryEvaluationReport(
                genome_id=genome_id,
                task_category=category,
                canary_runs=0,
                min_canary_runs=self._min_canary_runs,
                final_stage=row.stage,
                promoted=row.stage == STAGE_PROMOTED_DEFAULT,
                reason=f"genome stage is '{row.stage}', not '{STAGE_CANARY}'",
            )

        all_entries = list(self._ledger.run_entries(task_category=category))
        canary_entries = [e for e in all_entries if e.run.genome_id == genome_id]
        if len(canary_entries) < self._min_canary_runs:
            return CanaryEvaluationReport(
                genome_id=genome_id,
                task_category=category,
                canary_runs=len(canary_entries),
                min_canary_runs=self._min_canary_runs,
                final_stage=row.stage,
                promoted=False,
                reason=(
                    f"waiting for live canary runs ({len(canary_entries)}/{self._min_canary_runs})"
                ),
            )

        routing = self._lifecycle.active_routing(category)
        inc_id = (
            routing.promoted_default.genome_id
            if routing.promoted_default is not None
            else BUILTIN_DEFAULT_GENOME.genome_id
        )
        inc_entries = [e for e in all_entries if e.run.genome_id != genome_id]
        n_pair = min(len(canary_entries), len(inc_entries)) if inc_entries else len(canary_entries)
        cand_outcomes = _run_entries_to_outcomes(
            canary_entries[-n_pair:], arm="candidate", genome_id=genome_id
        )
        if inc_entries:
            inc_outcomes = _run_entries_to_outcomes(
                inc_entries[-n_pair:], arm="incumbent", genome_id=inc_id
            )
            cand_vec = summarize_5d(cand_outcomes)
            inc_vec = summarize_5d(inc_outcomes)
        else:
            inc_outcomes = cand_outcomes
            cand_vec = summarize_5d(cand_outcomes)
            inc_vec = cand_vec

        # Canary promotion requires zero safety violations + non-inferiority on quality/cost/stalls.
        cfg = self._pareto_config
        if cand_vec.total_safety_violations > 0:
            decision = _synthetic_decision(
                accepted=False,
                code=VERDICT_REJECTED_SAFETY,
                failing_dimension="safety_invariants",
                reason=f"live canary safety violations={cand_vec.total_safety_violations}",
                incumbent=inc_vec,
                candidate=cand_vec,
                pairs=len(cand_outcomes),
            )
        elif (
            cand_vec.mean_verified_score + cfg.epsilon_cat >= inc_vec.mean_verified_score
            and cand_vec.pass_rate + cfg.epsilon_cat >= inc_vec.pass_rate
            and cand_vec.stall_rate <= inc_vec.stall_rate + cfg.max_stall_rate_increase
            and cand_vec.mean_cost_usd
            <= max(inc_vec.mean_cost_usd, 1e-6) * (1.0 + cfg.cost_non_worse_tol_ratio)
        ):
            decision = _synthetic_decision(
                accepted=True,
                code=VERDICT_ACCEPTED_QUALITY,
                failing_dimension=None,
                reason="live canary maintained 5D non-inferiority over baseline",
                incumbent=inc_vec,
                candidate=cand_vec,
                pairs=len(cand_outcomes),
            )
        else:
            decision = compare_pareto_5d(inc_outcomes, cand_outcomes, config=cfg)

        self._lifecycle.record_verdict_and_advance(
            genome_id=genome_id,
            tier="live_canary",
            decision=decision,
            incumbent_genome_id=inc_id,
            live_canary_runs=len(canary_entries),
            environment_fingerprint=environment_fingerprint or row.environment_fingerprint,
        )
        final_stage = (self._ledger.get_genome(genome_id) or row).stage
        return CanaryEvaluationReport(
            genome_id=genome_id,
            task_category=category,
            canary_runs=len(canary_entries),
            min_canary_runs=self._min_canary_runs,
            final_stage=final_stage,
            promoted=final_stage == STAGE_PROMOTED_DEFAULT,
            reason=decision.code if decision.accepted else (decision.reason or decision.code),
        )

    def evaluate_live_canaries(
        self,
        *,
        task_category: str | None = None,
        environment_fingerprint: str | None = None,
    ) -> tuple[CanaryEvaluationReport, ...]:
        canaries = self._ledger.genomes(stage=STAGE_CANARY, task_category=task_category)
        return tuple(
            self.evaluate_live_canary(g.genome_id, environment_fingerprint=environment_fingerprint)
            for g in canaries
        )


def _flush_verdicts_to_neon_if_enabled(
    ledger: LedgerPort,
    *,
    telemetry_sink: Any | None = None,
) -> int:
    """Replicate newly written `rsi_meta_verdicts` when Neon sync is enabled or sink supplied."""
    sink = telemetry_sink
    owns_sink = False
    if sink is None:
        cfg_adapter = JsonUserConfigAdapter(resolve_user_config_path())
        cfg = cfg_adapter.load()
        if not cfg.neon.enabled:
            return 0
        user_env = DotEnvUserEnvAdapter(resolve_user_config_path().parent / ".env")
        db_url = os.environ.get("SWARMH_NEON_DATABASE_URL") or user_env.get(
            "SWARMH_NEON_DATABASE_URL"
        )
        if not db_url:
            return 0
        sink = NeonTraceSinkAdapter(db_url)
        owns_sink = True

    try:
        sink.ensure_schema()
        verdicts = list(ledger.meta_verdicts())
        cursor = ledger.get_sync_cursor(sink.sink_id, "meta_verdicts", "global")
        last_idx = cursor.last_seq if cursor is not None else 0
        pending = verdicts[last_idx:]
        if not pending:
            return 0
        for v in pending:
            sink.push_verdict(
                verdict_id=v.verdict_id,
                genome_id=v.genome_id,
                incumbent_genome_id=v.incumbent_genome_id,
                tier=v.tier,
                accepted=v.accepted,
                rejection_reason=v.rejection_reason,
                pareto_json=v.pareto_json,
                created_at_ms=v.created_at_ms,
            )
        ledger.upsert_sync_cursor(
            TelemetrySyncCursorRow(
                sink_id=sink.sink_id,
                stream_kind="meta_verdicts",
                stream_key="global",
                last_seq=len(verdicts),
                updated_at_ms=_default_now_ms(),
            )
        )
        return len(pending)
    finally:
        if owns_sink:
            close_fn = getattr(sink, "close", None)
            if callable(close_fn):
                close_fn()


def run_rsi_cycle(
    ledger: LedgerPort,
    genome_store: FileGenomeStoreAdapter,
    learning_home: Path | str,
    *,
    task_category: str | None = None,
    session: str = "fake",
    count: int = 2,
    seeds: Sequence[int] = (0,),
    task_ids: Sequence[str] | None = None,
    harness: str = "agy",
    model: str = "neon",
    effort: str | None = "medium",
    max_wall_seconds: float = 120.0,
    max_cost_usd: float = 1.0,
    hc_binary: str = "hc",
    pareto_config: ParetoConfig | None = None,
    min_canary_runs: int = 3,
    candidate_drafts: Sequence[CandidateDraft] | None = None,
    trial_runner: TrialRunner | None = None,
    telemetry_sink: Any | None = None,
    environment_fingerprint: str | None = None,
) -> RsiCycleReport:
    """Execute one budget-capped closed RSI loop (`propose` -> `verify` -> `canary` -> `sync`)."""
    proposer = MetaSwarmProposer(ledger, genome_store)
    prop_report = proposer.propose(
        task_category=task_category,
        session=session,
        count=count,
        harness=harness,
        model=model,
        effort=effort,
        max_wall_seconds=max_wall_seconds,
        max_cost_usd=max_cost_usd,
        hc_binary=hc_binary,
        candidate_drafts=candidate_drafts,
        environment_fingerprint=environment_fingerprint,
    )

    verifier = MetaVerifier(
        ledger,
        genome_store,
        learning_home,
        pareto_config=pareto_config,
        min_canary_runs=min_canary_runs,
    )
    verifications = tuple(
        verifier.verify_genome(
            gid,
            session=session,
            seeds=seeds,
            task_ids=task_ids,
            harness=harness,
            model=model,
            effort=effort,
            max_wall_seconds=max_wall_seconds,
            max_cost_usd=max_cost_usd,
            hc_binary=hc_binary,
            environment_fingerprint=environment_fingerprint,
            trial_runner=trial_runner,
        )
        for gid in prop_report.registered_genome_ids
    )
    canaries = verifier.evaluate_live_canaries(
        task_category=prop_report.task_category,
        environment_fingerprint=environment_fingerprint,
    )
    synced = _flush_verdicts_to_neon_if_enabled(ledger, telemetry_sink=telemetry_sink)
    return RsiCycleReport(
        task_category=prop_report.task_category,
        session=session,
        propose=prop_report,
        verifications=verifications,
        canary_evaluations=canaries,
        telemetry_synced_verdicts=synced,
    )


def _format_propose(rep: ProposeReport) -> str:
    lines = [
        f"rsi propose ({rep.task_category}, session={rep.session}, run={rep.run_id}): "
        f"{len(rep.registered_genome_ids)} registered, {len(rep.outcomes)} evaluated"
    ]
    for o in rep.outcomes:
        err_part = f"  errors={'; '.join(o.errors)}" if o.errors else ""
        lines.append(f"  {o.proposal_id}  {o.genome_id or '-':<24}  {o.status}{err_part}")
    return "\n".join(lines)


def _format_verify(rep: VerificationReport) -> str:
    lines = [
        f"rsi verify {rep.genome_id} ({rep.task_category}): "
        f"{rep.initial_stage} -> {rep.final_stage} (accepted={rep.accepted})"
    ]
    for t in rep.tiers:
        extra = f"  reason={t.rejection_reason}" if t.rejection_reason else ""
        lines.append(f"  tier={t.tier:<10}  {t.verdict_code}{extra}")
    return "\n".join(lines)


def _format_cycle(rep: RsiCycleReport) -> str:
    lines = [_format_propose(rep.propose)]
    for v in rep.verifications:
        lines.append(_format_verify(v))
    for c in rep.canary_evaluations:
        lines.append(
            f"  canary {c.genome_id}: runs={c.canary_runs}/{c.min_canary_runs} "
            f"stage={c.final_stage} ({c.reason})"
        )
    if rep.telemetry_synced_verdicts:
        lines.append(f"  telemetry: synced {rep.telemetry_synced_verdicts} verdict(s)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swarmh rsi",
        description="Run Meta-Swarm RSI propose, verify, or closed-loop cycle.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_prop = sub.add_parser("propose", help="Run a bounded Meta-Swarm Proposer run")
    p_prop.add_argument("--category", default=None)
    p_prop.add_argument("--session", choices=("fake", "hc"), default="fake")
    p_prop.add_argument("--count", type=int, default=3)
    p_prop.add_argument("--harness", default="agy")
    p_prop.add_argument("--model", default="neon")
    p_prop.add_argument("--effort", default="medium")
    p_prop.add_argument("--max-wall-seconds", type=float, default=120.0)
    p_prop.add_argument("--max-cost-usd", type=float, default=1.0)
    p_prop.add_argument("--learning-home", default=None)
    p_prop.add_argument("--json", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify a hypothesis genome across Tiers 1-3")
    p_ver.add_argument("genome_id")
    p_ver.add_argument("--session", choices=("fake", "hc"), default="fake")
    p_ver.add_argument("--seeds", default="0")
    p_ver.add_argument("--tasks", default=None)
    p_ver.add_argument("--harness", default="agy")
    p_ver.add_argument("--model", default="neon")
    p_ver.add_argument("--effort", default="medium")
    p_ver.add_argument("--max-wall-seconds", type=float, default=120.0)
    p_ver.add_argument("--max-cost-usd", type=float, default=1.0)
    p_ver.add_argument("--learning-home", default=None)
    p_ver.add_argument("--json", action="store_true")

    p_cyc = sub.add_parser("cycle", help="Run one budget-capped closed RSI loop")
    p_cyc.add_argument("--category", default=None)
    p_cyc.add_argument("--session", choices=("fake", "hc"), default="fake")
    p_cyc.add_argument("--count", type=int, default=2)
    p_cyc.add_argument("--seeds", default="0")
    p_cyc.add_argument("--tasks", default=None)
    p_cyc.add_argument("--harness", default="agy")
    p_cyc.add_argument("--model", default="neon")
    p_cyc.add_argument("--effort", default="medium")
    p_cyc.add_argument("--max-wall-seconds", type=float, default=120.0)
    p_cyc.add_argument("--max-cost-usd", type=float, default=1.0)
    p_cyc.add_argument("--learning-home", default=None)
    p_cyc.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv) if argv is not None else None)
    lhome = resolve_learning_home(args.learning_home)
    ledger = SqliteLedgerAdapter(lhome / "ledger.db")
    store = make_default_genome_store(lhome)
    try:
        if args.action == "propose":
            rep = MetaSwarmProposer(ledger, store).propose(
                task_category=args.category,
                session=args.session,
                count=args.count,
                harness=args.harness,
                model=args.model,
                effort=args.effort,
                max_wall_seconds=args.max_wall_seconds,
                max_cost_usd=args.max_cost_usd,
            )
            print(
                json.dumps(rep.to_dict(), indent=2, sort_keys=True)
                if args.json
                else _format_propose(rep)
            )
            return 0
        if args.action == "verify":
            seeds = [int(s) for s in str(args.seeds).split(",") if s.strip()] or [0]
            task_ids = (
                [t.strip() for t in str(args.tasks).split(",") if t.strip()] if args.tasks else None
            )
            vrep = MetaVerifier(ledger, store, lhome).verify_genome(
                args.genome_id,
                session=args.session,
                seeds=seeds,
                task_ids=task_ids,
                harness=args.harness,
                model=args.model,
                effort=args.effort,
                max_wall_seconds=args.max_wall_seconds,
                max_cost_usd=args.max_cost_usd,
            )
            print(
                json.dumps(vrep.to_dict(), indent=2, sort_keys=True)
                if args.json
                else _format_verify(vrep)
            )
            return 0
        if args.action == "cycle":
            seeds = [int(s) for s in str(args.seeds).split(",") if s.strip()] or [0]
            task_ids = (
                [t.strip() for t in str(args.tasks).split(",") if t.strip()] if args.tasks else None
            )
            crep = run_rsi_cycle(
                ledger,
                store,
                lhome,
                task_category=args.category,
                session=args.session,
                count=args.count,
                seeds=seeds,
                task_ids=task_ids,
                harness=args.harness,
                model=args.model,
                effort=args.effort,
                max_wall_seconds=args.max_wall_seconds,
                max_cost_usd=args.max_cost_usd,
            )
            print(
                json.dumps(crep.to_dict(), indent=2, sort_keys=True)
                if args.json
                else _format_cycle(crep)
            )
            return 0
    except (KeyError, ValueError, OSError, BenchError) as exc:
        print(f"swarmh rsi: {exc}", file=sys.stderr)
        return 2
    finally:
        ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CanaryEvaluationReport",
    "MetaVerifier",
    "RsiCycleReport",
    "TierCheckSummary",
    "TrialRunner",
    "VerificationReport",
    "main",
    "run_rsi_cycle",
]
