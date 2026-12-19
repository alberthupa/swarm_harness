"""Built-in v1 decision plugins: none, unanimity, majority, best_of_n, truth_wins (M5-T4)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    DecisionResult,
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    RunId,
    configured_deterministic_decision_binding,
    find_verified_independent_evaluation,
    resolve_revision_stances,
)


def _target_candidates(
    state: Mapping[str, Any],
    event: Event,
) -> dict[str, Mapping[str, Any]]:
    raw_cands = state.get("candidates")
    if not isinstance(raw_cands, Mapping):
        return {}
    requested = event.payload.get("candidate_ids")
    allowed_ids: set[str] | None = None
    if isinstance(requested, (list, tuple)) and requested:
        allowed_ids = {str(cid) for cid in requested}

    result: dict[str, Mapping[str, Any]] = {}
    for cid, rec in sorted(raw_cands.items()):
        if not isinstance(rec, Mapping):
            continue
        if allowed_ids is not None and str(cid) not in allowed_ids:
            continue
        result[str(cid)] = rec
    return result


def _current_revision_approvers(cand: Mapping[str, Any]) -> set[str]:
    """Reviewers whose latest stance on the current revision is approval (M6-T1)."""
    return set(resolve_revision_stances(cand).approvers)


def _has_current_revision_objections(cand: Mapping[str, Any]) -> bool:
    """True iff some reviewer's latest stance on the current revision is an objection."""
    return resolve_revision_stances(cand).has_unresolved_objections


def _required_voters(state: Mapping[str, Any], config: Mapping[str, Any]) -> list[str]:
    explicit = config.get("voters")
    if isinstance(explicit, (list, tuple)) and explicit:
        return sorted({str(v) for v in explicit})
    raw_active = state.get("active_agents")
    if isinstance(raw_active, (list, tuple)) and raw_active:
        return sorted({str(v) for v in raw_active})
    return []


def _latest_independent_score(
    candidate_id: str,
    *,
    author_id: str,
    candidate_revision: int,
    evaluations: Mapping[str, Any],
    score_key: str,
    require_constraints_satisfied: bool,
) -> tuple[str, float] | None:
    best: tuple[int, str, float] | None = None
    for eval_id, rec in evaluations.items():
        if not isinstance(rec, Mapping):
            continue
        if str(rec.get("category", "")) not in {"artifact", "both"}:
            continue
        if bool(rec.get("stale", False)):
            continue
        evaluator_id = rec.get("evaluator_id")
        if not isinstance(evaluator_id, str) or not evaluator_id.strip():
            continue
        if evaluator_id == author_id or evaluator_id == f"agent:{author_id}":
            continue
        cand_revs = rec.get("candidate_revisions")
        if (
            isinstance(cand_revs, Mapping)
            and candidate_id in cand_revs
            and int(cand_revs[candidate_id]) != candidate_revision
        ):
            continue
        artifact = rec.get("artifact")
        if not isinstance(artifact, Mapping):
            continue
        if require_constraints_satisfied:
            constraints = artifact.get("constraints_satisfied")
            if not isinstance(constraints, Mapping) or constraints.get(candidate_id) is not True:
                continue
        scores = artifact.get("scores")
        if not isinstance(scores, Mapping) or candidate_id not in scores:
            continue
        cand_score_entry = scores[candidate_id]
        val: float | None = None
        if isinstance(cand_score_entry, Mapping):
            raw_val = cand_score_entry.get(score_key)
            if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                val = float(raw_val)
        elif isinstance(cand_score_entry, (int, float)) and not isinstance(cand_score_entry, bool):
            val = float(cand_score_entry)
        if val is None:
            continue
        at_seq = int(rec.get("at_seq", 0))
        if best is None or (at_seq, str(eval_id)) > (best[0], best[1]):
            best = (at_seq, str(eval_id), val)
    if best is None:
        return None
    return best[1], best[2]


