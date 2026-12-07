"""Coordination protocols: delegation, competition, blackboard collaboration, emergent (M9-T2).

Required outputs and completion triggers follow arch_summary.md §10.4.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from swarm_harness.core.domain import (
    ActorKind,
    Event,
    PluginContext,
    RunId,
    TreeKind,
)
from swarm_harness.plugins.interaction._base import (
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
    }
    trigger_events = frozenset({"blackboard.posted", "blackboard.claimed", "candidate.published"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        delegator = config.get("delegator")
        if delegator is None:
            roster = mapping(state, "roster")
            leads = sorted(
                aid
                for aid, rec in roster.items()
                if isinstance(rec, Mapping) and rec.get("role") in {"hub", "lead", "delegator"}
            )
            agents = active_agents(state)
            delegator = leads[0] if leads else (agents[0] if agents else None)
        return {
            "delegator": str(delegator) if delegator is not None else None,
            "min_tasks": int(config.get("min_tasks", 1)),
        }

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
        delegator = cfg.get("delegator")
        return sorted(
            {
                _task_id(p)
                for p in posts(state, "task")
                if delegator is None or str(p.get("author_id")) == delegator
            }
        )

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        tasks = self._tasks(ctx.state, cfg)
        if len(tasks) < int(cfg["min_tasks"]):
            return None
        claims = mapping(ctx.state, "claims")
        cands = mapping(ctx.state, "candidates")
        assignments: dict[str, str] = {}
        for task in tasks:
            claim = claims.get(task)
            cand = cands.get(task)
            if not isinstance(claim, Mapping) or not isinstance(cand, Mapping):
                return None
            if str(cand.get("author_id")) != str(claim.get("claimer_id")):
                return None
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
        return (
            f"Compete on '{aim}' alone in your own worktree. Publish a runnable candidate with "
            f"`candidate.publish tree_id=<your tree>`; the first {cfg['k']} runnable entries close "
            "the round."
        )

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
    trigger_events = frozenset({"blackboard.claimed", "tree.merged", "evaluation.completed"})

    def __init__(self) -> None:
        super().__init__()
        self._merged_by: dict[RunId, set[str]] = {}
        self._last_merge_seq: dict[RunId, int] = {}
        self._smoke_passed_seq: dict[RunId, int] = {}
        self._smoke_requested_for: dict[RunId, int] = {}

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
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
        }

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = agent_id
        return (
            f"Collaborate on '{aim}' through the blackboard: claim a work item with "
            "`blackboard.claim`, commit it in your tree, and merge it into the integration tree "
            f"'{cfg['integration_tree']}' (`tree.merge`). The phase closes when the integration "
            "builds and passes smoke checks."
        )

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

        claims = mapping(ctx.state, "claims")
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
