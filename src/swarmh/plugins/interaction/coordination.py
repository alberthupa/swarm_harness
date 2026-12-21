"""Coordination protocols: delegation, competition, blackboard collaboration, emergent (M9-T2).

Required outputs and completion triggers follow arch_summary.md §10.4.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from swarmh.core.domain import (
    ActorKind,
    AgentDirective,
    AgentId,
    Event,
    PluginContext,
    RunId,
    TreeKind,
    resolve_revision_stances,
)
from swarmh.plugins.interaction._base import (
    InteractionProtocolBase,
    Outcome,
    active_agents,
    mapping,
    posts,
    propose,
    tags,
)


def _task_id(post: Mapping[str, Any]) -> str:
    post_tags = tags(post)
    return post_tags[0] if post_tags else str(post.get("post_id"))


def _artifact_eval(ids: Sequence[str]) -> dict[str, Any]:
    return {"category": "artifact", "candidate_ids": list(ids)}


_LEAD_ROLES: frozenset[str] = frozenset({"hub", "lead", "root", "delegator", "orchestrator"})


def _resolve_delegator(state: Mapping[str, Any], config: Mapping[str, Any]) -> str | None:
    """Resolve delegator: config -> hierarchy root -> hub -> lead role -> first active."""
    explicit = config.get("delegator")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    agents = active_agents(state)
    topo_spec = mapping(state, "topology_spec")
    raw_parents = topo_spec.get("parents")
    if isinstance(raw_parents, Mapping) and raw_parents:
        parent_map = {str(c): str(p) for c, p in raw_parents.items()}
        nodes = set(agents) | set(parent_map.keys()) | set(parent_map.values())
        roots = sorted(n for n in nodes if n not in parent_map)
        if len(roots) == 1:
            return roots[0]
    hub = topo_spec.get("hub")
    if hub is not None and str(hub).strip():
        return str(hub).strip()
    topo_roles = mapping(state, "topology_roles")
    roster = mapping(state, "roster")
    leads = sorted(
        {
            *(str(aid) for aid, role in topo_roles.items() if str(role) in _LEAD_ROLES),
            *(
                str(aid)
                for aid, rec in roster.items()
                if isinstance(rec, Mapping) and str(rec.get("role") or "") in _LEAD_ROLES
            ),
        }
    )
    if leads:
        return leads[0]
    return agents[0] if agents else None


def _hierarchy_children(state: Mapping[str, Any], parent_id: str) -> list[str]:
    topo_spec = mapping(state, "topology_spec")
    raw_parents = topo_spec.get("parents")
    if not isinstance(raw_parents, Mapping) or not raw_parents:
        return []
    return sorted(str(c) for c, p in raw_parents.items() if str(p) == parent_id)


def _hierarchy_subleads(state: Mapping[str, Any]) -> set[str]:
    topo_spec = mapping(state, "topology_spec")
    raw_parents = topo_spec.get("parents")
    if not isinstance(raw_parents, Mapping) or not raw_parents:
        return set()
    return {str(p) for p in raw_parents.values()}


class DelegationPlugin(InteractionProtocolBase):
    """Delegation: task post -> claim -> candidate; done when all delegated tasks resolve.

    The delegator posts tasks (`blackboard.post topic=task tags=[<task_id>]`); a worker claims
    one (`blackboard.claim item_id=<task_id>`) and resolves it by publishing a candidate whose
    id is the task id. Only the claimer's candidate resolves a task.
    """

    plugin_id = "delegation"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "delegator": {"type": "string"},
        "min_tasks": {"type": "integer", "minimum": 1},
        "allow_subdelegation": {"type": "boolean"},
    }
    trigger_events = frozenset({"blackboard.posted", "blackboard.claimed", "candidate.published"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        delegator = _resolve_delegator(state, config)
        return {
            "delegator": delegator,
            "min_tasks": int(config.get("min_tasks", 1)),
            "allow_subdelegation": bool(config.get("allow_subdelegation", False)),
        }

    def _allowed_delegators(self, state: Mapping[str, Any], cfg: Mapping[str, Any]) -> set[str]:
        delegator = cfg.get("delegator")
        allowed: set[str] = {str(delegator)} if delegator is not None else set()
        if cfg.get("allow_subdelegation"):
            allowed |= _hierarchy_subleads(state)
        return allowed

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        if agent_id == cfg.get("delegator"):
            return (
                f"You delegate: split '{aim}' into tasks. Post each with `blackboard.post` "
                "topic='task' tags=['<task_id>']. Do not implement them yourself."
            )
        return (
            f"Work on delegated tasks for '{aim}': claim one with `blackboard.claim "
            "item_id=<task_id>`, then resolve it with `candidate.publish candidate_id=<task_id>`."
        )

    def _tasks(self, state: Mapping[str, Any], cfg: Mapping[str, Any]) -> list[str]:
        allowed = self._allowed_delegators(state, cfg)
        return sorted(
            {
                _task_id(p)
                for p in posts(state, "task")
                if not allowed or str(p.get("author_id")) in allowed
            }
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or self.resolve_config(ctx.state, config)
        delegator = cfg.get("delegator")
        topo = str(ctx.state.get("topology") or "hierarchy")
        tasks = self._tasks(ctx.state, cfg)
        claims = mapping(ctx.state, "claims")
        cands = mapping(ctx.state, "candidates")
        open_tasks = [t for t in tasks if t not in claims]
        claimed_by_me = [
            t
            for t in tasks
            if isinstance(claims.get(t), Mapping)
            and str(claims[t].get("claimer_id")) == agent_id
            and t not in cands
        ]
        resolved_tasks = [
            t
            for t in tasks
            if isinstance(claims.get(t), Mapping)
            and isinstance(cands.get(t), Mapping)
            and str(cands[t].get("author_id")) == str(claims[t].get("claimer_id"))
        ]
        children = _hierarchy_children(ctx.state, agent_id)
        workers = children or [a for a in active_agents(ctx.state) if a != agent_id]
        is_delegator = agent_id == delegator or (
            bool(cfg.get("allow_subdelegation")) and bool(children)
        )
        if is_delegator:
            lines = [
                f"Phase: delegation (topology: {topo}). You are the orchestrator/delegator.",
                f"Workers available: {', '.join(workers) or '(none)'}.",
                f"Tasks posted: {', '.join(tasks) or '(none yet)'}; "
                f"resolved: {len(resolved_tasks)}/{len(tasks)}.",
                "Split the run objective into concrete subtasks and post each with "
                "`blackboard_post` (`topic='task'`, `tags=['<task_id>']`, clear body describing "
                "the deliverable). Do not implement worker subtasks yourself.",
                "Once all subtasks are posted, end your turn so workers can claim "
                "and complete them.",
            ]
            req = ["blackboard_post (topic='task', tags=['<task_id>'])"]
        else:
            lines = [
                f"Phase: delegation (topology: {topo}). "
                f"You are a worker reporting to '{delegator}'.",
                f"Open unclaimed tasks: {', '.join(open_tasks) or '(none posted yet)'}.",
                f"Your claimed-in-progress tasks: {', '.join(claimed_by_me) or '(none)'}.",
                f"Resolved tasks overall: {len(resolved_tasks)}/{len(tasks)}.",
            ]
            if open_tasks or claimed_by_me:
                lines.append(
                    "Read task details via `blackboard_read` (`topic='task'`), claim one open "
                    "task with `blackboard_claim` (`item_id='<task_id>'`), then resolve it with "
                    "`candidate_publish` (`candidate_id='<task_id>'`, `summary='...'`). "
                    "End your turn after publishing."
                )
            else:
                lines.append(
                    f"No tasks are posted yet by '{delegator}'. Do NOT invent or claim made-up "
                    "task IDs — end your turn now and wait; you will be notified as soon as tasks "
                    "are posted."
                )
            req = [
                "blackboard_claim (item_id=<task_id>)",
                "candidate_publish (candidate_id=<task_id>)",
            ]
        return {
            "protocol": self.id,
            "delegator": delegator,
            "open_tasks": open_tasks,
            "claimed_tasks": claimed_by_me,
            "resolved_tasks": resolved_tasks,
            "required_outputs": req,
            "text": "\n".join(lines),
        }

    def _task_wakeup_directives(
        self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]
    ) -> tuple[AgentDirective, ...]:
        if event.type != "blackboard.posted":
            return ()
        if str(event.payload.get("topic") or "") != "task":
            return ()
        author = str(event.payload.get("author_id") or "")
        allowed = self._allowed_delegators(ctx.state, cfg)
        if allowed and author not in allowed:
            return ()
        tid = _task_id(event.payload)
        active = set(active_agents(ctx.state))
        children = [c for c in _hierarchy_children(ctx.state, author) if c in active]
        recipients = children if children else sorted(a for a in active if a != author)
        return tuple(
            AgentDirective(
                to=AgentId(aid),
                text=(
                    f"[interaction: delegation] New task '{tid}' posted by '{author}'. "
                    f"Claim with `blackboard.claim item_id={tid}` and resolve with "
                    f"`candidate.publish candidate_id={tid}`."
                ),
                metadata={"protocol": self.id, "task_posted": True, "task_id": tid},
            )
            for aid in recipients
        )

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        tasks = self._tasks(ctx.state, cfg)
        wakeups = self._task_wakeup_directives(ctx, event, cfg)
        if len(tasks) < int(cfg["min_tasks"]):
            return (None, {}, wakeups) if wakeups else None
        claims = mapping(ctx.state, "claims")
        cands = mapping(ctx.state, "candidates")
        assignments: dict[str, str] = {}
        for task in tasks:
            claim = claims.get(task)
            cand = cands.get(task)
            if not isinstance(claim, Mapping) or not isinstance(cand, Mapping):
                return (None, {}, wakeups) if wakeups else None
            if str(cand.get("author_id")) != str(claim.get("claimer_id")):
                return (None, {}, wakeups) if wakeups else None
            assignments[task] = str(claim["claimer_id"])
        payload = {"task_ids": tasks, "assignments": assignments, "candidate_ids": tasks}
        follow = propose(
            "evaluation.request", _artifact_eval(tasks), "All delegated tasks resolved", event
        )
        return "all_delegated_tasks_resolved", payload, (follow,)

    def timeout_payload(self, state: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "task_ids": self._tasks(state, cfg),
            "candidate_ids": sorted(mapping(state, "candidates")),
        }


class CompetitionPlugin(InteractionProtocolBase):
    """Competition: runnable candidates in isolated worktrees; done at K runnable or deadline.

    A candidate is runnable when its current revision carries a `tree_commit` (published from
    the author's own worktree). Only one runnable candidate counts per author.
    """

    plugin_id = "competition"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "k": {"type": "integer", "minimum": 1},
        "require_tree": {"type": "boolean"},
    }
    trigger_events = frozenset({"candidate.published"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "k": int(config.get("k", max(1, len(active_agents(state))))),
            "require_tree": bool(config.get("require_tree", True)),
        }

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = agent_id
        if cfg["require_tree"]:
            return (
                f"Compete on '{aim}' alone in your own worktree. Publish a runnable candidate with "
                f"`candidate.publish tree_id=<your tree>`; the first {cfg['k']} runnable entries "
                "close the round."
            )
        return (
            f"Compete independently on '{aim}'. Publish your best candidate with "
            f"`candidate.publish`; the first {cfg['k']} distinct entries close the round."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or self.resolve_config(ctx.state, config)
        cands = mapping(ctx.state, "candidates")
        submitted = any(
            isinstance(r, Mapping) and str(r.get("author_id")) == agent_id for r in cands.values()
        )
        req_tree = bool(cfg["require_tree"])
        req = ["candidate_publish (with tree_id)" if req_tree else "candidate_publish"]
        lines = [
            f"Phase: competition (topology: {ctx.state.get('topology') or 'isolated'}, "
            f"target entries: {cfg['k']}).",
            f"Your entry: {'submitted' if submitted else 'not yet submitted'}.",
            (
                f"Work independently and publish via `candidate_publish` "
                f"(id `cand-{agent_id}-1`"
                + (", pass `tree_id` for your worktree)." if req_tree else ").")
            ),
            "End your turn after publishing so evaluation/decision can run.",
        ]
        return {"protocol": self.id, "required_outputs": req, "text": "\n".join(lines)}

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        by_author: dict[str, str] = {}
        for cid, rec in sorted(mapping(ctx.state, "candidates").items()):
            if not isinstance(rec, Mapping):
                continue
            if cfg["require_tree"] and not rec.get("tree_commit"):
                continue
            by_author.setdefault(str(rec.get("author_id")), str(cid))
        if len(by_author) < int(cfg["k"]):
            return None
        ids = sorted(by_author.values())
        follow = propose(
            "evaluation.request", _artifact_eval(ids), f"{len(ids)} runnable candidates", event
        )
        return "k_runnable_candidates", {"candidate_ids": ids}, (follow,)


def _smoke_passed(payload: Mapping[str, Any]) -> bool:
    artifact = payload.get("artifact")
    if not isinstance(artifact, Mapping):
        return False
    if artifact.get("passed") is True:
        return True
    constraints = artifact.get("constraints_satisfied")
    return (
        isinstance(constraints, Mapping)
        and bool(constraints)
        and all(v is True for v in constraints.values())
    )


class BlackboardCollaborationPlugin(InteractionProtocolBase):
    """Blackboard collaboration: claims + commits merged into the integration tree.

    Completion: every claimer has merged work into the integration tree and an evaluation
    completed after the last merge passed (the integration builds and passes smoke checks).
    After all claimers merged, the plugin proposes that smoke evaluation once per merge wave.
    """

    plugin_id = "blackboard_collaboration"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "integration_tree": {"type": "string"},
        "min_claims": {"type": "integer", "minimum": 1},
    }
    trigger_events = frozenset(
        {
            "blackboard.claimed",
            "tree.merged",
            "evaluation.completed",
            "candidate.published",
            "candidate.approved",
        }
    )

    def __init__(self) -> None:
        super().__init__()
        self._merged_by: dict[RunId, set[str]] = {}
        self._last_merge_seq: dict[RunId, int] = {}
        self._smoke_passed_seq: dict[RunId, int] = {}
        self._smoke_requested_for: dict[RunId, int] = {}

    @staticmethod
    def _has_workspace(state: Mapping[str, Any]) -> bool:
        return bool(state.get("workspace_initialized")) or bool(mapping(state, "trees"))

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        has_workspace = self._has_workspace(state)
        integration = config.get("integration_tree")
        if integration is None:
            ints = sorted(
                tid
                for tid, t in mapping(state, "trees").items()
                if isinstance(t, Mapping) and t.get("kind") == TreeKind.INTEGRATION.value
            )
            integration = ints[0] if ints else "integration"
        return {
            "integration_tree": str(integration),
            "min_claims": int(config.get("min_claims", 1)),
            "has_workspace": has_workspace,
        }

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = agent_id
        if not cfg.get("has_workspace", True):
            return (
                f"Collaborate on '{aim}' through the blackboard: claim a work item with "
                "`blackboard_claim`, coordinate via `blackboard_post`, and publish or revise "
                "your deliverable with `candidate_publish` (no git-forest workspace is "
                "initialized for this run; work in the shared directory and review peers via "
                "`candidate_approve` / `candidate_object`)."
            )
        return (
            f"Collaborate on '{aim}' through the blackboard: claim a work item with "
            "`blackboard.claim`, commit it in your tree, and merge it into the integration tree "
            f"'{cfg['integration_tree']}' (`tree.merge`). The phase closes when the integration "
            "builds and passes smoke checks."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or self.resolve_config(ctx.state, config)
        has_workspace = self._has_workspace(ctx.state)
        claims = mapping(ctx.state, "claims")
        my_claims = sorted(
            str(k)
            for k, v in claims.items()
            if isinstance(v, Mapping) and str(v.get("claimer_id")) == agent_id
        )
        if not has_workspace:
            lines = [
                "Phase: blackboard_collaboration "
                "(shared working directory; no git-forest workspace).",
                f"Your claims: {', '.join(my_claims) or '(none)'}.",
                "Claim a work item with `blackboard_claim`, coordinate via `blackboard_post`, "
                "and publish or revise your deliverable via `candidate_publish` (review peers "
                "with `candidate_approve` / `candidate_object`), then end your turn.",
            ]
            return {
                "protocol": self.id,
                "required_outputs": ["blackboard_claim", "candidate_publish"],
                "text": "\n".join(lines),
            }
        lines = [
            f"Phase: blackboard_collaboration (integration tree: '{cfg['integration_tree']}').",
            f"Your claims: {', '.join(my_claims) or '(none)'}.",
            "Claim a work item with `blackboard_claim`, commit your changes in your worktree, "
            f"and merge into '{cfg['integration_tree']}' via `tree_merge`, then end your turn.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": ["blackboard_claim", "tree_merge"],
            "text": "\n".join(lines),
        }

    def reset(self, run_id: RunId) -> None:
        for store in (self._merged_by, self._last_merge_seq):
            store.pop(run_id, None)
        self._smoke_passed_seq.pop(run_id, None)
        self._smoke_requested_for.pop(run_id, None)

    def _merger(self, state: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
        source = str(payload.get("source_ref", ""))
        for tid, tree in mapping(state, "trees").items():
            if not isinstance(tree, Mapping):
                continue
            branch = str(tree.get("branch", ""))
            if source in {str(tid), branch, f"refs/heads/{branch}"}:
                owner = tree.get("owner_agent_id")
                return str(owner) if owner is not None else None
        return None

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        rid = ctx.run_id
        claims = mapping(ctx.state, "claims")
        if not self._has_workspace(ctx.state):
            if len(claims) < int(cfg["min_claims"]):
                return None
            agents = active_agents(ctx.state)
            candidates = mapping(ctx.state, "candidates")
            for cid, raw_cand in sorted(candidates.items()):
                if not isinstance(raw_cand, Mapping):
                    continue
                author = str(raw_cand.get("author_id", ""))
                stances = resolve_revision_stances(raw_cand)
                if stances.objectors:
                    continue
                peers = [a for a in agents if a != author]
                if not peers or all(p in stances.approvers for p in peers):
                    return (
                        "blackboard_candidates_approved",
                        {
                            "candidate_id": str(cid),
                            "claims": sorted(str(k) for k in claims),
                            "approvers": sorted(stances.approvers),
                        },
                        (),
                    )
            return None

        if (
            event.type == "tree.merged"
            and str(event.payload.get("tree_id")) == cfg["integration_tree"]
            and str(event.payload.get("status")) == "merged"
        ):
            merger = self._merger(ctx.state, event.payload)
            if merger is not None:
                self._merged_by.setdefault(rid, set()).add(merger)
            self._last_merge_seq[rid] = event.seq
        elif event.type == "evaluation.completed" and _smoke_passed(event.payload):
            self._smoke_passed_seq[rid] = event.seq

        claimers = sorted(
            {str(c.get("claimer_id")) for c in claims.values() if isinstance(c, Mapping)}
        )
        if len(claims) < int(cfg["min_claims"]):
            return None
        merged = self._merged_by.get(rid, set())
        if not set(claimers) <= merged:
            return None
        last_merge = self._last_merge_seq.get(rid, 0)
        payload = {
            "integration_tree": cfg["integration_tree"],
            "claimers": claimers,
            "claims": sorted(str(k) for k in claims),
        }
        if self._smoke_passed_seq.get(rid, 0) > last_merge:
            return "integration_smoke_passed", payload, ()
        if self._smoke_requested_for.get(rid) != last_merge:
            # Not complete yet: ask for the smoke check once per merge wave (no exit).
            self._smoke_requested_for[rid] = last_merge
            smoke = propose(
                "evaluation.request",
                {"category": "artifact"},
                f"All claimers merged into '{cfg['integration_tree']}'; run smoke checks",
                event,
            )
            return None, {}, (smoke,)
        return None


class EmergentCoordinationPlugin(InteractionProtocolBase):
    """Emergent coordination: self-organized roles/claims; done when the swarm proposes an
    evaluation or a decision itself (a swarm agent requests or proposes one)."""

    plugin_id = "emergent"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "min_claims": {"type": "integer", "minimum": 0}
    }
    trigger_events = frozenset(
        {"evaluation.requested", "decision.requested", "primitive.pending_approval"}
    )
    _closing = frozenset({"evaluation.request", "decision.request"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        _ = state
        return {"min_claims": int(config.get("min_claims", 1))}

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = (agent_id, cfg)
        return (
            f"Self-organize on '{aim}': pick a role (`blackboard.post topic=role`) and claim work "
            "(`blackboard.claim`). No one assigns tasks. When the swarm judges the work ready, "
            "any agent requests `evaluation.request` or `decision.request`."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        _ = (agent_id, config)
        claims = mapping(ctx.state, "claims")
        roles = [f"{p.get('author_id')}={p.get('body')}" for p in posts(ctx.state, "role")]
        lines = [
            f"Phase: emergent (topology: {ctx.state.get('topology') or 'mesh'}).",
            f"Declared roles: {', '.join(roles) or '(none yet)'}; active claims: {len(claims)}.",
            "Self-organize using `blackboard_post` (`topic='role'`), `blackboard_claim`, and "
            "`candidate_publish`. When the swarm's output is ready, request `decision_request` "
            "(or `evaluation_request`), then end your turn.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": [
                "blackboard_post (topic=role)",
                "blackboard_claim",
                "candidate_publish",
            ],
            "text": "\n".join(lines),
        }

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        if event.actor.kind is not ActorKind.SWARM_AGENT:
            return None
        if event.type == "primitive.pending_approval":
            primitive = str(event.payload.get("primitive"))
            if primitive not in self._closing:
                return None
        else:
            primitive = (
                "evaluation.request"
                if event.type.startswith("evaluation")
                else ("decision.request")
            )
        claims = mapping(ctx.state, "claims")
        if len(claims) < int(cfg["min_claims"]):
            return None
        roles = {str(p.get("author_id")): str(p.get("body")) for p in posts(ctx.state, "role")}
        payload = {
            "trigger_primitive": primitive,
            "proposer": event.actor.id,
            "claims": {
                str(k): str(v.get("claimer_id"))
                for k, v in sorted(claims.items())
                if isinstance(v, Mapping)
            },
            "roles": dict(sorted(roles.items())),
        }
        return "swarm_proposed_" + primitive.split(".")[0], payload, ()


__all__ = [
    "BlackboardCollaborationPlugin",
    "CompetitionPlugin",
    "DelegationPlugin",
    "EmergentCoordinationPlugin",
]