class _BaseDecisionPlugin:
    """Shared lifecycle scaffolding for pure deterministic decision plugins."""

    _plugin_id: str = ""
    _version: str = "1.0.0"

    def __init__(self) -> None:
        self._configs: dict[RunId, dict[str, Any]] = {}

    @property
    def id(self) -> str:
        return self._plugin_id

    @property
    def version(self) -> str:
        return self._version

    @property
    def kind(self) -> PluginKind:
        return PluginKind.DECISION

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {}}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._configs[ctx.run_id] = dict(config)
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        self._configs.pop(ctx.run_id, None)
        return ()

    def _config(self, run_id: RunId) -> Mapping[str, Any]:
        return self._configs.get(run_id, {})

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        raise NotImplementedError

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type != "decision.requested":
            return ()
        candidates = _target_candidates(ctx.state, event)
        result = self._decide(ctx, event, candidates, self._config(ctx.run_id))
        return (Done(result=result),)


class NoneDecisionPlugin(_BaseDecisionPlugin):
    """Preserves all candidates without selecting a winner (exploratory phases)."""

    _plugin_id = "none"

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        preserved = tuple(sorted(candidates.keys()))
        return DecisionResult(
            protocol=self.id,
            accepted=False,
            selected_candidate_id=None,
            preserved_candidate_ids=preserved,
            rationale="Decision protocol 'none' preserves all candidates without selection",
        )


class UnanimityDecisionPlugin(_BaseDecisionPlugin):
    """Selects a candidate iff every required voter approved its current revision (0 objections)."""

    _plugin_id = "unanimity"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "voters": {"type": "array"},
                "min_voters": {"type": "integer", "minimum": 1},
                "require_constraints_satisfied": {"type": "boolean"},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        require_constraints = bool(config.get("require_constraints_satisfied", False))
        raw_evals = ctx.state.get("evaluations")
        eval_map = raw_evals if isinstance(raw_evals, Mapping) else {}
        voters = _required_voters(ctx.state, config)
        min_voters = int(config.get("min_voters", 1))
        if len(voters) < min_voters:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=(
                    f"Unanimity requires at least {min_voters} active voter(s), found {len(voters)}"
                ),
            )
        voter_set = set(voters)
        qualifying: list[tuple[int, str]] = []
        vetoed: list[str] = []
        for cid, cand in sorted(candidates.items()):
            if _has_current_revision_objections(cand):
                continue
            approvers = _current_revision_approvers(cand)
            if not voter_set.issubset(approvers):
                continue
            if require_constraints and (
                find_verified_independent_evaluation(
                    cid,
                    candidate_author_id=str(cand.get("author_id", "")),
                    candidate_revision=int(cand.get("current_revision", 1)),
                    evaluation_results=eval_map,
                )
                is None
            ):
                # Peers agree, but no independent evaluation of *this* revision passed its
                # constraints (e.g. document rules, M6-T6): not an acceptable result.
                vetoed.append(cid)
                continue
            qualifying.append((int(cand.get("current_revision", 1)), cid))

        if not qualifying:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=(
                    f"Unanimously approved candidate(s) {vetoed} failed or lack an independent "
                    "evaluation of their current revision with constraints satisfied"
                    if vetoed
                    else f"No candidate achieved unanimous approval from voters {voters} "
                    "on its current revision without objections"
                ),
            )

        qualifying.sort(key=lambda pair: (-pair[0], pair[1]))
        winner = qualifying[0][1]
        preserved = tuple(cid for cid in sorted(candidates.keys()) if cid != winner)
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner,
            preserved_candidate_ids=preserved,
            rationale=f"Candidate '{winner}' unanimously approved by {voters}",
            metadata={"voters": voters},
        )


