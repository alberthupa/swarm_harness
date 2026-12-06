"""Peer review interaction protocol plugin (M4-T5, arch §10.4, §17.3)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain import (
    AgentDirective,
    AgentId,
    Done,
    Effect,
    Effects,
    Emit,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)


def _active_agents(state: Mapping[str, Any]) -> tuple[str, ...]:
    raw = state.get("active_agents", ())
    if isinstance(raw, (list, tuple)):
        return tuple(str(a) for a in raw)
    return ()


class PeerReviewPlugin:
    """Interaction plugin: structured peer reviews on the latest candidate revision (arch §10.4).

    Required outputs: `candidate.approve` / `candidate.object` on latest revision.
    Completion trigger: quorum of non-author peer approvals on the latest revision
    with zero unresolved objections on that revision.
    """

    def __init__(self) -> None:
        self._schema: Mapping[str, Any] = MappingProxyType(
            {
                "type": "object",
                "properties": {
                    "quorum": {"type": "integer", "minimum": 1},
                    "require_zero_unresolved_objections": {"type": "boolean"},
                },
            }
        )
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._exit_emitted: dict[RunId, bool] = {}

    @property
    def id(self) -> str:
        return "peer_review"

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
        raw_quorum = config.get("quorum")
        quorum = max(1, int(raw_quorum)) if raw_quorum is not None else None
        require_zero_obj = bool(config.get("require_zero_unresolved_objections", True))
        self._configs[ctx.run_id] = {
            "quorum": quorum,
            "require_zero_unresolved_objections": require_zero_obj,
        }
        self._exit_emitted[ctx.run_id] = False

        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}
        cand_ids = sorted(str(cid) for cid in cand_map)

        directives: list[Effect] = []
        for agent_id in _active_agents(ctx.state):
            text = (
                f"[interaction: peer_review] Review latest candidate revisions ({cand_ids}). "
                "Record structured objections with `candidate.object` or sign off on the "
                "current revision with `candidate.approve`."
            )
            directives.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=text,
                    metadata={"protocol": self.id, "candidates": cand_ids},
                )
            )
        return tuple(directives)

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if self._exit_emitted.get(ctx.run_id, False):
            return ()

        active = _active_agents(ctx.state)
        if event.type == "candidate.published":
            cid = str(event.payload.get("candidate_id", ""))
            rev = event.payload.get("revision", 1)
            author = event.actor.id
            directives: list[Effect] = []
            for agent_id in active:
                if agent_id == author:
                    continue
                directives.append(
                    AgentDirective(
                        to=AgentId(agent_id),
                        text=(
                            f"[interaction: peer_review] New revision published: "
                            f"candidate='{cid}' rev={rev} by '{author}'. "
                            "Please review and submit `candidate.approve` or `candidate.object`."
                        ),
                        metadata={"protocol": self.id, "candidate_id": cid, "revision": rev},
                    )
                )
            return tuple(directives)

        if event.type not in {"candidate.approved", "candidate.objected"}:
            return ()

        cfg = self._configs.get(
            ctx.run_id,
            {"quorum": None, "require_zero_unresolved_objections": True},
        )
        configured_quorum = cfg["quorum"]
        require_zero_obj = bool(cfg["require_zero_unresolved_objections"])

        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}

        for cid, rec in sorted(cand_map.items()):
            if not isinstance(rec, Mapping):
                continue
            author = str(rec.get("author_id", ""))
            current_rev = int(rec.get("current_revision", 0))
            if current_rev <= 0:
                continue

            peer_pool = [a for a in active if a != author]
            needed_quorum = (
                int(configured_quorum) if configured_quorum is not None else max(1, len(peer_pool))
            )

            raw_approvals = rec.get("approvals", {})
            approvals = raw_approvals if isinstance(raw_approvals, Mapping) else {}
            current_approvers = sorted(
                str(aid)
                for aid, app in approvals.items()
                if str(aid) != author
                and isinstance(app, Mapping)
                and int(app.get("revision", 0)) == current_rev
            )

            raw_objections = rec.get("objections", ())
            current_objections = [
                obj
                for obj in raw_objections
                if isinstance(obj, Mapping) and int(obj.get("revision", 0)) == current_rev
            ]
            if require_zero_obj and current_objections:
                continue

            if len(current_approvers) >= needed_quorum:
                self._exit_emitted[ctx.run_id] = True
                return (
                    Emit(
                        event_type="phase.exit_condition_met",
                        payload={
                            "protocol": self.id,
                            "reason": "peer_review_quorum_met",
                            "candidate_id": str(cid),
                            "revision": current_rev,
                            "approvers": current_approvers,
                        },
                    ),
                    ProposedPrimitive(
                        primitive=Primitive(
                            name="decision.request",
                            params={
                                "candidate_ids": [str(cid)],
                                "reason": "peer_review_quorum_met",
                            },
                        ),
                        justification=(
                            f"Candidate '{cid}' rev {current_rev} reached peer-review quorum "
                            f"({len(current_approvers)}/{needed_quorum})"
                        ),
                        cause=event.event_id,
                    ),
                )
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        met = self._exit_emitted.pop(ctx.run_id, False)
        self._configs.pop(ctx.run_id, None)
        return (Done(result={"protocol": self.id, "exit_condition_met": met}),)


__all__ = ["PeerReviewPlugin"]
