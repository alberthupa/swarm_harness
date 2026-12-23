"""Execution-plane workspace manager: the run's git forest behind the bus (M7-T3/T4, ADR 0015).

Every `tree.*` / `workspace.*` primitive goes through the command bus in two recorded steps:

1. The handler validates against the forest projection and commits
   `tree.operation.requested` (op id, op, params). Nothing touches git yet.
2. After commit, the manager runs the operation on the `WorkspacePort` and records the outcome
   through the internal `tree.recorded` primitive (service principal `workspace_manager`). Its
   handler commits the concrete event — `tree.created`, `tree.committed`, `tree.merged`,
   `tree.merge_conflicted`, `tree.promoted`, `workspace.bundled`, ... — carrying the resulting
   commit id(s), or `tree.operation.failed`.

So every head move and every hand-off has a commit id in the log, conflicts are recorded rather
than lost, and folding the log reconstructs the forest. A crash between the two steps leaves the
op `requested`; `resume_pending` re-runs it idempotently on restart (arch §8.5).

Assigning a tree to an agent (`workspace.isolate` / `workspace.share`) re-points the agent's
stable view path (`trees/view/<agent>`) and, when the harness caches its real cwd
(`respawn_with_handoff`), restarts the session in the new tree with a continuation brief.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    BASE_REF,
    ROOT_TREE_ID,
    Actor,
    ActorKind,
    AgentRecord,
    CommandStatus,
    CwdRebindStrategy,
    Envelope,
    Event,
    PendingEffect,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
    TreeInfo,
    TreeKind,
    TreeOp,
    WorkspaceError,
    WorkspacePort,
    WorkspaceProjection,
    promoted_ref_name,
    validate_tree_id,
    view_path,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    PendingEffectSpec,
    fold_events,
    internal_command_ids,
)

WORKSPACE_MANAGER_PRINCIPAL = "workspace_manager"
AUTO_SNAPSHOT_PRINCIPAL = "auto_snapshot"
BIND_VIEW_EFFECT_KIND = "workspace.bind_view"
CWD_REBIND_REASON = "cwd_rebind"
AUTO_SNAPSHOT_EVENTS: frozenset[str] = frozenset(
    {
        "phase.ended",
        "diagnostic.raised",
        "decision.completed",
        "escalation.raised",
        "run.escalated",
        "run.terminated",
    }
)

# (run_id, bundle_path, events, metadata) -> archived path or None (implemented in adapter layer).
BundleArchiver = Callable[[RunId, str, Sequence[Event], Mapping[str, Any]], Any]


def forest_heads_digest(ws: WorkspaceProjection) -> str:
    """Deterministic SHA-256 digest of `(base_sha, sorted((tree_id, head)))` for dedup (M15)."""
    heads = sorted((str(tid), str(info.get("head") or "")) for tid, info in ws.trees.items())
    payload = json.dumps({"base_sha": ws.base_sha, "heads": heads}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bundle_entry_digest(base_sha: str | None, entry: Mapping[str, Any]) -> str:
    raw_heads = entry.get("heads")
    heads = (
        sorted((str(tid), str(sha or "")) for tid, sha in raw_heads.items())
        if isinstance(raw_heads, Mapping)
        else []
    )
    payload = json.dumps({"base_sha": base_sha, "heads": heads}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# (run_id, agent record, reason, continuation, options) -> (agent.restarted event, effects)
RespawnPlanner = Callable[..., tuple[EmittedEvent, tuple[PendingEffectSpec, ...]]]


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


def continuation_brief(
    *, agent_id: str, tree_id: str, commit: str, previous_tree: str | None, path: str
) -> str:
    """Compact hand-off text delivered after a respawn into a new tree (arch §10.5)."""
    moved = f" (was '{previous_tree}')" if previous_tree else ""
    return (
        f"[swarm] {agent_id}: your workspace is now tree '{tree_id}' at commit {commit[:12]}"
        f"{moved}. Your working directory {path} points there; re-read files before continuing."
    )


class WorkspaceManager:
    """Owns the run forest: validates tree primitives, runs them on the port, records outcomes."""

    def __init__(
        self,
        bus: CommandBus,
        port: WorkspacePort,
        *,
        scheduler: KernelScheduler | None = None,
        respawn_planner: RespawnPlanner | None = None,
        auto_execute: bool = True,
        auto_snapshot: bool = True,
        bundle_archiver: BundleArchiver | None = None,
    ) -> None:
        self._bus = bus
        self._port = port
        self._respawn_planner = respawn_planner
        self._auto_execute = auto_execute
        self._auto_snapshot = auto_snapshot
        self._bundle_archiver = bundle_archiver
        self._service_actor = Actor(kind=ActorKind.SERVICE, id=WORKSPACE_MANAGER_PRINCIPAL)
        self._snapshot_actor = Actor(kind=ActorKind.POLICY, id=AUTO_SNAPSHOT_PRINCIPAL)
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}
        self._last_bundled_digest: dict[RunId, str] = {}
        self._archived_runs: set[RunId] = set()
        self._auto_snapshot_skips: dict[RunId, int] = {}

        handlers: dict[str, Callable[[CommandContext], HandlerOutput]] = {
            "workspace.init": self._handle_init,
            "workspace.bundle": self._handle_bundle,
            "workspace.isolate": self._handle_isolate,
            "workspace.share": self._handle_share,
            "workspace.merge": self._handle_workspace_merge,
            "workspace.promote": self._handle_workspace_promote,
            "tree.create": self._handle_create,
            "tree.checkout": self._handle_checkout,
            "tree.branch": self._handle_branch,
            "tree.commit": self._handle_commit,
            "tree.merge": self._handle_merge,
            "tree.promote": self._handle_promote,
            "tree.diff": self._handle_diff,
            "tree.list": self._handle_list,
            "tree.recorded": self._handle_recorded,
        }
        for name, handler in handlers.items():
            self._bus.register_handler(name, handler)

        watched = (
            "tree.operation.requested",
            "workspace.bundled",
            *sorted(AUTO_SNAPSHOT_EVENTS),
        )
        if scheduler is not None:
            self._unsubscribe = scheduler.subscribe(self._on_event, event_types=watched)
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    # ------------------------------------------------------------------ wiring

    @property
    def port(self) -> WorkspacePort:
        return self._port

    @property
    def effect_dispatcher(self) -> WorkspaceEffectDispatcher:
        return WorkspaceEffectDispatcher(self._port)

    def close(self) -> None:
        self._unsubscribe()

    def forest(self, run_id: RunId) -> WorkspaceProjection:
        return self._bus.state_store.projections(run_id).workspace

    def forest_at(self, run_id: RunId, seq: int) -> WorkspaceProjection:
        """The forest as of `seq`, folded from the event log alone (replay, arch §13.4)."""
        events = [ev for ev in self._bus.event_log.events(run_id) if ev.seq <= seq]
        return fold_events(run_id, events).workspace

    # ------------------------------------------------------------------ helpers

    def _proj(self, ctx: CommandContext) -> RunProjectionSet:
        if ctx.projections is not None:
            return ctx.projections
        return self._bus.state_store.projections(ctx.envelope.run_id)

    @staticmethod
    def _pending_names(ws: WorkspaceProjection) -> set[str]:
        names: set[str] = set()
        for op_id in ws.pending_ops():
            params = ws.ops[op_id].get("params", {})
            for key in ("tree_id", "new_tree_id"):
                if ws.ops[op_id]["op"] in {"create", "branch"} and params.get(key):
                    names.add(str(params[key]))
        return names

    def _request(
        self,
        ctx: CommandContext,
        op: TreeOp,
        params: Mapping[str, Any],
        *,
        result: Mapping[str, Any] | None = None,
    ) -> HandlerOutput:
        ws = self._proj(ctx).workspace
        op_id = f"treeop_{len(ws.ops) + 1:04d}"
        payload = {"op_id": op_id, "op": op.value, "params": copy.deepcopy(dict(params))}
        return HandlerOutput(
            events=(EmittedEvent(event_type="tree.operation.requested", payload=payload),),
            result={"op_id": op_id, "op": op.value, **(dict(result) if result else {})},
        )

    def _require_initialized(self, ctx: CommandContext) -> HandlerOutput | None:
        if not self._proj(ctx).workspace.initialized:
            return _reject(
                ctx,
                reason="Run has no workspace; submit workspace.init first",
                error_code="workspace_not_initialized",
            )
        return None

    def _require_tree(
        self, ctx: CommandContext, tree_id: str, *, allow_root: bool = False
    ) -> HandlerOutput | None:
        trees = self._proj(ctx).workspace.trees
        if tree_id not in trees:
            return _reject(ctx, reason=f"Unknown tree '{tree_id}'", error_code="unknown_tree")
        if tree_id == ROOT_TREE_ID and not allow_root:
            return _reject(
                ctx,
                reason="The run root tree is pinned at base_sha and cannot be changed",
                error_code="root_tree_immutable",
            )
        return None

    def _check_new_name(self, ctx: CommandContext, tree_id: str) -> HandlerOutput | None:
        try:
            validate_tree_id(tree_id)
        except WorkspaceError as exc:
            return _reject(ctx, reason=str(exc), error_code=exc.code)
        ws = self._proj(ctx).workspace
        if tree_id in ws.trees or tree_id in self._pending_names(ws):
            return _reject(ctx, reason=f"Tree '{tree_id}' already exists", error_code="tree_exists")
        return None

    @staticmethod
    def _kind(raw: Any, default: TreeKind = TreeKind.CANDIDATE) -> TreeKind:
        return TreeKind(str(raw)) if raw is not None else default

    def _default_owner(self, ctx: CommandContext, raw: Any) -> str | None:
        if raw is not None:
            return str(raw)
        actor = ctx.envelope.actor
        return actor.id if actor.kind is ActorKind.SWARM_AGENT else None

    # ------------------------------------------------------------------ request handlers

    def _handle_init(self, ctx: CommandContext) -> HandlerOutput:
        ws = self._proj(ctx).workspace
        if ws.initialized or any(ws.ops[o]["op"] == "init" for o in ws.pending_ops()):
            return _reject(
                ctx,
                reason="Run workspace is already initialized",
                error_code="workspace_exists",
            )
        params = ctx.envelope.params
        return self._request(
            ctx,
            TreeOp.INIT,
            {"source": str(params["source"]), "base_ref": str(params.get("base_ref", "HEAD"))},
        )

    def _handle_bundle(self, ctx: CommandContext) -> HandlerOutput:
        return self._require_initialized(ctx) or self._request(ctx, TreeOp.BUNDLE, {})

    def _handle_create(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        tree_id = str(params["name"])
        reject = self._require_initialized(ctx) or self._check_new_name(ctx, tree_id)
        if reject is not None:
            return reject
        return self._request(
            ctx,
            TreeOp.CREATE,
            {
                "tree_id": tree_id,
                "base_ref": str(params["base_ref"]),
                "kind": self._kind(params.get("kind")).value,
                "owner_agent_id": self._default_owner(ctx, params.get("owner_agent_id")),
            },
        )

    def _handle_branch(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        source, new = str(params["source_tree"]), str(params["new_name"])
        reject = (
            self._require_initialized(ctx)
            or self._require_tree(ctx, source, allow_root=True)
            or self._check_new_name(ctx, new)
        )
        if reject is not None:
            return reject
        return self._request(
            ctx,
            TreeOp.BRANCH,
            {
                "source_tree": source,
                "new_tree_id": new,
                "kind": self._kind(params.get("kind")).value,
                "owner_agent_id": self._default_owner(ctx, params.get("owner_agent_id")),
            },
        )

    def _handle_checkout(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        tree_id = str(params["tree_id"])
        reject = self._require_initialized(ctx) or self._require_tree(ctx, tree_id)
        if reject is not None:
            return reject
        return self._request(ctx, TreeOp.CHECKOUT, {"tree_id": tree_id, "ref": str(params["ref"])})

    def _handle_commit(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        tree_id = str(params["tree_id"])
        reject = self._require_initialized(ctx) or self._require_tree(ctx, tree_id)
        if reject is not None:
            return reject
        actor = ctx.envelope.actor
        if actor.kind is ActorKind.SWARM_AGENT:
            ws = self._proj(ctx).workspace
            owner = ws.trees[tree_id].get("owner_agent_id")
            assigned = ws.views.get(actor.id, {}).get("tree_id")
            if actor.id not in {owner} and assigned != tree_id:
                return _reject(
                    ctx,
                    reason=(
                        f"Agent '{actor.id}' may only snapshot a tree it owns or is assigned to"
                    ),
                    error_code="tree_not_owned",
                )
        message = str(params.get("message") or f"snapshot by {actor.id}")
        return self._request(ctx, TreeOp.COMMIT, {"tree_id": tree_id, "message": message})

    def _merge_request(self, ctx: CommandContext, target: str, source_ref: str) -> HandlerOutput:
        reject = self._require_initialized(ctx) or self._require_tree(ctx, target)
        if reject is not None:
            return reject
        return self._request(ctx, TreeOp.MERGE, {"tree_id": target, "source_ref": source_ref})

    def _handle_merge(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        return self._merge_request(ctx, str(params["target_tree"]), str(params["source_ref"]))

    def _handle_workspace_merge(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        return self._merge_request(ctx, str(params["target"]), str(params["source"]))

    def _promote_request(self, ctx: CommandContext, tree_id: str, target: str) -> HandlerOutput:
        reject = self._require_initialized(ctx) or self._require_tree(ctx, tree_id, allow_root=True)
        if reject is not None:
            return reject
        try:
            promoted_ref_name(target)
        except WorkspaceError as exc:
            return _reject(ctx, reason=str(exc), error_code=exc.code)
        return self._request(ctx, TreeOp.PROMOTE, {"tree_id": tree_id, "target_ref": target})

    def _handle_promote(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        return self._promote_request(ctx, str(params["tree_id"]), str(params["target_ref"]))

    def _handle_workspace_promote(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        return self._promote_request(ctx, str(params["source"]), str(params["target_ref"]))

    def _agent_assignment_reject(
        self, ctx: CommandContext, agent_ids: list[str], tree_id: str | None
    ) -> HandlerOutput | None:
        """M7 checker N1: an agent may only assign *itself*, never onto another agent's tree.

        Users, operators and policies are unrestricted (arch §8.4); for swarm agents this closes
        the "adopt a peer's tree, then snapshot/publish it" path.
        """
        actor = ctx.envelope.actor
        if actor.kind is not ActorKind.SWARM_AGENT:
            return None
        if any(a != actor.id for a in agent_ids):
            return _reject(
                ctx,
                reason=f"Agent '{actor.id}' may only change its own workspace assignment",
                error_code="assignment_not_own",
            )
        if tree_id is not None:
            owner = self._proj(ctx).workspace.trees.get(tree_id, {}).get("owner_agent_id")
            if owner is not None and owner != actor.id:
                return _reject(
                    ctx,
                    reason=f"Tree '{tree_id}' is owned by agent '{owner}'",
                    error_code="tree_not_owned",
                )
        return None

    def _handle_isolate(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        tree_id = f"agent-{agent_id}"
        reject = self._require_initialized(ctx) or self._agent_assignment_reject(
            ctx, [agent_id], None
        )
        if reject is not None:
            return reject
        try:
            validate_tree_id(agent_id)
            validate_tree_id(tree_id)
        except WorkspaceError as exc:
            return _reject(ctx, reason=str(exc), error_code=exc.code)
        proj = self._proj(ctx)
        if tree_id in proj.workspace.trees:
            # The agent already owns a tree: re-assign it (e.g. after a shared phase).
            events, effects = self._assign(proj, agent_id, tree_id)
            return HandlerOutput(
                events=events,
                pending_effects=effects,
                result={"agent_id": agent_id, "tree_id": tree_id},
            )
        if tree_id in self._pending_names(proj.workspace):
            return _reject(
                ctx, reason=f"Tree '{tree_id}' is already being created", error_code="tree_exists"
            )
        return self._request(
            ctx,
            TreeOp.CREATE,
            {
                "tree_id": tree_id,
                "base_ref": str(params.get("base_ref") or BASE_REF),
                "kind": TreeKind.AGENT.value,
                "owner_agent_id": agent_id,
                "assign_to": [agent_id],
            },
            result={"agent_id": agent_id, "tree_id": tree_id},
        )

    def _handle_share(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        tree_id = str(params["workspace_id"])
        reject = self._require_initialized(ctx) or self._require_tree(ctx, tree_id)
        if reject is not None:
            return reject
        agent_ids = [str(a) for a in params["agent_ids"]]
        if not agent_ids:
            return _reject(ctx, reason="agent_ids must not be empty", error_code="invalid_params")
        reject = self._agent_assignment_reject(ctx, agent_ids, tree_id)
        if reject is not None:
            return reject
        proj = self._proj(ctx)
        events: list[EmittedEvent] = []
        effects: list[PendingEffectSpec] = []
        for agent_id in agent_ids:
            try:
                validate_tree_id(agent_id)
            except WorkspaceError as exc:
                return _reject(ctx, reason=str(exc), error_code=exc.code)
            evs, effs = self._assign(proj, agent_id, tree_id)
            events.extend(evs)
            effects.extend(effs)
        return HandlerOutput(
            events=tuple(events),
            pending_effects=tuple(effects),
            result={"tree_id": tree_id, "agent_ids": agent_ids},
        )

    # ------------------------------------------------------------------ read-only handlers

    def _handle_diff(self, ctx: CommandContext) -> HandlerOutput:
        reject = self._require_initialized(ctx)
        if reject is not None:
            return reject
        params = ctx.envelope.params
        base_ref, head_ref = str(params["base_ref"]), str(params["head_ref"])
        run_id = ctx.envelope.run_id
        try:
            base_commit = self._port.resolve(run_id, base_ref)
            head_commit = self._port.resolve(run_id, head_ref)
            diff = self._port.diff(run_id, base_commit, head_commit)
        except WorkspaceError as exc:
            return _reject(ctx, reason=str(exc), error_code=exc.code)
        return HandlerOutput(
            events=(),
            result={
                "base_ref": base_ref,
                "head_ref": head_ref,
                "base_commit": base_commit,
                "head_commit": head_commit,
                "diff": diff,
            },
        )

    def _handle_list(self, ctx: CommandContext) -> HandlerOutput:
        ws = self._proj(ctx).workspace
        owner = ctx.envelope.params.get("owner_agent_id")
        trees = [
            {k: copy.deepcopy(v) for k, v in dict(t).items() if k != "history"}
            for _, t in sorted(ws.trees.items())
            if owner is None or t.get("owner_agent_id") == owner
        ]
        return HandlerOutput(
            events=(),
            result={
                "base_sha": ws.base_sha,
                "trees": trees,
                "views": {k: dict(v) for k, v in ws.views.items()},
                "promotions": {k: dict(v) for k, v in ws.promotions.items()},
            },
        )

    # ------------------------------------------------------------------ recording

    def _handle_recorded(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        op_id, op = str(params["op_id"]), str(params["op"])
        proj = self._proj(ctx)
        record = proj.workspace.ops.get(op_id)
        if record is None or record.get("status") != "requested" or record.get("op") != op:
            return _reject(
                ctx,
                reason=f"Tree op '{op_id}' ({op}) is not pending",
                error_code="tree_op_not_pending",
            )
        if params.get("error") is not None:
            raw_outcome = params.get("outcome")
            code = (
                str(raw_outcome.get("code", "workspace_error"))
                if isinstance(raw_outcome, Mapping)
                else "workspace_error"
            )
            failed = {"op_id": op_id, "op": op, "error": str(params["error"]), "code": code}
            return HandlerOutput(
                events=(EmittedEvent(event_type="tree.operation.failed", payload=failed),),
                result=failed,
            )
        outcome = params.get("outcome")
        if not isinstance(outcome, Mapping):
            return _reject(
                ctx, reason="tree.recorded needs an outcome", error_code="invalid_outcome"
            )
        try:
            events, effects = self._outcome_events(proj, op_id, TreeOp(op), record, outcome)
        except (KeyError, TypeError, ValueError) as exc:
            return _reject(
                ctx, reason=f"Malformed outcome for '{op_id}': {exc}", error_code="invalid_outcome"
            )
        return HandlerOutput(
            events=events,
            pending_effects=effects,
            result={"op_id": op_id, "op": op, "outcome": copy.deepcopy(dict(outcome))},
        )

    def _outcome_events(
        self,
        proj: RunProjectionSet,
        op_id: str,
        op: TreeOp,
        record: Mapping[str, Any],
        outcome: Mapping[str, Any],
    ) -> tuple[tuple[EmittedEvent, ...], tuple[PendingEffectSpec, ...]]:
        params = record.get("params", {})
        base: dict[str, Any] = {"op_id": op_id}
        if op is TreeOp.INIT:
            payload = {
                **base,
                "base_sha": str(outcome["base_sha"]),
                "backend": str(outcome["backend"]),
                "source": str(params["source"]),
                "base_ref": str(params.get("base_ref", "HEAD")),
                "run_dir": str(outcome["run_dir"]),
                "root": TreeInfo.from_dict(outcome["root"]).to_dict(),
            }
            return (EmittedEvent(event_type="workspace.initialized", payload=payload),), ()
        if op in {TreeOp.CREATE, TreeOp.BRANCH}:
            tree = TreeInfo.from_dict(outcome)
            payload = {**base, "tree": tree.to_dict()}
            etype = "tree.created"
            if op is TreeOp.BRANCH:
                etype = "tree.branched"
                payload["source_tree"] = str(params["source_tree"])
            events: list[EmittedEvent] = [EmittedEvent(event_type=etype, payload=payload)]
            effects: list[PendingEffectSpec] = []
            # The tree now exists in the projection the assignment reads.
            proj_after = _with_tree(proj, tree)
            for agent_id in params.get("assign_to", ()) or ():
                evs, effs = self._assign(proj_after, str(agent_id), tree.tree_id)
                events.extend(evs)
                effects.extend(effs)
            return tuple(events), tuple(effects)
        if op is TreeOp.CHECKOUT:
            tree = TreeInfo.from_dict(outcome)
            payload = {
                **base,
                "tree_id": tree.tree_id,
                "ref": str(params["ref"]),
                "previous_commit": str(proj.workspace.trees[tree.tree_id]["head"]),
                "commit": tree.head,
            }
            return (EmittedEvent(event_type="tree.checked_out", payload=payload),), ()
        recorded_head = ""
        if op in {TreeOp.COMMIT, TreeOp.MERGE}:
            recorded_head = str(proj.workspace.trees[str(outcome["tree_id"])]["head"])
        if op is TreeOp.COMMIT:
            payload = {
                **base,
                "tree_id": str(outcome["tree_id"]),
                # Provenance comes from the log, not the port (M7 checker B1): a resume after a
                # crash re-observes an already-moved head, so `previous_commit`/`changed` are
                # derived from the head recorded before this op.
                "previous_commit": recorded_head,
                "commit": str(outcome["commit"]),
                "changed": str(outcome["commit"]) != recorded_head,
                "message": str(params.get("message", "")),
            }
            return (EmittedEvent(event_type="tree.committed", payload=payload),), ()
        if op is TreeOp.MERGE:
            payload = {
                **base,
                "tree_id": str(outcome["tree_id"]),
                # A merge that already ran before a crash resumes as "up_to_date" with the merge
                # commit as head; the log still records the move from the recorded head (B1).
                "status": (
                    str(outcome["status"])
                    if str(outcome["status"]) == "conflict"
                    or str(outcome["commit"]) == recorded_head
                    else "merged"
                ),
                "source_ref": str(outcome["source_ref"]),
                "source_commit": str(outcome["source_commit"]),
                "previous_commit": recorded_head,
                "commit": str(outcome["commit"]),
            }
            if str(outcome["status"]) == "conflict":
                payload["conflicts"] = [str(p) for p in outcome.get("conflicts", ())]
                payload.pop("status")
                return (EmittedEvent(event_type="tree.merge_conflicted", payload=payload),), ()
            return (EmittedEvent(event_type="tree.merged", payload=payload),), ()
        if op is TreeOp.PROMOTE:
            payload = {
                **base,
                "tree_id": str(outcome["tree_id"]),
                "target_ref": str(outcome["target_ref"]),
                "ref": str(outcome["ref"]),
                "commit": str(outcome["commit"]),
            }
            return (EmittedEvent(event_type="tree.promoted", payload=payload),), ()
        payload = {
            **base,
            "path": str(outcome["path"]),
            "heads": {str(k): str(v) for k, v in dict(outcome["heads"]).items()},
            "refs": {str(k): str(v) for k, v in dict(outcome.get("refs", {})).items()},
        }
        return (EmittedEvent(event_type="workspace.bundled", payload=payload),), ()

    # ------------------------------------------------------------------ assignment (M7-T4)

    def _assign(
        self, proj: RunProjectionSet, agent_id: str, tree_id: str
    ) -> tuple[tuple[EmittedEvent, ...], tuple[PendingEffectSpec, ...]]:
        """Point the agent's view at `tree_id` and rebind a live session if it needs it."""
        ws = proj.workspace
        run_dir = ws.run_dir or ""
        vpath = view_path(run_dir, agent_id)
        commit = str(ws.trees[tree_id]["head"])
        previous = ws.views.get(agent_id)
        previous_tree = str(previous["tree_id"]) if previous is not None else None

        effects: list[PendingEffectSpec] = [
            PendingEffectSpec(
                kind=BIND_VIEW_EFFECT_KIND,
                target_id=agent_id,
                payload={"agent_id": agent_id, "tree_id": tree_id},
                supports_dedup=True,
            )
        ]
        extra_events: list[EmittedEvent] = []
        rebind = "none"
        agent = proj.roster.agents.get(agent_id)
        if agent is not None and agent.status in ACTIVE_AGENT_STATES:
            cwd = agent.options.get("cwd")
            strategy = _rebind_strategy(agent)
            if previous_tree == tree_id and cwd == vpath:
                rebind = "none"
            elif strategy is CwdRebindStrategy.SYMLINK_LIVE and cwd == vpath:
                rebind = CwdRebindStrategy.SYMLINK_LIVE.value
            elif self._respawn_planner is not None:
                rebind = CwdRebindStrategy.RESPAWN_WITH_HANDOFF.value
                brief = continuation_brief(
                    agent_id=agent_id,
                    tree_id=tree_id,
                    commit=commit,
                    previous_tree=previous_tree,
                    path=vpath,
                )
                restarted, respawn_effects = self._respawn_planner(
                    proj.run_id,
                    agent,
                    reason=CWD_REBIND_REASON,
                    continuation=brief,
                    options={**dict(agent.options), "cwd": vpath},
                )
                extra_events.append(restarted)
                effects.extend(respawn_effects)
            else:
                rebind = "respawn_unavailable"

        assigned: dict[str, Any] = {
            "agent_id": agent_id,
            "tree_id": tree_id,
            "view_path": vpath,
            "commit": commit,
            "rebind": rebind,
        }
        if previous_tree is not None:
            assigned["previous_tree_id"] = previous_tree
        return (
            (EmittedEvent(event_type="workspace.assigned", payload=assigned), *extra_events),
            tuple(effects),
        )

    # ------------------------------------------------------------------ execution

    def auto_snapshot_skips(self, run_id: RunId) -> int:
        """Number of redundant landmark auto-snapshots skipped via HEAD digest dedup."""
        return self._auto_snapshot_skips.get(run_id, 0)

    def _on_event(self, event: Event) -> None:
        if self._auto_execute and event.type == "tree.operation.requested":
            self.execute(event.run_id, str(event.payload["op_id"]), cause=event)
            return
        if event.type == "workspace.bundled":
            ws = self.forest(event.run_id)
            if ws.bundles:
                self._last_bundled_digest[event.run_id] = _bundle_entry_digest(
                    ws.base_sha, ws.bundles[-1]
                )
            self._maybe_archive_terminated(event.run_id)
            return
        if not self._auto_snapshot or event.type not in AUTO_SNAPSHOT_EVENTS:
            return
        if event.type == "decision.completed" and bool(event.payload.get("accepted", False)):
            return
        self._maybe_auto_snapshot(event)
        if event.type == "run.terminated":
            self._maybe_archive_terminated(event.run_id)

    def _maybe_auto_snapshot(self, event: Event) -> None:
        run_id = event.run_id
        ws = self.forest(run_id)
        if not ws.initialized or ws.base_sha is None:
            return
        if any(ws.ops[o]["op"] == TreeOp.BUNDLE.value for o in ws.pending_ops()):
            return
        cur_digest = forest_heads_digest(ws)
        prev_digest = self._last_bundled_digest.get(run_id)
        if prev_digest is None and ws.bundles:
            prev_digest = _bundle_entry_digest(ws.base_sha, ws.bundles[-1])
        if prev_digest == cur_digest and ws.bundles:
            self._auto_snapshot_skips[run_id] = self._auto_snapshot_skips.get(run_id, 0) + 1
            return

        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        env_id, cmd_id = internal_command_ids(self._bus, run_id, "autosnap", seq)
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._snapshot_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="workspace.bundle",
                params={"reason": f"auto_snapshot:{event.type}"},
                cause=event.event_id,
            )
        )

    def _maybe_archive_terminated(self, run_id: RunId) -> None:
        if self._bundle_archiver is None or run_id in self._archived_runs:
            return
        events = tuple(self._bus.event_log.events(run_id))
        terminated = next((e for e in reversed(events) if e.type == "run.terminated"), None)
        if terminated is None:
            return
        ws = self.forest(run_id)
        if not ws.bundles:
            return
        outcome = str(terminated.payload.get("outcome") or "")
        had_diagnostic = any(e.type == "diagnostic.raised" for e in events)
        had_escalation = any(e.type in {"escalation.raised", "run.escalated"} for e in events)
        if outcome == "accepted" and not had_diagnostic and not had_escalation:
            return
        bundle_entry = ws.bundles[-1]
        bundle_path = str(bundle_entry.get("path") or "")
        if not bundle_path:
            return
        proj = self._bus.state_store.projections(run_id)
        meta = {
            "aim": proj.run_state.aim,
            "outcome": outcome,
            "had_diagnostic": had_diagnostic,
            "had_escalation": had_escalation,
            "base_sha": ws.base_sha,
            "bundle_seq": int(bundle_entry.get("seq", 0)),
        }
        try:
            self._bundle_archiver(run_id, bundle_path, events, meta)
            self._archived_runs.add(run_id)
        except Exception:
            return

    def _next_cmd_ids(self, run_id: RunId) -> tuple[Any, Any]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, "treerec", seq)

    def execute(self, run_id: RunId, op_id: str, *, cause: Event | None = None) -> None:
        """Run a requested op on the port and record its outcome via `tree.recorded`."""
        record = self.forest(run_id).ops.get(op_id)
        if record is None or record.get("status") != "requested":
            return
        op = TreeOp(str(record["op"]))
        params: Mapping[str, Any] = record.get("params", {})
        recorded: dict[str, Any] = {"op_id": op_id, "op": op.value}
        try:
            recorded["outcome"] = self._run_op(run_id, op, params)
        except WorkspaceError as exc:
            recorded["error"] = str(exc)
            recorded["outcome"] = {"code": exc.code}
        env_id, cmd_id = self._next_cmd_ids(run_id)
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._service_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="tree.recorded",
                params=recorded,
                cause=cause.event_id if cause is not None else None,
                idempotency_key=f"tree-recorded-{op_id}",
            )
        )

    def resume_pending(self, run_id: RunId) -> list[str]:
        """Re-run ops left `requested` by a crash (idempotent per op; M6-T5 pattern)."""
        resumed = self.forest(run_id).pending_ops()
        for op_id in resumed:
            self.execute(run_id, op_id)
        return resumed

    def _existing_tree(self, run_id: RunId, tree_id: str) -> TreeInfo | None:
        try:
            trees = self._port.list_trees(run_id)
        except WorkspaceError:
            return None
        return next((t for t in trees if t.tree_id == tree_id), None)

    def _run_op(self, run_id: RunId, op: TreeOp, params: Mapping[str, Any]) -> dict[str, Any]:
        port = self._port
        if op is TreeOp.INIT:
            return port.init_run(
                run_id, source=str(params["source"]), base_ref=str(params["base_ref"])
            ).to_dict()
        if op is TreeOp.CREATE:
            tree_id = str(params["tree_id"])
            # Idempotent after a crash: the op may already have run before it was recorded.
            existing = self._existing_tree(run_id, tree_id)
            if existing is not None:
                return existing.to_dict()
            return port.create(
                run_id,
                tree_id,
                base_ref=str(params["base_ref"]),
                kind=TreeKind(str(params["kind"])),
                owner_agent_id=_opt(params.get("owner_agent_id")),
            ).to_dict()
        if op is TreeOp.BRANCH:
            new_id = str(params["new_tree_id"])
            existing = self._existing_tree(run_id, new_id)
            if existing is not None:
                return existing.to_dict()
            return port.branch(
                run_id,
                str(params["source_tree"]),
                new_id,
                kind=TreeKind(str(params["kind"])),
                owner_agent_id=_opt(params.get("owner_agent_id")),
            ).to_dict()
        if op is TreeOp.CHECKOUT:
            return port.checkout(run_id, str(params["tree_id"]), str(params["ref"])).to_dict()
        if op is TreeOp.COMMIT:
            return port.snapshot(run_id, str(params["tree_id"]), str(params["message"])).to_dict()
        if op is TreeOp.MERGE:
            return port.merge(run_id, str(params["tree_id"]), str(params["source_ref"])).to_dict()
        if op is TreeOp.PROMOTE:
            return port.promote(run_id, str(params["tree_id"]), str(params["target_ref"])).to_dict()
        return port.bundle(run_id).to_dict()

    # ------------------------------------------------------------------ restore (arch §13.4)

    def restore_forest(
        self,
        run_id: RunId,
        *,
        port: WorkspacePort | None = None,
        at_seq: int | None = None,
        bundle_path: str | None = None,
        target_run_id: RunId | None = None,
    ) -> list[TreeInfo]:
        """Rebuild worktrees from `repo.bundle` with every tree at its recorded head.

        Heads come from the event log (folded up to `at_seq`), never from the bundle's branch
        tips, so a forest can be restored as of any sequence number the bundle covers.
        `target_run_id` restores into another run's directory (a fork, M9-T5).
        """
        target = port if port is not None else self._port
        current = self.forest(run_id)
        ws = current if at_seq is None else self.forest_at(run_id, at_seq)
        if ws.base_sha is None:
            msg = f"Run '{run_id}' has no workspace to restore"
            raise WorkspaceError(msg, code="workspace_not_initialized")
        path = bundle_path
        if path is None:
            if not current.bundles:
                msg = f"Run '{run_id}' has no recorded repo.bundle"
                raise WorkspaceError(msg, code="no_bundle")
            path = str(current.bundles[-1]["path"])
        trees = [
            TreeInfo.from_dict({**dict(t), "tree_id": tid}) for tid, t in sorted(ws.trees.items())
        ]
        dest = target_run_id if target_run_id is not None else run_id
        return list(target.restore(dest, path, trees, base_sha=ws.base_sha))