class MajorityDecisionPlugin(_BaseDecisionPlugin):
    """Selects a candidate receiving strictly > quorum_fraction (default 0.5) of voter approvals."""

    _plugin_id = "majority"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "voters": {"type": "array"},
                "quorum_fraction": {"type": "number"},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        voters = _required_voters(ctx.state, config)
        if not voters or not candidates:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale="Majority requires at least one voter and one candidate",
            )
        voter_set = set(voters)
        threshold = float(config.get("quorum_fraction", 0.5))
        counts: list[tuple[int, str]] = []
        scores: dict[str, float] = {}
        for cid, cand in sorted(candidates.items()):
            votes = len(_current_revision_approvers(cand) & voter_set)
            frac = votes / len(voters)
            scores[cid] = round(frac, 6)
            if frac > threshold:
                counts.append((votes, cid))

        if not counts:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=f"No candidate exceeded majority threshold ({threshold:.2f})",
                scores=scores,
            )

        counts.sort(key=lambda pair: (-pair[0], pair[1]))
        if len(counts) >= 2 and counts[0][0] == counts[1][0]:
            tied = [cid for votes, cid in counts if votes == counts[0][0]]
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=f"Majority tie between candidates {tied} ({counts[0][0]} votes each)",
                scores=scores,
            )

        winner = counts[0][1]
        preserved = tuple(cid for cid in sorted(candidates.keys()) if cid != winner)
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner,
            preserved_candidate_ids=preserved,
            rationale=(f"Candidate '{winner}' won majority ({counts[0][0]}/{len(voters)} voters)"),
            scores=scores,
        )


class BestOfNDecisionPlugin(_BaseDecisionPlugin):
    """Ranks candidates by independent evaluator score and selects the top-scoring candidate."""

    _plugin_id = "best_of_n"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "score_key": {"type": "string"},
                "min_candidates": {"type": "integer", "minimum": 1},
                "preserve_top_k": {"type": "integer", "minimum": 0},
                "require_constraints_satisfied": {"type": "boolean"},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        score_key = str(config.get("score_key", "composite"))
        min_candidates = int(config.get("min_candidates", 1))
        preserve_top_k = int(config.get("preserve_top_k", 2))
        require_constraints = bool(config.get("require_constraints_satisfied", False))
        evaluations = ctx.state.get("evaluations")
        eval_map = evaluations if isinstance(evaluations, Mapping) else {}

        ranked: list[tuple[float, str, str]] = []
        scores: dict[str, float] = {}
        for cid, cand in sorted(candidates.items()):
            found = _latest_independent_score(
                cid,
                author_id=str(cand.get("author_id", "")),
                candidate_revision=int(cand.get("current_revision", 1)),
                evaluations=eval_map,
                score_key=score_key,
                require_constraints_satisfied=require_constraints,
            )
            if found is not None:
                eval_id, val = found
                scores[cid] = val
                ranked.append((val, cid, eval_id))

        if len(ranked) < min_candidates:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=(
                    f"Best-of-N requires at least {min_candidates} independently scored "
                    f"candidate(s), found {len(ranked)}"
                ),
                scores=scores,
            )

        ranked.sort(key=lambda item: (-item[0], item[1]))
        winner_score, winner_id, winner_eval_id = ranked[0]
        runners_up = tuple(cid for _, cid, _ in ranked[1 : 1 + preserve_top_k])
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner_id,
            preserved_candidate_ids=runners_up,
            rationale=(
                f"Candidate '{winner_id}' achieved top '{score_key}' score "
                f"({winner_score:.4f}) in independent evaluation '{winner_eval_id}'"
            ),
            verified_by_eval_id=winner_eval_id,
            scores=scores,
        )


