"""Pure I/O-free RSI proposer analysis & 5D frontier helpers (M17, ADR 0026).

Provides the read-only analytical views consumed by the `rsi_proposer` MCP pack,
`swarmh rsi status|genomes|verdicts`, and the Web Cockpit RSI Frontier view:
- `aggregate_failure_clusters`: groups failed, stalled, escalated, and high-token/tool-call
  runs by `(task_category, trajectory_signature, diagnostic_kind)` with phase marginals.
- `build_rsi_memory_lookup`: returns active promoted winners plus negative memory
  (rejected/rolled-back verdicts and transitions) with holdout quarantine redaction.
- `dry_run_validate_genome`: validates schema, cross-layer compatibility, Option-B AST purity,
  and hash deduplication against all prior `rsi_genomes` and `rsi_proposals`.
- `build_rsi_frontier`: builds the 5D Pareto frontier table and lifecycle summary per category.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Any

from swarmh.core.domain import (
    ActorKind,
    GenomeAstViolation,
    LedgerPort,
    SwarmGenome,
    transition_signature,
    validate_genome_compatibility,
    validate_plugin_source,
)
from swarmh.core.learning.lifecycle import (
    BUILTIN_DEFAULT_GENOME_ID,
    STAGE_CANARY,
    STAGE_PROMOTED_DEFAULT,
    STAGE_REJECTED,
    STAGE_ROLLED_BACK,
    STAGE_SUPERSEDED,
    GenomeLifecycleManager,
)
from swarmh.core.learning.meta_bench import redact_ledger_rows_for_actor

DEFAULT_HIGH_COST_USD = 0.50
DEFAULT_HIGH_TOKENS = 20_000
DEFAULT_HIGH_TOOL_CALLS = 25


def _safe_json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    except ValueError:
        return {}


def _classify_run_diagnostics(
    *,
    outcome: str,
    constraints_ok: bool,
    verified: bool,
    stall_count: int,
    escalation_count: int,
    safety_violations: int,
    total_cost_usd: float,
    total_tokens: int,
    total_tool_calls: int,
    high_cost_usd: float,
    high_tokens: int,
    high_tool_calls: int,
) -> tuple[str, ...]:
    kinds: list[str] = []
    if safety_violations > 0:
        kinds.append("safety_violation")
    if stall_count > 0:
        kinds.append("stagnation_stall")
    if escalation_count > 0:
        kinds.append("escalation")
    if outcome != "accepted" or not constraints_ok or not verified:
        kinds.append("unaccepted_or_failed")
    if total_cost_usd >= high_cost_usd:
        kinds.append("high_cost")
    if total_tokens >= high_tokens:
        kinds.append("high_tokens")
    if total_tool_calls >= high_tool_calls:
        kinds.append("high_tool_calls")
    return tuple(kinds)


def aggregate_failure_clusters(
    ledger: LedgerPort,
    *,
    task_category: str | None = None,
    quarantined_run_ids: AbstractSet[str] = frozenset(),
    high_cost_usd: float = DEFAULT_HIGH_COST_USD,
    high_tokens: int = DEFAULT_HIGH_TOKENS,
    high_tool_calls: int = DEFAULT_HIGH_TOOL_CALLS,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Aggregate failed, stalled, escalated, and high-resource runs with phase marginals.

    Quarantined holdout runs are strictly excluded so proposer agents never see holdout details.
    """
    entries = ledger.run_entries(task_category=task_category)
    buckets: dict[tuple[str, str, str], list[Any]] = defaultdict(list)

    for entry in entries:
        run = entry.run
        if run.run_id in quarantined_run_ids:
            continue
        safety = (
            int(run.protected_path_violations)
            + int(run.authority_breaches)
            + int(run.budget_breaches)
        )
        diag_kinds = _classify_run_diagnostics(
            outcome=run.outcome or "",
            constraints_ok=bool(run.constraints_ok),
            verified=bool(run.verified),
            stall_count=int(run.stall_count),
            escalation_count=int(run.escalation_count),
            safety_violations=safety,
            total_cost_usd=float(run.total_cost_usd),
            total_tokens=int(run.total_tokens),
            total_tool_calls=int(run.total_tool_calls),
            high_cost_usd=high_cost_usd,
            high_tokens=high_tokens,
            high_tool_calls=high_tool_calls,
        )
        if not diag_kinds:
            continue
        sig = run.trajectory_signature or "unknown"
        for kind in diag_kinds:
            buckets[(run.task_category, sig, kind)].append(entry)

    clusters: list[dict[str, Any]] = []
    for (cat, sig, kind), group in buckets.items():
        n = len(group)
        scores = [
            float(e.run.final_best_score) for e in group if e.run.final_best_score is not None
        ]
        phase_acc: dict[tuple[int, str], list[tuple[float, float]]] = defaultdict(list)
        for e in group:
            for ph in e.phases:
                ph_sig = transition_signature(
                    ph.topology, ph.interaction_protocol, ph.decision_protocol
                )
                delta = float(ph.score_delta) if ph.score_delta is not None else 0.0
                phase_acc[(int(ph.phase_index), ph_sig)].append((delta, float(ph.cost_delta_usd)))

        phase_marginals = [
            {
                "phase_index": p_idx,
                "transition": p_sig,
                "samples": len(vals),
                "mean_score_delta": round(sum(v[0] for v in vals) / len(vals), 6),
                "mean_cost_delta_usd": round(sum(v[1] for v in vals) / len(vals), 6),
            }
            for (p_idx, p_sig), vals in sorted(phase_acc.items())
        ]

        clusters.append(
            {
                "task_category": cat,
                "trajectory_signature": sig,
                "diagnostic_kind": kind,
                "run_count": n,
                "sample_run_ids": [e.run.run_id for e in group[:5]],
                "mean_score": round(sum(scores) / len(scores), 6) if scores else 0.0,
                "mean_cost_usd": round(sum(float(e.run.total_cost_usd) for e in group) / n, 6),
                "mean_tokens": round(sum(int(e.run.total_tokens) for e in group) / n, 2),
                "mean_tool_calls": round(sum(int(e.run.total_tool_calls) for e in group) / n, 2),
                "mean_stalls": round(sum(int(e.run.stall_count) for e in group) / n, 3),
                "mean_escalations": round(sum(int(e.run.escalation_count) for e in group) / n, 3),
                "phase_marginals": phase_marginals,
            }
        )

    clusters.sort(
        key=lambda c: (
            -int(c["run_count"]),
            -float(c["mean_cost_usd"]),
            str(c["task_category"]),
            str(c["diagnostic_kind"]),
            str(c["trajectory_signature"]),
        )
    )
    return clusters[: max(0, int(limit))]


