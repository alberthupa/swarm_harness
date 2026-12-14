"""Peer review interaction protocol plugin (M4-T5, arch §10.4, §17.3)."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    INTERACTION_CLOCK_TIMER_KIND,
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
    resolve_revision_stances,
)

INTERACTION_CLOCK_KIND = INTERACTION_CLOCK_TIMER_KIND
_DEFAULT_CLOCK_TEXT = (
    "CLOCK: Continue the review. Read the blackboard and check candidate status. "
    "Review the current revision, address material feedback, and approve it when ready."
)
_BUSY_AGENT_STATES: frozenset[str] = frozenset({"working", "blocked"})


def _active_agents(state: Mapping[str, Any]) -> tuple[str, ...]:
    raw = state.get("active_agents", ())
    if isinstance(raw, (list, tuple)):
        return tuple(str(a) for a in raw)
    return ()


def _revision_author(rec: Mapping[str, Any], revision: int) -> str:
    """Author of `revision` (whoever published it), falling back to the candidate creator."""
    revisions = rec.get("revisions", ())
    if isinstance(revisions, (list, tuple)):
        for entry in reversed(revisions):
            if not isinstance(entry, Mapping) or int(entry.get("revision", -1)) != revision:
                continue
            actor = entry.get("actor")
            if isinstance(actor, Mapping) and actor.get("id") is not None:
                return str(actor["id"])
    return str(rec.get("author_id", ""))


def _review_commands(run: RunId, candidate: str, revision: str) -> str:
    target = shlex.join(["--run", run, "--candidate-id", candidate, "--revision", revision])
    return (
        f"Record your review via your shell/bash tool: `swarmh candidate.approve {target}` "
        f'or `swarmh candidate.object {target} --reason "..."`.'
    )


class PeerReviewPlugin:
    """Interaction plugin: structured peer reviews on the latest candidate revision (arch §10.4).

    Required outputs: `candidate.approve` / `candidate.object` on latest revision.
    Completion trigger: quorum of peer approvals on the latest revision with zero unresolved
    objections on that revision. Stances resolve latest-wins per reviewer
    (`resolve_revision_stances`). By default only non-author peers count; with
    `count_author_approval` the author's own sign-off counts too and the default quorum is every
    active agent (prototype parity: "all peers approve the same current revision", §17.3).

    The author is whoever published the current revision. The exit trigger fires at most once per
    `(candidate, revision)`; a rejected `decision.completed` re-arms it so later stance changes on
    the same revision are re-evaluated instead of stalling the phase. On `deadline.reached` of kind
    `interaction_clock` it sends a CLOCK reminder to every active agent that is not busy
    (`working`/`blocked`), mirroring the prototype supervisor's periodic CLOCK messages.
    """

    def __init__(self) -> None:
        self._schema: Mapping[str, Any] = MappingProxyType(
            {
                "type": "object",
                "properties": {
                    "quorum": {"type": "integer", "minimum": 1},
                    "require_zero_unresolved_objections": {"type": "boolean"},
                    "count_author_approval": {"type": "boolean"},
                    "candidate_ids": {"type": "array"},
                    "reviewers": {"type": "array"},
                    "clock_interval_seconds": {"type": "number", "exclusiveMinimum": 0},
                    "clock_text": {"type": "string"},
                },
            }
        )
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._exits: dict[RunId, set[tuple[str, int]]] = {}
        self._targets: dict[RunId, set[str]] = {}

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
        raw_targets = config.get("candidate_ids")
        target_ids = (
            tuple(sorted({str(cid) for cid in raw_targets if str(cid).strip()}))
            if isinstance(raw_targets, (list, tuple)) and raw_targets
            else ()
        )
        raw_reviewers = config.get("reviewers")
        reviewers = (
            tuple(sorted({str(r) for r in raw_reviewers if str(r).strip()}))
            if isinstance(raw_reviewers, (list, tuple)) and raw_reviewers
            else ()
        )
        count_author = bool(config.get("count_author_approval", False))
        self._configs[ctx.run_id] = {
            "quorum": quorum,
            "require_zero_unresolved_objections": require_zero_obj,
            "count_author_approval": count_author,
            "candidate_ids": target_ids,
            "reviewers": reviewers,
            "clock_text": str(config.get("clock_text", _DEFAULT_CLOCK_TEXT)),
        }
        self._exits[ctx.run_id] = set()
        self._targets[ctx.run_id] = set(target_ids)

        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}
        cand_ids = list(target_ids) if target_ids else sorted(str(cid) for cid in cand_map)

        candidate, revision = "<ID>", "<REV>"
        if len(cand_ids) == 1:
            candidate = cand_ids[0]
            rec = cand_map.get(candidate)
            if isinstance(rec, Mapping) and rec.get("current_revision"):
                revision = str(rec["current_revision"])
        text = f"[interaction: peer_review] Review latest candidate revisions ({cand_ids}). "
        if count_author:
            text += "Explicitly review revisions you published too. "
        text += _review_commands(ctx.run_id, candidate, revision)
        active = _active_agents(ctx.state)
        recipients = tuple(a for a in active if a in reviewers) if reviewers else active
        directives: list[Effect] = []
        for agent_id in recipients:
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
        count_author = bool(cfg.get("count_author_approval", False))
        raw_reviewers = cfg.get("reviewers") or ()
        reviewer_set = {str(r) for r in raw_reviewers if str(r).strip()} if raw_reviewers else None
        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}
        targets = self._targets.get(ctx.run_id) or set(cand_map.keys())
        topo = ctx.state.get("topology") or "blackboard"
        if reviewer_set is not None and agent_id not in reviewer_set:
            open_objections: list[str] = []
            for cid in sorted(targets):
                rec = cand_map.get(cid)
                if not isinstance(rec, Mapping):
                    continue
                rev = int(rec.get("current_revision", 1))
                if _revision_author(rec, rev) != agent_id:
                    continue
                stances = resolve_revision_stances(rec, revision=rev)
                if any(oid in reviewer_set for oid in stances.objectors):
                    open_objections.append(f"{cid} (rev {rev})")
            reviewers_label = ", ".join(sorted(reviewer_set))
            obj_line = (
                f"Open reviewer objections on your candidates: {', '.join(open_objections)}."
                if open_objections
                else "Open reviewer objections on your candidates: none."
            )
            lines = [
                f"Phase: peer_review (topology: {topo}; reviewers: {reviewers_label}).",
                obj_line,
                "You are an author (not a designated reviewer). Inspect feedback via "
                "`run_snapshot`.",
                "Publish your candidate or address objections with a new revision via "
                "`candidate_publish`, then end your turn so reviewer stances arrive.",
            ]
            return {
                "protocol": self.id,
                "required_outputs": ["candidate_publish"],
                "pending_reviews": [],
                "text": "\n".join(lines),
            }
        pending: list[str] = []
        for cid in sorted(targets):
            rec = cand_map.get(cid)
            if not isinstance(rec, Mapping):
                continue
            rev = int(rec.get("current_revision", 1))
            author = _revision_author(rec, rev)
            if not count_author and author == agent_id:
                continue
            stances = resolve_revision_stances(rec, revision=rev)
            if agent_id not in stances.approvers and agent_id not in stances.objectors:
                pending.append(f"{cid} (rev {rev})")
        todo = ", ".join(pending) if pending else "all target revisions already reviewed"
        lines = [
            f"Phase: peer_review (topology: {topo}).",
            f"Pending reviews for you: {todo}.",
            "Read candidates via `run_snapshot`, then record a stance on each latest revision.",
            "If peers objected to your candidate, publish a new revision via `candidate_publish`.",
            "Required tools: `candidate_approve` or `candidate_object` on the latest revision.",
            "After recording your reviews, end your turn so incoming critiques/nudges arrive.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": ["candidate_approve | candidate_object on latest revision"],
            "pending_reviews": pending,
            "text": "\n".join(lines),
        }

    def _config(self, run_id: RunId) -> dict[str, Any]:
        return self._configs.get(
            run_id,
            {
                "quorum": None,
                "require_zero_unresolved_objections": True,
                "count_author_approval": False,
                "candidate_ids": (),
                "reviewers": (),
                "clock_text": _DEFAULT_CLOCK_TEXT,
            },
        )

    def _clock_directives(self, ctx: PluginContext) -> Effects:
        roster_raw = ctx.state.get("roster", {})
        roster = roster_raw if isinstance(roster_raw, Mapping) else {}
        text = str(self._config(ctx.run_id)["clock_text"])
        directives: list[Effect] = []
        for agent_id in _active_agents(ctx.state):
            rec = roster.get(agent_id)
            status = str(rec.get("status", "")) if isinstance(rec, Mapping) else ""
            if status in _BUSY_AGENT_STATES:
                continue
            directives.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=text,
                    metadata={"protocol": self.id, "kind": INTERACTION_CLOCK_KIND},
                )
            )
        return tuple(directives)

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        cfg = self._config(ctx.run_id)
        raw_reviewers = cfg.get("reviewers") or ()
        reviewer_set = set(raw_reviewers) if raw_reviewers else None
        all_active = _active_agents(ctx.state)
        reviewers_active = tuple(a for a in all_active if reviewer_set is None or a in reviewer_set)
        if event.type == "deadline.reached":
            if str(event.payload.get("kind", "")) == INTERACTION_CLOCK_KIND:
                return self._clock_directives(ctx)
            return ()

        if event.type == "candidate.published":
            cid = str(event.payload.get("candidate_id", ""))
            rev = event.payload.get("revision", 1)
            author = event.actor.id
            targets = self._targets.get(ctx.run_id)
            if cid and targets:
                # Admit concurrent/replacement candidates published during this peer_review
                # phase while keeping stale candidates from earlier phases excluded.
                targets.add(cid)
            count_author = self._config(ctx.run_id)["count_author_approval"]
            commands = _review_commands(ctx.run_id, cid, str(rev))
            directives: list[Effect] = []
            for agent_id in reviewers_active:
                if agent_id == author and not count_author:
                    continue
                instruction = "Explicitly review your own revision. " if agent_id == author else ""
                directives.append(
                    AgentDirective(
                        to=AgentId(agent_id),
                        text=(
                            f"[interaction: peer_review] New revision published: "
                            f"candidate='{cid}' rev={rev} by '{author}'. "
                            f"{instruction}{commands}"
                        ),
                        metadata={"protocol": self.id, "candidate_id": cid, "revision": rev},
                    )
                )
            return tuple(directives)

        if event.type == "decision.completed":
            if not bool(event.payload.get("accepted")):
                # Re-arm: later stance changes on the same revision may satisfy the decision.
                self._exits[ctx.run_id] = set()
            return ()

        if event.type not in {
            "candidate.approved",
            "candidate.objected",
            "agent.killed",
            "agent.exited",
        }:
            return ()

        if not all_active:
            return ()

        cfg = self._config(ctx.run_id)
        configured_quorum = cfg["quorum"]
        require_zero_obj = bool(cfg["require_zero_unresolved_objections"])
        count_author = bool(cfg["count_author_approval"])
        exits = self._exits.setdefault(ctx.run_id, set())

        raw_cands = ctx.state.get("candidates", {})
        cand_map = raw_cands if isinstance(raw_cands, Mapping) else {}
        active_targets = self._targets.get(ctx.run_id)
        if active_targets:
            target_set: set[str] | None = set(active_targets)
        else:
            raw_targets = cfg.get("candidate_ids") or ()
            target_set = set(raw_targets) if raw_targets else None

        objection_directives: list[Effect] = []
        if event.type == "candidate.objected":
            obj_cid = str(event.payload.get("candidate_id", ""))
            if obj_cid and (target_set is None or obj_cid in target_set):
                obj_rec = cand_map.get(obj_cid)
                if isinstance(obj_rec, Mapping):
                    raw_rev = event.payload.get("revision")
                    obj_rev = (
                        int(raw_rev)
                        if raw_rev is not None
                        else int(obj_rec.get("current_revision", 1))
                    )
                    obj_author = _revision_author(obj_rec, obj_rev)
                    objector = str(event.payload.get("objector_id") or event.actor.id)
                    reason = str(event.payload.get("reason", "")).strip()
                    if (
                        obj_author
                        and obj_author in all_active
                        and obj_author != objector
                        and (reviewer_set is None or objector in reviewer_set)
                    ):
                        run = str(ctx.run_id)
                        objection_directives.append(
                            AgentDirective(
                                to=AgentId(obj_author),
                                text=(
                                    f"[interaction: peer_review] Agent '{objector}' objected to "
                                    f"your candidate '{obj_cid}' rev={obj_rev}: "
                                    f"{reason or '(no reason given)'}. "
                                    "Address the feedback by running via your shell/bash tool "
                                    "(do NOT just print text): "
                                    f"`swarmh candidate.publish --run {run} "
                                    f'--candidate-id {obj_cid} --summary "..."` '
                                    "or reviewing peer revisions."
                                ),
                                metadata={
                                    "protocol": self.id,
                                    "candidate_id": obj_cid,
                                    "revision": obj_rev,
                                    "objector_id": objector,
                                },
                            )
                        )

        if not reviewers_active:
            return tuple(objection_directives)

        for cid, rec in sorted(cand_map.items()):
            if not isinstance(rec, Mapping):
                continue
            if target_set is not None and str(cid) not in target_set:
                continue
            current_rev = int(rec.get("current_revision", 0))
            author = _revision_author(rec, current_rev)
            if current_rev <= 0 or (str(cid), current_rev) in exits:
                continue

            peer_pool = [a for a in reviewers_active if count_author or a != author]
            if not peer_pool:
                continue
            needed_quorum = (
                int(configured_quorum) if configured_quorum is not None else len(peer_pool)
            )

            stances = resolve_revision_stances(rec, revision=current_rev)
            has_unresolved_obj = (
                any(aid in reviewer_set for aid in stances.objectors)
                if reviewer_set is not None
                else stances.has_unresolved_objections
            )
            if require_zero_obj and has_unresolved_obj:
                continue
            current_approvers = sorted(
                aid
                for aid in stances.approvers
                if (count_author or aid != author) and (reviewer_set is None or aid in reviewer_set)
            )

            if len(current_approvers) >= needed_quorum:
                exits.add((str(cid), current_rev))
                return (
                    *objection_directives,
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
        return tuple(objection_directives)

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        met = bool(self._exits.pop(ctx.run_id, set()))
        self._configs.pop(ctx.run_id, None)
        self._targets.pop(ctx.run_id, None)
        return (Done(result={"protocol": self.id, "exit_condition_met": met}),)


__all__ = ["INTERACTION_CLOCK_KIND", "PeerReviewPlugin"]
