"""Deliberation interaction protocol plugin (M4-T5, arch §10.4)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    AgentDirective,
    AgentId,
    Done,
    Effect,
    Effects,
    Emit,
    Event,
    PluginContext,
    PluginKind,
    RunId,
)


def _active_agents(state: Mapping[str, Any]) -> tuple[str, ...]:
    raw = state.get("active_agents", ())
    if isinstance(raw, (list, tuple)):
        return tuple(str(a) for a in raw)
    return ()


def _peer_critiques_by_candidate(
    candidates: Mapping[str, Any],
    posts: tuple[Any, ...],
) -> dict[str, set[str]]:
    critiques: dict[str, set[str]] = {str(cid): set() for cid in candidates}
    for cid, rec in candidates.items():
        if not isinstance(rec, Mapping):
            continue
        author = str(rec.get("author_id", ""))
        for obj in rec.get("objections", ()):
            if isinstance(obj, Mapping):
                actor_id = str(obj.get("actor_id", ""))
                if actor_id and actor_id != author:
                    critiques[str(cid)].add(actor_id)
        raw_approvals = rec.get("approvals", {})
        if isinstance(raw_approvals, Mapping):
            for approver_id in raw_approvals:
                if str(approver_id) != author:
                    critiques[str(cid)].add(str(approver_id))

    for post in posts:
        if not isinstance(post, Mapping):
            continue
        topic = str(post.get("topic", ""))
        if topic not in {"critique", "deliberation"}:
            continue
        post_author = str(post.get("author_id", ""))
        tags = {str(t) for t in post.get("tags", ())}
        body = str(post.get("body", ""))
        for cid, rec in candidates.items():
            if not isinstance(rec, Mapping):
                continue
            cand_author = str(rec.get("author_id", ""))
            if post_author and post_author != cand_author and (cid in tags or cid in body):
                critiques[str(cid)].add(post_author)
    return critiques


class DeliberationPlugin:
    """Interaction plugin: structured peer critiques + optional provisional synthesis (arch §10.4).

    Required outputs: critiques referencing peer candidates (+ synthesis when configured).
    Completion trigger: all existing proposals critiqued (+ provisional synthesis if required).
    """

    def __init__(self) -> None:
        self._schema: Mapping[str, Any] = MappingProxyType(
            {
                "type": "object",
                "properties": {
                    "min_critiques_per_candidate": {"type": "integer", "minimum": 1},
                    "require_synthesis": {"type": "boolean"},
                },
            }
        )
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._exit_emitted: dict[RunId, bool] = {}

    @property
    def id(self) -> str:
        return "deliberation"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.INTERACTION

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return self._schema

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        min_critiques = max(1, int(config.get("min_critiques_per_candidate", 1)))
        require_synthesis = bool(config.get("require_synthesis", False))
        self._configs[ctx.run_id] = {
            "min_critiques_per_candidate": min_critiques,
            "require_synthesis": require_synthesis,
        }
        self._exit_emitted[ctx.run_id] = False

        cand_map = ctx.state.get("candidates", {})
        cand_ids = sorted(str(cid) for cid in cand_map) if isinstance(cand_map, Mapping) else []
        cand_summary = ", ".join(cand_ids) if cand_ids else "(none yet)"

        run = str(ctx.run_id)
        directives: list[Effect] = []
        for agent_id in _active_agents(ctx.state):
            synth_clause = (
                " Then post a provisional synthesis via bash: "
                f'`swarmh blackboard.post --run {run} --topic synthesis --body "..."`.'
                if require_synthesis
                else ""
            )
            text = (
                f"[interaction: deliberation] Critique peer candidates ({cand_summary}) "
                "by running via your shell/bash tool (do NOT just print commands as text): "
                f'`swarmh blackboard.post --run {run} --topic critique --body "..."` referencing '
                f"candidate ids (or `swarmh candidate.object` / `swarmh candidate.approve` with "
                f"`--run {run}`).{synth_clause}"
            )
            directives.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=text,
                    metadata={"protocol": self.id, "candidates": cand_ids},
                )
            )
        return tuple(directives)

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or dict(config)
        cand_map = ctx.state.get("candidates", {})
        cand_ids = sorted(str(c) for c in cand_map) if isinstance(cand_map, Mapping) else []
        req = ["blackboard_post (topic=critique)"]
        if not cand_ids:
            req.insert(0, "candidate_publish")
        if cfg.get("require_synthesis"):
            req.append("candidate_publish (with parent_candidate_ids)")
        arg_based = ctx.state.get("decision_protocol") == "argument_based"
        if arg_based:
            req.append("blackboard_post (topic=argument, tags=[<candidate_id>, pro|con])")
        lines = [
            f"Phase: deliberation (candidates: {', '.join(cand_ids) or 'none yet'}).",
            (
                f"No candidates exist yet — first publish yours with `candidate_publish` "
                f"(id `cand-{agent_id}-1`), then critique peers."
                if not cand_ids
                else (
                    "Critique peer candidates constructively via `blackboard_post` "
                    "(topic='critique')."
                )
            ),
            "Use `candidate_approve` / `candidate_object` or revise via `candidate_publish`.",
        ]
        if arg_based:
            lines.append(
                "Decision protocol is `argument_based`: record structured arguments via "
                "`blackboard_post` (`topic='argument'`, `tags=['<candidate_id>', 'pro'|'con']`) "
                "and counter-arguments via `topic='attack'` tagging the attacked post_id."
            )
        lines.extend(
            [
                "Required tools: " + ", ".join(f"`{r}`" for r in req) + ".",
                "After posting your critique, end your turn so peer responses arrive.",
            ]
        )
        return {"protocol": self.id, "required_outputs": req, "text": "\n".join(lines)}

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if self._exit_emitted.get(ctx.run_id, False):
            return ()
        if event.type not in {
            "blackboard.posted",
            "candidate.objected",
            "candidate.approved",
            "candidate.published",
        }:
            return ()

        cfg = self._configs.get(
            ctx.run_id,
            {"min_critiques_per_candidate": 1, "require_synthesis": False},
        )
        min_critiques = int(cfg["min_critiques_per_candidate"])
        require_synthesis = bool(cfg["require_synthesis"])

        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}
        if not cand_map:
            return ()

        raw_posts = ctx.state.get("posts", ())
        posts = tuple(raw_posts) if isinstance(raw_posts, (list, tuple)) else ()

        critiques = _peer_critiques_by_candidate(cand_map, posts)
        if not all(len(reviewers) >= min_critiques for reviewers in critiques.values()):
            return ()

        has_synthesis = any(
            isinstance(p, Mapping) and str(p.get("topic", "")) == "synthesis" for p in posts
        )
        if require_synthesis and not has_synthesis:
            return ()

        self._exit_emitted[ctx.run_id] = True
        return (
            Emit(
                event_type="phase.exit_condition_met",
                payload={
                    "protocol": self.id,
                    "reason": (
                        "all_proposals_critiqued_and_synthesized"
                        if require_synthesis
                        else "all_proposals_critiqued"
                    ),
                    "candidate_ids": sorted(critiques.keys()),
                },
            ),
        )

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        met = self._exit_emitted.pop(ctx.run_id, False)
        self._configs.pop(ctx.run_id, None)
        return (Done(result={"protocol": self.id, "exit_condition_met": met}),)


__all__ = ["DeliberationPlugin"]
