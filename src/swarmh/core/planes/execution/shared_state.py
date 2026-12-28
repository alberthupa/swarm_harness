"""Execution-plane SharedStateService: blackboard, hypotheses, candidates via bus (M4-T4)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    TASK_INFO_TOPICS,
    ActorKind,
    BlackboardClaimRecord,
    BlackboardPostRecord,
    CandidateRecord,
    CommandStatus,
    HypothesisRecord,
    RunId,
    RunProjectionSet,
    TopologyOperation,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
)
from swarmh.core.planes.execution.router import MessageRouter


def _reject(ctx: CommandContext, *, reason: str, error_code: str) -> HandlerOutput:
    return HandlerOutput(
        events=(
            EmittedEvent(
                event_type="primitive.rejected",
                payload={
                    "command_id": str(ctx.envelope.command_id),
                    "envelope_id": str(ctx.envelope.envelope_id),
                    "primitive": ctx.envelope.primitive,
                    "reason": reason,
                    "error_code": error_code,
                },
            ),
        ),
        status=CommandStatus.REJECTED,
        reason=reason,
        error_code=error_code,
    )


class SharedStateService:
    """Manages blackboard posts/claims, hypotheses, and candidates strictly through CommandBus.

    Invariants (arch_summary.md §3.2, §5.1, §10.3):
    - Holds ZERO mutable authoritative state; every mutation emits events through CommandBus
      and folds into rebuildable `SharedStateProjection` / `CandidatesProjection`.
    - Every operation is checked against `MessageRouter` (topology matrix) before applying.
    - Every event records full provenance (actor, cause, phase_id, sequence, timestamp).
    """

    def __init__(self, bus: CommandBus, router: MessageRouter) -> None:
        self._bus = bus
        self._router = router
        self._register_handlers()

    def _register_handlers(self) -> None:
        self._bus.register_handler("blackboard.post", self._handle_blackboard_post)
        self._bus.register_handler("blackboard.read", self._handle_blackboard_read)
        self._bus.register_handler("blackboard.claim", self._handle_blackboard_claim)
        self._bus.register_handler("hypothesis.add", self._handle_hypothesis_add)
        self._bus.register_handler("hypothesis.dismiss", self._handle_hypothesis_dismiss)
        self._bus.register_handler("hypothesis.reopen", self._handle_hypothesis_reopen)
        self._bus.register_handler("candidate.publish", self._handle_candidate_publish)
        self._bus.register_handler("candidate.approve", self._handle_candidate_approve)
        self._bus.register_handler("candidate.object", self._handle_candidate_object)

    def _projections(self, ctx: CommandContext) -> RunProjectionSet:
        return (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )

    # Read-only projection accessors
    def posts(self, run_id: RunId) -> tuple[BlackboardPostRecord, ...]:
        return self._bus.state_store.projections(run_id).shared_state.posts

    def claims(self, run_id: RunId) -> Mapping[str, BlackboardClaimRecord]:
        return self._bus.state_store.projections(run_id).shared_state.claims

    def hypotheses(self, run_id: RunId) -> Mapping[str, HypothesisRecord]:
        return self._bus.state_store.projections(run_id).shared_state.hypotheses

    def candidates(self, run_id: RunId) -> Mapping[str, CandidateRecord]:
        return self._bus.state_store.projections(run_id).candidates.candidates

    # ------------------------------------------------------------------
    # Blackboard handlers
    # ------------------------------------------------------------------
    def _handle_blackboard_post(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        topic = str(params["topic"])
        body = str(params["body"])
        raw_tags = params.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, (list, tuple)) else []

        proj = self._projections(ctx)
        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.BLACKBOARD_POST,
            namespace=topic,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.BLACKBOARD_POST,
                decision=decision,
                graph=graph,
                namespace=topic,
            )

        post_id = f"post_{ctx.envelope.run_id}_{len(proj.shared_state.posts) + 1:04d}"
        payload: dict[str, Any] = {
            "post_id": post_id,
            "topic": topic,
            "body": body,
            "tags": tags,
            "author_id": ctx.envelope.actor.id,
            "author_kind": ctx.envelope.actor.kind.value,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="blackboard.posted", payload=payload),),
            result={
                "post_id": post_id,
                "topic": topic,
                "author_id": ctx.envelope.actor.id,
            },
        )

    def _handle_blackboard_read(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        topic = str(params["topic"]) if params.get("topic") is not None else None
        since_seq = int(params["since_seq"]) if params.get("since_seq") is not None else 0
        limit = int(params["limit"]) if params.get("limit") is not None else None

        proj = self._projections(ctx)
        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.BLACKBOARD_READ,
            namespace=topic,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.BLACKBOARD_READ,
                decision=decision,
                graph=graph,
                namespace=topic,
            )

        filtered: list[dict[str, Any]] = []
        for post in proj.shared_state.posts:
            if post.at_seq <= since_seq:
                continue
            if topic is not None and post.topic != topic:
                continue
            if ctx.envelope.actor.kind is ActorKind.SWARM_AGENT:
                post_dec = graph.evaluate(
                    caller=ctx.envelope.actor.id,
                    operation=TopologyOperation.BLACKBOARD_READ,
                    namespace=post.topic,
                    caller_kind=ctx.envelope.actor.kind,
                )
                if not post_dec.allowed:
                    continue
            filtered.append(post.to_dict())

        if limit is not None and limit >= 0:
            filtered = filtered[:limit]

        return HandlerOutput(
            events=(),
            result={"posts": filtered, "count": len(filtered)},
        )

    def _handle_blackboard_claim(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        item_id = str(params["item_id"])
        note = str(params["note"]) if params.get("note") is not None else None

        proj = self._projections(ctx)
        # If `item_id` matches a posted task (tag or post_id on a task/task_info post),
        # evaluate topology claim access against the task namespace and its poster so
        # hierarchy children and star spokes can claim delegated tasks from ancestors/hub.
        task_post = next(
            (
                p
                for p in reversed(proj.shared_state.posts)
                if p.topic in TASK_INFO_TOPICS and (item_id in p.tags or p.post_id == item_id)
            ),
            None,
        )
        claim_ns = task_post.topic if task_post is not None else item_id
        claim_owner = task_post.author_id if task_post is not None else None
        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.BLACKBOARD_CLAIM,
            target=item_id,
            target_owner=claim_owner,
            namespace=claim_ns,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.BLACKBOARD_CLAIM,
                decision=decision,
                graph=graph,
                target=item_id,
                namespace=claim_ns,
            )

        existing = proj.shared_state.claims.get(item_id)
        if existing is not None and existing.claimer_id != ctx.envelope.actor.id:
            return _reject(
                ctx,
                reason=f"Work item '{item_id}' is already claimed by '{existing.claimer_id}'",
                error_code="item_already_claimed",
            )

        payload: dict[str, Any] = {
            "item_id": item_id,
            "claimer_id": ctx.envelope.actor.id,
            "claimer_kind": ctx.envelope.actor.kind.value,
        }
        if note is not None:
            payload["note"] = note
        return HandlerOutput(
            events=(EmittedEvent(event_type="blackboard.claimed", payload=payload),),
            result={"item_id": item_id, "claimer_id": ctx.envelope.actor.id},
        )

    # ------------------------------------------------------------------
    # Hypothesis handlers
    # ------------------------------------------------------------------
    def _handle_hypothesis_add(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        hid = str(params["hypothesis_id"])
        statement = str(params["statement"])
        raw_ev = params.get("evidence")
        evidence = [str(e) for e in raw_ev] if isinstance(raw_ev, (list, tuple)) else []

        proj = self._projections(ctx)
        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.HYPOTHESIS_ADD,
            target=hid,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.HYPOTHESIS_ADD,
                decision=decision,
                graph=graph,
                target=hid,
            )

        if hid in proj.shared_state.hypotheses:
            return _reject(
                ctx,
                reason=f"Hypothesis '{hid}' already exists",
                error_code="hypothesis_already_exists",
            )

        payload: dict[str, Any] = {
            "hypothesis_id": hid,
            "statement": statement,
            "evidence": evidence,
            "author_id": ctx.envelope.actor.id,
            "author_kind": ctx.envelope.actor.kind.value,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="hypothesis.added", payload=payload),),
            result={"hypothesis_id": hid, "status": "open"},
        )

    def _handle_hypothesis_dismiss(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        hid = str(params["hypothesis_id"])
        reason = str(params["reason"])

        proj = self._projections(ctx)
        existing = proj.shared_state.hypotheses.get(hid)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown hypothesis '{hid}'",
                error_code="hypothesis_not_found",
            )

        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.HYPOTHESIS_DISMISS,
            target=hid,
            target_owner=existing.author_id,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.HYPOTHESIS_DISMISS,
                decision=decision,
                graph=graph,
                target=hid,
            )

        if existing.status != "open":
            return _reject(
                ctx,
                reason=f"Hypothesis '{hid}' is already '{existing.status}' and cannot be dismissed",
                error_code="hypothesis_not_open",
            )

        payload: dict[str, Any] = {
            "hypothesis_id": hid,
            "reason": reason,
            "dismissed_by_id": ctx.envelope.actor.id,
            "dismissed_by_kind": ctx.envelope.actor.kind.value,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="hypothesis.dismissed", payload=payload),),
            result={"hypothesis_id": hid, "status": "dismissed"},
        )

    def _handle_hypothesis_reopen(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        hid = str(params["hypothesis_id"])
        reason = str(params["reason"])

        proj = self._projections(ctx)
        existing = proj.shared_state.hypotheses.get(hid)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown hypothesis '{hid}'",
                error_code="hypothesis_not_found",
            )

        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.HYPOTHESIS_REOPEN,
            target=hid,
            target_owner=existing.author_id,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.HYPOTHESIS_REOPEN,
                decision=decision,
                graph=graph,
                target=hid,
            )

        if existing.status != "dismissed":
            return _reject(
                ctx,
                reason=f"Hypothesis '{hid}' is '{existing.status}' and cannot be reopened",
                error_code="hypothesis_not_dismissed",
            )

        payload: dict[str, Any] = {
            "hypothesis_id": hid,
            "reason": reason,
            "reopened_by_id": ctx.envelope.actor.id,
            "reopened_by_kind": ctx.envelope.actor.kind.value,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="hypothesis.reopened", payload=payload),),
            result={"hypothesis_id": hid, "status": "open"},
        )

    # ------------------------------------------------------------------
    # Candidate handlers
    # ------------------------------------------------------------------
    def _handle_candidate_publish(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        cid = str(params["candidate_id"])
        summary = str(params["summary"])
        artifact_ref = (
            str(params["artifact_ref"]) if params.get("artifact_ref") is not None else None
        )
        tree_commit = str(params["tree_commit"]) if params.get("tree_commit") is not None else None
        explicit_rev = int(params["revision"]) if params.get("revision") is not None else None

        proj = self._projections(ctx)
        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.CANDIDATE_PUBLISH,
            target=cid,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.CANDIDATE_PUBLISH,
                decision=decision,
                graph=graph,
                target=cid,
            )

        existing = proj.candidates.candidates.get(cid)
        if existing is None:
            next_rev = explicit_rev if explicit_rev is not None else 1
            if next_rev < 1:
                return _reject(
                    ctx,
                    reason=f"Candidate revision must be >= 1, got {next_rev}",
                    error_code="invalid_candidate_revision",
                )
        else:
            next_rev = explicit_rev if explicit_rev is not None else existing.current_revision + 1
            if next_rev <= existing.current_revision:
                return _reject(
                    ctx,
                    reason=(
                        f"Candidate '{cid}' revision {next_rev} must exceed "
                        f"current revision {existing.current_revision}"
                    ),
                    error_code="invalid_candidate_revision",
                )

        # Hand-off by ref (M7-T3, arch §10.5.1): a published tree is recorded by its head commit.
        raw_tree_id = params.get("tree_id")
        tree_id = str(raw_tree_id).strip() if raw_tree_id is not None else None
        if tree_id == "":
            tree_id = None
        if tree_id is not None:
            tree = proj.workspace.trees.get(tree_id)
            if tree is None:
                return _reject(ctx, reason=f"Unknown tree '{tree_id}'", error_code="unknown_tree")
            actor = ctx.envelope.actor
            if actor.kind is ActorKind.SWARM_AGENT:
                assigned = proj.workspace.views.get(actor.id, {}).get("tree_id")
                if tree.get("owner_agent_id") != actor.id and assigned != tree_id:
                    return _reject(
                        ctx,
                        reason=f"Agent '{actor.id}' does not own tree '{tree_id}'",
                        error_code="tree_not_owned",
                    )
            head = str(tree["head"])
            if tree_commit is not None and tree_commit != head:
                return _reject(
                    ctx,
                    reason=(
                        f"tree_commit {tree_commit} is not the recorded head {head} of "
                        f"tree '{tree_id}'"
                    ),
                    error_code="tree_commit_mismatch",
                )
            tree_commit = head

        payload: dict[str, Any] = {
            "candidate_id": cid,
            "revision": next_rev,
            "summary": summary,
            "author_id": ctx.envelope.actor.id,
            "author_kind": ctx.envelope.actor.kind.value,
        }
        if artifact_ref is not None:
            payload["artifact_ref"] = artifact_ref
        if tree_commit is not None:
            payload["tree_commit"] = tree_commit
        if tree_id is not None:
            payload["tree_id"] = tree_id
        raw_parents = params.get("parent_candidate_ids")
        if isinstance(raw_parents, (list, tuple)) and raw_parents:
            parents = sorted({str(p) for p in raw_parents})
            unknown = [p for p in parents if p not in proj.candidates.candidates or p == cid]
            if unknown:
                return _reject(
                    ctx,
                    reason=f"Cited parent candidate(s) {unknown} are unknown or self-citations",
                    error_code="unknown_parent_candidate",
                )
            payload["parent_candidate_ids"] = parents

        return HandlerOutput(
            events=(EmittedEvent(event_type="candidate.published", payload=payload),),
            result={"candidate_id": cid, "revision": next_rev},
        )

    def _handle_candidate_approve(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        cid = str(params["candidate_id"])
        revision = int(params["revision"])
        note = str(params["note"]) if params.get("note") is not None else None

        proj = self._projections(ctx)
        existing = proj.candidates.candidates.get(cid)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown candidate '{cid}'",
                error_code="candidate_not_found",
            )

        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.CANDIDATE_APPROVE,
            target=cid,
            target_owner=existing.author_id,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.CANDIDATE_APPROVE,
                decision=decision,
                graph=graph,
                target=cid,
            )

        valid_revs = {int(r["revision"]) for r in existing.revisions}
        if revision not in valid_revs:
            return _reject(
                ctx,
                reason=(
                    f"Candidate '{cid}' has no revision {revision} (known: {sorted(valid_revs)})"
                ),
                error_code="candidate_revision_not_found",
            )

        payload: dict[str, Any] = {
            "candidate_id": cid,
            "revision": revision,
            "approver_id": ctx.envelope.actor.id,
            "approver_kind": ctx.envelope.actor.kind.value,
        }
        if note is not None:
            payload["note"] = note

        return HandlerOutput(
            events=(EmittedEvent(event_type="candidate.approved", payload=payload),),
            result={"candidate_id": cid, "revision": revision, "approved": True},
        )

    def _handle_candidate_object(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        cid = str(params["candidate_id"])
        revision = int(params["revision"])
        reason = str(params["reason"])

        proj = self._projections(ctx)
        existing = proj.candidates.candidates.get(cid)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown candidate '{cid}'",
                error_code="candidate_not_found",
            )

        decision, graph = self._router.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            TopologyOperation.CANDIDATE_OBJECT,
            target=cid,
            target_owner=existing.author_id,
            projections=proj,
        )
        if not decision.allowed:
            return self._router.deny_access_output(
                ctx,
                operation=TopologyOperation.CANDIDATE_OBJECT,
                decision=decision,
                graph=graph,
                target=cid,
            )

        valid_revs = {int(r["revision"]) for r in existing.revisions}
        if revision not in valid_revs:
            return _reject(
                ctx,
                reason=(
                    f"Candidate '{cid}' has no revision {revision} (known: {sorted(valid_revs)})"
                ),
                error_code="candidate_revision_not_found",
            )

        payload: dict[str, Any] = {
            "candidate_id": cid,
            "revision": revision,
            "reason": reason,
            "objector_id": ctx.envelope.actor.id,
            "objector_kind": ctx.envelope.actor.kind.value,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="candidate.objected", payload=payload),),
            result={"candidate_id": cid, "revision": revision, "objected": True},
        )


__all__ = ["SharedStateService"]