class WorkspaceEffectDispatcher:
    """Post-commit dispatcher for `workspace.bind_view` (re-points an agent's view path)."""

    def __init__(self, port: WorkspacePort) -> None:
        self._port = port
        self.bound_views: dict[tuple[RunId, str], str] = {}

    def dispatch(self, effect: PendingEffect) -> None:
        if effect.kind != BIND_VIEW_EFFECT_KIND:
            return
        agent_id = str(effect.payload["agent_id"])
        path = self._port.bind_view(effect.run_id, agent_id, str(effect.payload["tree_id"]))
        self.bound_views[(effect.run_id, agent_id)] = path


def _opt(value: Any) -> str | None:
    return str(value) if value is not None else None


def _rebind_strategy(agent: AgentRecord) -> CwdRebindStrategy:
    if agent.resolved_settings is not None:
        return agent.resolved_settings.cwd_rebind_strategy
    if agent.capability_descriptor is not None:
        return agent.capability_descriptor.cwd_rebind_strategy
    return CwdRebindStrategy.SYMLINK_LIVE


def _with_tree(proj: RunProjectionSet, tree: TreeInfo) -> RunProjectionSet:
    trees = {k: dict(v) for k, v in proj.workspace.trees.items()}
    trees[tree.tree_id] = tree.to_dict()
    workspace = WorkspaceProjection.from_dict({**proj.workspace.to_dict(), "trees": trees})
    return RunProjectionSet(
        run_id=proj.run_id,
        at_seq=proj.at_seq,
        run_state=proj.run_state,
        roster=proj.roster,
        topology=proj.topology,
        budget=proj.budget,
        candidates=proj.candidates,
        shared_state=proj.shared_state,
        control=proj.control,
        evaluation=proj.evaluation,
        health=proj.health,
        workspace=workspace,
    )


__all__ = [
    "BIND_VIEW_EFFECT_KIND",
    "CWD_REBIND_REASON",
    "WORKSPACE_MANAGER_PRINCIPAL",
    "RespawnPlanner",
    "WorkspaceEffectDispatcher",
    "WorkspaceManager",
    "continuation_brief",
]