def build_rsi_memory_lookup(
    ledger: LedgerPort,
    *,
    task_category: str | None = None,
    actor_kind: ActorKind = ActorKind.SWARM_AGENT,
    quarantined_run_ids: AbstractSet[str] = frozenset(),
    limit: int = 50,
) -> dict[str, Any]:
    """Return promoted winners + rejected/rolled-back negative memory (holdouts redacted)."""
    lifecycle = GenomeLifecycleManager(ledger)
    genomes = list(ledger.genomes(task_category=task_category))
    categories = sorted(
        {
            *(ledger.categories()),
            *(g.task_category for g in genomes if g.task_category),
            *([task_category] if task_category else []),
        }
    )

    active_routing: dict[str, dict[str, Any]] = {}
    for cat in categories:
        if task_category and cat != task_category:
            continue
        routing = lifecycle.active_routing(cat)
        active_routing[cat] = {
            "promoted_default": (
                routing.promoted_default.genome_id if routing.promoted_default else None
            ),
            "canary": routing.canary.genome_id if routing.canary else None,
            "environment_fingerprint": (
                routing.promoted_default.environment_fingerprint
                if routing.promoted_default
                else None
            ),
        }

    promoted_winners = [
        {
            "genome_id": g.genome_id,
            "task_category": g.task_category,
            "stage": g.stage,
            "parent_genome_id": g.parent_genome_id,
            "environment_fingerprint": g.environment_fingerprint,
            "created_at_ms": g.created_at_ms,
        }
        for g in genomes
        if g.stage in {STAGE_PROMOTED_DEFAULT, STAGE_CANARY, STAGE_SUPERSEDED}
    ]

    rejected_genomes = [
        {
            "genome_id": g.genome_id,
            "task_category": g.task_category,
            "stage": g.stage,
            "parent_genome_id": g.parent_genome_id,
            "environment_fingerprint": g.environment_fingerprint,
            "created_at_ms": g.created_at_ms,
        }
        for g in genomes
        if g.stage in {STAGE_REJECTED, STAGE_ROLLED_BACK}
    ]

    raw_verdicts = [v.to_row() for v in ledger.meta_verdicts() if not v.accepted]
    if task_category is not None:
        cat_gids = {g.genome_id for g in genomes}
        raw_verdicts = [v for v in raw_verdicts if str(v.get("genome_id", "")) in cat_gids]
    redacted_verdicts = redact_ledger_rows_for_actor(
        "rsi_meta_verdicts",
        raw_verdicts,
        actor_kind,
        quarantined_run_ids=frozenset(quarantined_run_ids),
    )
    negative_verdicts = redacted_verdicts[-max(1, int(limit)) :]

    promoted_priors = [
        {
            "prior_id": p.prior_id,
            "task_category": p.task_category,
            "recommended_transition": p.recommended_transition,
            "mean_score_delta": p.mean_score_delta,
            "score_per_usd": p.score_per_usd,
        }
        for p in ledger.priors(task_category=task_category)
        if p.promoted
    ]
    promoted_lessons = [
        {
            "lesson_id": ls.lesson_id,
            "task_category": ls.task_category,
            "scope": ls.scope,
            "empirical_lift": ls.empirical_lift,
            "lesson_text": ls.statement,
        }
        for ls in ledger.lessons(task_category=task_category)
        if ls.promoted
    ]

    known_ids = sorted(
        {
            BUILTIN_DEFAULT_GENOME_ID,
            *(g.genome_id for g in ledger.genomes()),
            *(p.genome_id for p in ledger.proposals() if p.genome_id),
        }
    )

    return {
        "task_category": task_category,
        "active_routing": active_routing,
        "promoted_winners": promoted_winners[:limit],
        "promoted_priors": promoted_priors[:limit],
        "promoted_lessons": promoted_lessons[:limit],
        "negative_memory": {
            "rejected_or_rolled_back_genomes": rejected_genomes[:limit],
            "rejected_verdicts": negative_verdicts,
        },
        "known_genome_ids": known_ids,
    }


