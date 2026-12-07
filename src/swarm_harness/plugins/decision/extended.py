"""M9 decision protocols: weighted, Pareto, satisficing, delegated, argument-based, sub-run.

arch_summary.md §11.2 classes:
- deterministic reducers: `weighted`, `pareto`, `satisficing`, `delegated`, `argument_based`;
- agentic sub-swarm: `agentic_subrun` proposes a bounded child run (`run.fork`,
  `purpose=decision`, own config + budget slice) and adopts the child's decision when the fork
  service reports it back (`subrun.reported`).

`satisficing` is truth-based: the DecisionEngine rejects any selection without an independent
evaluation of the current revision with `constraints_satisfied == true` (arch §9), and the
plugin itself only considers independently verified candidates.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain import (
    DecisionResult,
    Done,
    Effects,
    Event,
    PluginContext,
    Primitive,
    ProposedPrimitive,
    RunId,
    find_verified_independent_evaluation,
    resolve_revision_stances,
)
from swarm_harness.plugins.decision.builtin import (
    _BaseDecisionPlugin,
    _latest_independent_score,
    _required_voters,
)


def _preserve_all(candidates: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(sorted(candidates))


def _evaluations(ctx: PluginContext) -> Mapping[str, Any]:
    raw = ctx.state.get("evaluations")
    return raw if isinstance(raw, Mapping) else {}


def _score_vector(
    ctx: PluginContext, cid: str, cand: Mapping[str, Any], keys: list[str]
) -> dict[str, float] | None:
    """Per-objective scores from the latest independent evaluation of the current revision."""
    vector: dict[str, float] = {}
    for key in keys:
        found = _latest_independent_score(
            cid,
            author_id=str(cand.get("author_id", "")),
            candidate_revision=int(cand.get("current_revision", 1)),
            evaluations=_evaluations(ctx),
            score_key=key,
            require_constraints_satisfied=False,
        )
        if found is None:
            return None
        vector[key] = found[1]
    return vector


class WeightedDecisionPlugin(_BaseDecisionPlugin):
    """Weighted voting: each voter's approval of the current revision counts its weight.

    A candidate wins with strictly more than `quorum_fraction` of the total voter weight; a
    current-revision objection subtracts the objector's weight when `objections_count` is set.
    Ties at the top are not decided.
    """

    _plugin_id = "weighted"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "weights": {"type": "object"},
                "voters": {"type": "array"},
                "quorum_fraction": {"type": "number"},
                "objections_count": {"type": "boolean"},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        raw_weights = config.get("weights")
        weights = (
            {str(k): float(v) for k, v in raw_weights.items()}
            if isinstance(raw_weights, Mapping)
            else {}
        )
        voters = sorted(set(_required_voters(ctx.state, config)) | set(weights))
        total = sum(weights.get(v, 1.0) for v in voters)
        if total <= 0 or not candidates:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale="Weighted vote needs positive total voter weight and a candidate",
            )
        threshold = float(config.get("quorum_fraction", 0.5))
        subtract = bool(config.get("objections_count", False))
        scores: dict[str, float] = {}
        for cid, cand in sorted(candidates.items()):
            stances = resolve_revision_stances(cand)
            weight = sum(weights.get(v, 1.0) for v in voters if v in stances.approvers)
            if subtract:
                weight -= sum(weights.get(v, 1.0) for v in voters if v in stances.objectors)
            scores[cid] = round(weight / total, 6)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        top_id, top = ranked[0]
        if top <= threshold or (len(ranked) > 1 and ranked[1][1] == top):
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale=(
                    f"No candidate holds a unique weighted share above {threshold:.2f} "
                    f"(top {top_id}={top:.2f})"
                ),
                scores=scores,
            )
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=top_id,
            preserved_candidate_ids=tuple(c for c, _ in ranked[1:]),
            rationale=f"Candidate '{top_id}' holds {top:.2f} of the voter weight",
            scores=scores,
            metadata={"weights": {v: weights.get(v, 1.0) for v in voters}},
        )


class ParetoDecisionPlugin(_BaseDecisionPlugin):
    """Pareto selection over independent evaluator score vectors.

    `objectives` maps score key -> `max` | `min`. The non-dominated front is preserved. A
    single-member front is selected; a larger front is resolved only by `tie_break` (one of the
    objective keys), otherwise the decision stays open with the whole front preserved.
    """

    _plugin_id = "pareto"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "objectives": {"type": "object"},
                "tie_break": {"type": "string"},
            },
        }

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        raw_obj = config.get("objectives")
        objectives = (
            {str(k): str(v) for k, v in raw_obj.items()}
            if isinstance(raw_obj, Mapping) and raw_obj
            else {"composite": "max"}
        )
        keys = sorted(objectives)
        sign = {k: (-1.0 if objectives[k] == "min" else 1.0) for k in keys}
        vectors: dict[str, dict[str, float]] = {}
        for cid, cand in sorted(candidates.items()):
            vec = _score_vector(ctx, cid, cand, keys)
            if vec is not None:
                vectors[cid] = vec

        def dominates(a: dict[str, float], b: dict[str, float]) -> bool:
            ge = all(sign[k] * a[k] >= sign[k] * b[k] for k in keys)
            gt = any(sign[k] * a[k] > sign[k] * b[k] for k in keys)
            return ge and gt

        front = sorted(
            cid
            for cid, vec in vectors.items()
            if not any(dominates(other, vec) for o, other in vectors.items() if o != cid)
        )
        meta = {"front": front, "vectors": vectors, "objectives": objectives}
        if not front:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale=f"No candidate has independent scores for objectives {keys}",
                metadata=meta,
            )
        winner: str | None = front[0] if len(front) == 1 else None
        tie_break = config.get("tie_break")
        if winner is None and isinstance(tie_break, str) and tie_break in objectives:
            best = sorted(front, key=lambda c: (-sign[tie_break] * vectors[c][tie_break], c))
            if len(best) < 2 or vectors[best[0]][tie_break] != vectors[best[1]][tie_break]:
                winner = best[0]
        if winner is None:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=tuple(front),
                rationale=f"Pareto front {front} has no single winner; all preserved",
                metadata=meta,
            )
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner,
            preserved_candidate_ids=tuple(c for c in front if c != winner),
            rationale=(
                f"Candidate '{winner}' is "
                + (
                    "the only non-dominated candidate"
                    if len(front) == 1
                    else f"best of the front {front} on '{tie_break}'"
                )
            ),
            metadata=meta,
        )


class SatisficingDecisionPlugin(_BaseDecisionPlugin):
    """Satisficing: accept the first verified candidate that is good enough, not the best.

    Truth-based (arch §9): only candidates with an independent evaluation of their current
    revision with constraints satisfied qualify. Among them, the earliest published one whose
    scores meet every `thresholds` entry is selected.
    """

    _plugin_id = "satisficing"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {"thresholds": {"type": "object"}}}

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        raw_thr = config.get("thresholds")
        thresholds = (
            {str(k): float(v) for k, v in raw_thr.items()} if isinstance(raw_thr, Mapping) else {}
        )
        req_raw = ctx.state.get("approved_objective_revision")
        qualifying: list[tuple[int, str, str]] = []
        for cid, cand in candidates.items():
            found = find_verified_independent_evaluation(
                cid,
                candidate_author_id=str(cand.get("author_id", "")),
                candidate_revision=int(cand.get("current_revision", 1)),
                evaluation_results=_evaluations(ctx),
                required_criteria_revision=int(req_raw) if req_raw is not None else None,
            )
            if found is None:
                continue
            vec = _score_vector(ctx, cid, cand, sorted(thresholds)) if thresholds else {}
            if vec is None or any(vec[k] < v for k, v in thresholds.items()):
                continue
            revisions: list[Mapping[str, Any]] = list(cand.get("revisions") or ())
            published = int(revisions[0].get("at_seq", 0)) if revisions else 0
            qualifying.append((published, cid, found[0]))
        if not qualifying:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale=(
                    "Satisficing found no independently verified candidate meeting "
                    f"thresholds {thresholds}"
                ),
                requires_independent_eval=True,
            )
        qualifying.sort()
        _, winner, eval_id = qualifying[0]
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner,
            preserved_candidate_ids=tuple(c for c in sorted(candidates) if c != winner),
            rationale=(
                f"Candidate '{winner}' is the first verified candidate meeting {thresholds} "
                f"(evaluation '{eval_id}')"
            ),
            verified_by_eval_id=eval_id,
            requires_independent_eval=True,
        )


class DelegatedDecisionPlugin(_BaseDecisionPlugin):
    """Delegated authority: one designated delegate's current-revision approval decides.

    Exactly one candidate approved (and not objected to) by the delegate is selected; zero or
    several leave the decision open.
    """

    _plugin_id = "delegated"

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {"delegate": {"type": "string"}}}

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        delegate = config.get("delegate")
        if not isinstance(delegate, str) or not delegate:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale="Delegated decision needs a configured `delegate`",
            )
        chosen = sorted(
            cid
            for cid, cand in candidates.items()
            if delegate in resolve_revision_stances(cand).approvers
        )
        if len(chosen) != 1:
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale=f"Delegate '{delegate}' approved {len(chosen)} candidates ({chosen})",
            )
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=chosen[0],
            preserved_candidate_ids=tuple(c for c in sorted(candidates) if c != chosen[0]),
            rationale=f"Delegate '{delegate}' approved '{chosen[0]}'",
            metadata={"delegate": delegate},
        )


def grounded_extension(attacks: Mapping[str, set[str]], arguments: set[str]) -> set[str]:
    """Grounded semantics: accept what is defended, iterate to the least fixed point (pure)."""
    accepted: set[str] = set()
    defeated: set[str] = set()
    changed = True
    while changed:
        changed = False
        for arg in sorted(arguments - accepted - defeated):
            attackers = {a for a in arguments if arg in attacks.get(a, set())}
            if attackers <= defeated:
                accepted.add(arg)
                changed = True
        for arg in sorted(arguments - accepted - defeated):
            if any(arg in attacks.get(a, set()) for a in accepted):
                defeated.add(arg)
                changed = True
    return accepted


class ArgumentBasedDecisionPlugin(_BaseDecisionPlugin):
    """Argument-based selection over the blackboard's argument graph.

    Arguments are posts with topic `argument`, tagged with a candidate id and `pro` or `con`.
    Attacks are posts with topic `attack` tagged with the post ids they attack; an attack is an
    argument itself and can be attacked. The grounded extension decides which arguments stand.
    A candidate scores (standing pros - standing cons); a unique positive top score wins.
    """

    _plugin_id = "argument_based"

    def _decide(
        self,
        ctx: PluginContext,
        event: Event,
        candidates: Mapping[str, Mapping[str, Any]],
        config: Mapping[str, Any],
    ) -> DecisionResult:
        raw_posts = ctx.state.get("posts", ())
        posts = (
            [p for p in raw_posts if isinstance(p, Mapping)]
            if isinstance(raw_posts, (list, tuple))
            else []
        )
        stance: dict[str, tuple[str, str]] = {}
        attacks: dict[str, set[str]] = {}
        for p in posts:
            pid = str(p.get("post_id"))
            tags = {str(t) for t in p.get("tags", ())}
            if p.get("topic") == "argument":
                cids = sorted(tags & set(candidates))
                polarity = "pro" if "pro" in tags else ("con" if "con" in tags else None)
                if len(cids) == 1 and polarity is not None:
                    stance[pid] = (cids[0], polarity)
            elif p.get("topic") == "attack":
                attacks[pid] = set(tags)
        arguments = set(stance) | set(attacks)
        standing = grounded_extension(attacks, arguments)
        scores = {cid: 0.0 for cid in candidates}
        for pid, (cid, polarity) in stance.items():
            if pid in standing:
                scores[cid] += 1.0 if polarity == "pro" else -1.0
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        meta = {
            "standing_arguments": sorted(a for a in standing if a in stance),
            "defeated_arguments": sorted(a for a in stance if a not in standing),
        }
        if not ranked or ranked[0][1] <= 0 or (len(ranked) > 1 and ranked[1][1] == ranked[0][1]):
            return DecisionResult(
                protocol=self.id,
                accepted=False,
                preserved_candidate_ids=_preserve_all(candidates),
                rationale="No candidate has a unique positive balance of standing arguments",
                scores=scores,
                metadata=meta,
            )
        winner, score = ranked[0]
        return DecisionResult(
            protocol=self.id,
            accepted=True,
            selected_candidate_id=winner,
            preserved_candidate_ids=tuple(c for c, _ in ranked[1:]),
            rationale=f"Candidate '{winner}' leads with {score:+.0f} standing argument(s)",
            scores=scores,
            metadata=meta,
        )


class AgenticSubrunDecisionPlugin(_BaseDecisionPlugin):
    """Agentic sub-run: delegate the decision to a bounded child run (arch §11.2).

    On `decision.requested` it proposes `run.fork(purpose=decision)` at the current seq: the
    child inherits the exact state, switches to `inner_protocol` (default `argument_based`,
    i.e. argument-based selection by a panel; `synthesis`-style or external arbitration panels
    are other inner configs), gets an optional `budget_slice`, and is asked to decide. When the
    fork service reports the child's decision (`subrun.reported`), this plugin adopts it. The
    parent's DecisionEngine still applies its own invariants to the adopted selection.
    """

    _plugin_id = "agentic_subrun"

    def __init__(self) -> None:
        super().__init__()
        self._pending: dict[RunId, str] = {}

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "inner_protocol": {"type": "string"},
                "inner_config": {"type": "object"},
                "interaction": {"type": "object"},
                "budget_slice": {"type": "object"},
            },
        }

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        self._pending.pop(ctx.run_id, None)
        return super().on_deactivate(ctx)

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        cfg = self._config(ctx.run_id)
        if event.type == "decision.requested":
            raw_cands = ctx.state.get("candidates")
            requested = event.payload.get("candidate_ids")
            cand_ids = (
                sorted(str(c) for c in requested)
                if isinstance(requested, (list, tuple)) and requested
                else sorted(raw_cands)
                if isinstance(raw_cands, Mapping)
                else []
            )
            overrides: dict[str, Any] = {
                "decision": {
                    "protocol": str(cfg.get("inner_protocol", "argument_based")),
                    "config": dict(cfg.get("inner_config") or {}),
                }
            }
            if isinstance(cfg.get("interaction"), Mapping):
                overrides["interaction"] = dict(cfg["interaction"])
            params: dict[str, Any] = {
                "purpose": "decision",
                "at_seq": int(ctx.state.get("at_seq", event.seq)),
                "candidate_ids": cand_ids,
                "config_overrides": overrides,
                "apply": [
                    {
                        "primitive": "decision.request",
                        "params": {"candidate_ids": cand_ids, "reason": "decision sub-run"},
                    }
                ],
            }
            if isinstance(cfg.get("budget_slice"), Mapping):
                params["budget_slice"] = dict(cfg["budget_slice"])
            self._pending[ctx.run_id] = str(event.event_id)
            return (
                ProposedPrimitive(
                    primitive=Primitive(name="run.fork", params=params),
                    justification="Delegate the decision to a bounded agentic sub-run",
                    cause=event.event_id,
                ),
            )
        if event.type == "subrun.reported" and self._pending.pop(ctx.run_id, None) is not None:
            payload = event.payload
            selected = payload.get("selected_candidate_id")
            accepted = bool(payload.get("accepted")) and selected is not None
            raw_cands = ctx.state.get("candidates")
            known = sorted(raw_cands) if isinstance(raw_cands, Mapping) else []
            return (
                Done(
                    result=DecisionResult(
                        protocol=self.id,
                        accepted=accepted,
                        selected_candidate_id=str(selected) if accepted else None,
                        preserved_candidate_ids=tuple(c for c in known if c != selected),
                        rationale=(
                            f"Sub-run '{payload['child_run_id']}' "
                            f"({payload.get('protocol') or 'inner protocol'}): "
                            f"{payload.get('rationale', '')}"
                        ),
                        metadata={"child_run_id": str(payload["child_run_id"])},
                    )
                ),
            )
        return ()


def create_m9_decision_plugins() -> tuple[_BaseDecisionPlugin, ...]:
    return (
        WeightedDecisionPlugin(),
        ParetoDecisionPlugin(),
        SatisficingDecisionPlugin(),
        DelegatedDecisionPlugin(),
        ArgumentBasedDecisionPlugin(),
        AgenticSubrunDecisionPlugin(),
    )


__all__ = [
    "AgenticSubrunDecisionPlugin",
    "ArgumentBasedDecisionPlugin",
    "DelegatedDecisionPlugin",
    "ParetoDecisionPlugin",
    "SatisficingDecisionPlugin",
    "WeightedDecisionPlugin",
    "create_m9_decision_plugins",
    "grounded_extension",
]