class TruthWinsDecisionPlugin(_BaseDecisionPlugin):
    """Selects highest-scoring candidate strictly gated on independent constraint verification.

    Hard invariant (arch_summary.md §9):
    `truth_wins` CANNOT resolve to accepted based on peer applause or self-assertion.
    It strictly requires an independent artifact evaluation (`evaluator_id != author_id`)
    bound to the candidate's current revision with `constraints_satisfied[cid] == True`.
    """

    _plugin_id = "truth_wins"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "score_key": {"type": "string"},
                "direction": {"type": "string", "enum": ["maximize", "minimize"]},
                "min_composite_score": {"type": "number"},
                "preserve_top_k": {"type": "integer", "minimum": 0},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        evaluations = ctx.state.get("evaluations")
        eval_map = evaluations if isinstance(evaluations, Mapping) else {}
        raw_reqs = ctx.state.get("evaluation_requests")
        req_map = raw_reqs if isinstance(raw_reqs, Mapping) else None
        raw_evals = ctx.state.get("evaluators")
        eval_list = list(raw_evals) if isinstance(raw_evals, (list, tuple)) else []
        req_eval_id, req_spec_digest = configured_deterministic_decision_binding(eval_list)
        score_key = str(config.get("score_key") or "composite").strip() or "composite"
        direction = (
            "minimize" if str(config.get("direction", "maximize")) == "minimize" else "maximize"
        )
        min_score_raw = config.get("min_composite_score")
        min_score = float(min_score_raw) if min_score_raw is not None else None
        preserve_top_k = int(config.get("preserve_top_k", 2))
        req_criteria_raw = ctx.state.get("approved_objective_revision")
        req_criteria = int(req_criteria_raw) if req_criteria_raw is not None else None

        verified: list[tuple[float, str, str]] = []
        scores: dict[str, float] = {}
        for cid, cand in sorted(candidates.items()):
            cur_rev = int(cand.get("current_revision", 1))
            pub_id: str | None = None
            raw_revs = cand.get("revisions")
            if isinstance(raw_revs, (list, tuple)):
                for r in reversed(raw_revs):
                    if isinstance(r, Mapping) and int(r.get("revision", -1)) == cur_rev:
                        actor_info = r.get("actor")
                        if isinstance(actor_info, Mapping) and actor_info.get("id"):
                            pub_id = str(actor_info["id"])
                        break
            found = find_verified_independent_evaluation(
                cid,
                candidate_author_id=str(cand.get("author_id", "")),
                candidate_revision=cur_rev,
                evaluation_results=eval_map,
                required_criteria_revision=req_criteria,
                evaluation_requests=req_map,
                candidate_publisher_id=pub_id,
                required_spec_digest=req_spec_digest,
                required_evaluator_id=req_eval_id,
            )
            if found is None:
                continue
            eval_id, composite = found
            if min_score is not None and composite < min_score:
                continue
            rank_val = composite
            if score_key != "composite":
                eval_rec = eval_map.get(eval_id)
                art = eval_rec.get("artifact") if isinstance(eval_rec, Mapping) else None
                sc_map = art.get("scores") if isinstance(art, Mapping) else None
                cand_sc = sc_map.get(cid) if isinstance(sc_map, Mapping) else None
                if isinstance(cand_sc, Mapping):
                    raw_metric = cand_sc.get(score_key)
                    if isinstance(raw_metric, (int, float)) and not isinstance(raw_metric, bool):
                        rank_val = float(raw_metric)
            scores[cid] = rank_val
            verified.append((rank_val, cid, eval_id))

        if not verified:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                selected_candidate_id=None,
                preserved_candidate_ids=tuple(sorted(candidates.keys())),
                rationale=(
                    "Truth-wins cannot accept: no candidate has an independent artifact "
                    "evaluation with constraints_satisfied == true"
                ),
                requires_independent_eval=True,
                scores=scores,
            )

        sign = 1.0 if direction == "minimize" else -1.0
        verified.sort(key=lambda item: (sign * item[0], item[1]))
        winner_score, winner_id, winner_eval_id = verified[0]
        runners_up = tuple(cid for _, cid, _ in verified[1 : 1 + preserve_top_k])
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner_id,
            preserved_candidate_ids=runners_up,
            rationale=(
                f"Candidate '{winner_id}' verified by independent evaluation "
                f"'{winner_eval_id}' (constraints_satisfied=true, {score_key}={winner_score:.4f})"
            ),
            verified_by_eval_id=winner_eval_id,
            requires_independent_eval=True,
            scores=scores,
        )


def create_builtin_decision_plugins() -> tuple[
    NoneDecisionPlugin,
    UnanimityDecisionPlugin,
    MajorityDecisionPlugin,
    BestOfNDecisionPlugin,
    TruthWinsDecisionPlugin,
]:
    """Instantiate all five M5 v1 decision protocol plugins."""
    return (
        NoneDecisionPlugin(),
        UnanimityDecisionPlugin(),
        MajorityDecisionPlugin(),
        BestOfNDecisionPlugin(),
        TruthWinsDecisionPlugin(),
    )


__all__ = [
    "BestOfNDecisionPlugin",
    "MajorityDecisionPlugin",
    "NoneDecisionPlugin",
    "TruthWinsDecisionPlugin",
    "UnanimityDecisionPlugin",
    "create_builtin_decision_plugins",
]