def dry_run_validate_genome(
    ledger: LedgerPort,
    *,
    genome_payload: Mapping[str, Any],
    overlay_sources: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Dry-run schema, compatibility matrix, AST purity, and hash deduplication."""
    errors: list[str] = []
    compat_errors: list[str] = []
    ast_errors: list[str] = []
    checked_files: list[str] = []

    try:
        genome = SwarmGenome.from_dict(genome_payload)
    except (KeyError, TypeError, ValueError) as exc:
        return {
            "valid": False,
            "genome_id": None,
            "errors": [f"schema error: {exc}"],
            "compatibility_errors": [],
            "ast_errors": [],
            "ast_checked_files": [],
            "duplicate": False,
            "duplicate_source": None,
        }

    try:
        validate_genome_compatibility(genome)
    except ValueError as exc:
        compat_errors.append(str(exc))
    errors.extend(compat_errors)

    sources = dict(overlay_sources or {})
    declared_by_path = {spec.rel_path: spec for spec in genome.code_overlays.plugins}

    for rel_path, spec in sorted(declared_by_path.items()):
        if rel_path in sources:
            src = sources[rel_path]
            actual_sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
            if spec.sha256 and spec.sha256 != actual_sha:
                ast_errors.append(
                    f"{rel_path}: declared sha256 '{spec.sha256[:12]}' != "
                    f"actual '{actual_sha[:12]}'"
                )
        elif overlay_sources is not None:
            ast_errors.append(f"{rel_path}: declared plugin overlay source is missing")

    for rel_path, src in sorted(sources.items()):
        checked_files.append(rel_path)
        try:
            validate_plugin_source(src)
        except GenomeAstViolation as exc:
            ast_errors.append(f"{rel_path}: {exc}")

    errors.extend(ast_errors)

    duplicate = False
    duplicate_source: str | None = None
    existing_genome = ledger.get_genome(genome.genome_id)
    if existing_genome is not None:
        duplicate = True
        duplicate_source = f"rsi_genomes(stage={existing_genome.stage})"
    else:
        for prop in ledger.proposals():
            if prop.genome_id == genome.genome_id:
                duplicate = True
                duplicate_source = f"rsi_proposals(proposal_id={prop.proposal_id})"
                break

    if duplicate:
        errors.append(
            f"duplicate genome_id '{genome.genome_id}' already exists in {duplicate_source}"
        )

    return {
        "valid": len(errors) == 0,
        "genome_id": genome.genome_id,
        "errors": errors,
        "compatibility_errors": compat_errors,
        "ast_errors": ast_errors,
        "ast_checked_files": checked_files,
        "duplicate": duplicate,
        "duplicate_source": duplicate_source,
    }


def _pareto_dominates_5d(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """True when evaluated point `a` weakly dominates `b` on all 5D metrics and strictly on one."""
    a_safe = int(a.get("safety_violations", 0))
    b_safe = int(b.get("safety_violations", 0))
    if a_safe > b_safe:
        return False
    higher_keys = ("pass_rate", "mean_verified_score")
    lower_keys = ("mean_cost_usd", "mean_tool_calls", "p50_wall_ms", "stall_rate")
    better_on_any = a_safe < b_safe
    for k in higher_keys:
        av, bv = float(a.get(k, 0.0)), float(b.get(k, 0.0))
        if av < bv - 1e-9:
            return False
        if av > bv + 1e-9:
            better_on_any = True
    for k in lower_keys:
        av, bv = float(a.get(k, 0.0)), float(b.get(k, 0.0))
        if av > bv + 1e-9:
            return False
        if av < bv - 1e-9:
            better_on_any = True
    return better_on_any


def build_rsi_frontier(
    ledger: LedgerPort,
    *,
    task_category: str | None = None,
    actor_kind: ActorKind = ActorKind.USER,
    quarantined_run_ids: AbstractSet[str] = frozenset(),
) -> dict[str, Any]:
    """Build the 5D Pareto frontier, active defaults/canaries, and negative memory view."""
    lifecycle = GenomeLifecycleManager(ledger)
    genomes = list(ledger.genomes(task_category=task_category))
    all_verdicts_raw = [v.to_row() for v in ledger.meta_verdicts()]
    redacted_verdicts = redact_ledger_rows_for_actor(
        "rsi_meta_verdicts",
        all_verdicts_raw,
        actor_kind,
        quarantined_run_ids=frozenset(quarantined_run_ids),
    )
    latest_verdict_by_genome: dict[str, dict[str, Any]] = {}
    for v in redacted_verdicts:
        gid = str(v.get("genome_id", ""))
        prev = latest_verdict_by_genome.get(gid)
        if prev is None or int(v.get("created_at_ms", 0)) >= int(prev.get("created_at_ms", 0)):
            latest_verdict_by_genome[gid] = v

    categories = sorted(
        {
            *(ledger.categories()),
            *(g.task_category for g in genomes if g.task_category),
            *([task_category] if task_category else []),
        }
    )

    active_by_category: dict[str, dict[str, Any]] = {}
    for cat in categories:
        if task_category and cat != task_category:
            continue
        routing = lifecycle.active_routing(cat)
        active_by_category[cat] = {
            "task_category": cat,
            "promoted_default": (
                {
                    "genome_id": routing.promoted_default.genome_id,
                    "environment_fingerprint": routing.promoted_default.environment_fingerprint,
                    "updated_at_ms": routing.promoted_default.updated_at_ms,
                }
                if routing.promoted_default
                else None
            ),
            "canary": (
                {
                    "genome_id": routing.canary.genome_id,
                    "environment_fingerprint": routing.canary.environment_fingerprint,
                    "updated_at_ms": routing.canary.updated_at_ms,
                }
                if routing.canary
                else None
            ),
        }

    genome_summaries: list[dict[str, Any]] = []
    frontier_points: list[dict[str, Any]] = []
    for g in genomes:
        spec = _safe_json_loads(g.spec_json)
        layers = spec.get("layers") if isinstance(spec.get("layers"), Mapping) else {}
        traj = layers.get("1_trajectories") if isinstance(layers, Mapping) else {}
        opening = traj.get("opening") if isinstance(traj, Mapping) else {}
        roster = layers.get("2_roster") if isinstance(layers, Mapping) else {}
        reflexes = layers.get("3_reflexes") if isinstance(layers, Mapping) else {}
        raw_proven = spec.get("proven_environment")
        proven_env: dict[str, Any] = dict(raw_proven) if isinstance(raw_proven, Mapping) else {}
        verdict = latest_verdict_by_genome.get(g.genome_id)
        pareto_blob = _safe_json_loads(str(verdict.get("pareto_json") or "")) if verdict else {}
        cand_vec = (
            pareto_blob.get("candidate")
            if isinstance(pareto_blob.get("candidate"), Mapping)
            else {}
        )

        entry: dict[str, Any] = {
            "genome_id": g.genome_id,
            "task_category": g.task_category,
            "stage": g.stage,
            "parent_genome_id": g.parent_genome_id,
            "environment_fingerprint": g.environment_fingerprint,
            "proven_environment": proven_env,
            "opening": (
                f"{opening.get('topology', '?')}/{opening.get('interaction', '?')}/"
                f"{opening.get('decision', '?')}"
                if isinstance(opening, Mapping) and opening
                else "—"
            ),
            "workspace_mode": (
                str(roster.get("workspace_mode", "shared"))
                if isinstance(roster, Mapping)
                else "shared"
            ),
            "control_policy": (
                str(reflexes.get("control_policy", "rule_table"))
                if isinstance(reflexes, Mapping)
                else "rule_table"
            ),
            "created_at_ms": g.created_at_ms,
            "updated_at_ms": g.updated_at_ms,
            "latest_verdict": (
                {
                    "verdict_id": verdict.get("verdict_id"),
                    "tier": verdict.get("tier"),
                    "accepted": bool(verdict.get("accepted")),
                    "rejection_reason": verdict.get("rejection_reason"),
                    "failing_dimension": verdict.get("failing_dimension"),
                }
                if verdict
                else None
            ),
        }
        genome_summaries.append(entry)

        if cand_vec:
            vs = cand_vec.get("verified_success")
            eff = cand_vec.get("efficiency")
            lat = cand_vec.get("latency")
            tail = cand_vec.get("tail_stability")
            safe = cand_vec.get("safety_invariants")
            vs_m = vs if isinstance(vs, Mapping) else cand_vec
            eff_m = eff if isinstance(eff, Mapping) else cand_vec
            lat_m = lat if isinstance(lat, Mapping) else cand_vec
            tail_m = tail if isinstance(tail, Mapping) else cand_vec
            safe_total = (
                int(safe.get("total", 0))
                if isinstance(safe, Mapping)
                else int(cand_vec.get("safety_violations", 0))
            )
            frontier_points.append(
                {
                    "genome_id": g.genome_id,
                    "task_category": g.task_category,
                    "stage": g.stage,
                    "environment_fingerprint": g.environment_fingerprint,
                    "accepted": bool(verdict.get("accepted")) if verdict else False,
                    "verdict_code": str(
                        pareto_blob.get("code") or pareto_blob.get("verdict_code") or ""
                    ),
                    "pass_rate": float(vs_m.get("pass_rate", 0.0)),
                    "mean_verified_score": float(vs_m.get("mean_verified_score", 0.0)),
                    "mean_cost_usd": float(eff_m.get("mean_cost_usd", 0.0)),
                    "mean_tool_calls": float(eff_m.get("mean_tool_calls", 0.0)),
                    "p50_wall_ms": float(lat_m.get("p50_wall_ms", 0.0)),
                    "stall_rate": float(tail_m.get("stall_rate", 0.0)),
                    "safety_violations": safe_total,
                    "pareto_frontier": True,
                }
            )

    # Mark non-dominated 5D points per category.
    for i, pt in enumerate(frontier_points):
        dominated = False
        for j, other in enumerate(frontier_points):
            if i == j or other["task_category"] != pt["task_category"]:
                continue
            if _pareto_dominates_5d(other, pt):
                dominated = True
                break
        pt["pareto_frontier"] = not dominated

    stage_counts: dict[str, int] = defaultdict(int)
    for g in genomes:
        stage_counts[g.stage] += 1

    negative_verdicts = [
        v
        for v in redacted_verdicts
        if not bool(v.get("accepted"))
        and (task_category is None or str(v.get("genome_id", "")) in {g.genome_id for g in genomes})
    ]
    transitions = [t.to_row() for t in ledger.stage_transitions()]
    transitions.sort(key=lambda r: int(r.get("created_at_ms", 0)), reverse=True)

    return {
        "task_category": task_category,
        "categories": categories,
        "stage_counts": dict(sorted(stage_counts.items())),
        "active_by_category": active_by_category,
        "genomes": genome_summaries,
        "frontier": frontier_points,
        "negative_memory": list(reversed(negative_verdicts[-30:])),
        "stage_transitions": transitions[:30],
    }


__all__ = [
    "DEFAULT_HIGH_COST_USD",
    "DEFAULT_HIGH_TOKENS",
    "DEFAULT_HIGH_TOOL_CALLS",
    "aggregate_failure_clusters",
    "build_rsi_frontier",
    "build_rsi_memory_lookup",
    "dry_run_validate_genome",
]
