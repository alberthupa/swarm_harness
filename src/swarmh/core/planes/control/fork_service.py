"""Control-plane ForkService: counterfactual forks and decision sub-runs (M9-T3/T5, arch §13.4).

`run.fork` on a parent run records `run.forked` (who, at which seq, why, with what overrides).
After that commit the service materializes the child:

1. restores the parent's git forest as of `at_seq` from `repo.bundle` into the child's own run
   directory (through a callback wired by the composition root, so planes stay isolated);
2. seeds the child's log with the parent's events `1..at_seq` plus `run.fork.seeded`
   (`CommandBus.seed_forked_run`): the child's state at `at_seq` is the parent's, exactly;
3. re-activates the child's in-memory runtime (interaction/decision/policy plugins, timers);
4. applies `config_overrides` and the `apply` primitives to the child as the actor who forked,
   through the bus, with the child's own authority checks. This is where the child diverges.

A fork with `purpose=decision` is a bounded decision sub-run (arch §11.2): its first
`decision.completed` is reported back to the parent with the internal `subrun.report`.
Materialization is idempotent, so `reconcile` can finish a fork interrupted by a crash.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandStatus,
    Envelope,
    Event,
    PrimitiveMode,
    RunId,
    WorkspaceError,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    fork_command_ids,
)

FORK_SERVICE_PRINCIPAL = "fork_service"
DECISION_PURPOSE = "decision"
COUNTERFACTUAL_PURPOSE = "counterfactual"

# (parent_run_id, child_run_id, at_seq, bundle_path) -> restored trees as dicts.
WorkspaceRestorer = Callable[[RunId, RunId, int, str], Sequence[Mapping[str, Any]]]
RuntimeRestorer = Callable[[RunId], None]

_OVERRIDE_PRIMITIVES: tuple[tuple[str, str], ...] = (
    ("topology", "topology.reconfigure"),
    ("interaction", "interaction.switch"),
    ("decision", "decision.switch"),
)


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


def child_apply_plan(fork_payload: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Primitives applied to a child after seeding, in order (pure; ADR 0018)."""
    plan: list[tuple[str, dict[str, Any]]] = []
    overrides = fork_payload.get("config_overrides")
    if isinstance(overrides, Mapping):
        for key, primitive in _OVERRIDE_PRIMITIVES:
            spec = overrides.get(key)
            if isinstance(spec, Mapping):
                plan.append((primitive, dict(spec)))
    for item in fork_payload.get("apply", ()) or ():
        if isinstance(item, Mapping) and item.get("primitive"):
            raw = item.get("params")
            plan.append((str(item["primitive"]), dict(raw) if isinstance(raw, Mapping) else {}))
    return plan


class ForkService:
    """Owns `run.fork` / `subrun.report` and the materialization of forked runs."""

    def __init__(
        self,
        bus: CommandBus,
        *,
        scheduler: KernelScheduler | None = None,
        restore_workspace: WorkspaceRestorer | None = None,
        restore_runtime: RuntimeRestorer | None = None,
    ) -> None:
        self._bus = bus
        self._restore_workspace = restore_workspace
        self._restore_runtime = restore_runtime
        self._lock = threading.Lock()
        self._materializing: set[RunId] = set()
        self._reported: set[RunId] = set()
        self._child_decision_requested: set[RunId] = set()
        self._actor = Actor(kind=ActorKind.SERVICE, id=FORK_SERVICE_PRINCIPAL)
        self._policy_actor = Actor(kind=ActorKind.POLICY, id=f"policy:{FORK_SERVICE_PRINCIPAL}")

        self._bus.register_handler("run.fork", self._handle_fork)
        self._bus.register_handler("subrun.report", self._handle_report)
        watched = ("run.forked", "phase.exit_condition_met", "decision.completed")
        if scheduler is not None:
            self._unsubscribe = scheduler.subscribe(self._on_event, event_types=watched)
        else:
            self._unsubscribe = self._bus.subscribe(
                lambda ev: self._on_event(ev) if ev.type in watched else None
            )

    def close(self) -> None:
        self._unsubscribe()

    # ------------------------------------------------------------------ handlers
    def _handle_fork(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        run_id = ctx.envelope.run_id
        last_seq = self._bus.event_log.last_seq(run_id)
        at_seq = int(params["at_seq"]) if params.get("at_seq") is not None else last_seq
        if at_seq < 1 or at_seq > last_seq:
            return _reject(
                ctx,
                reason=f"at_seq must be within 1..{last_seq} for run '{run_id}', got {at_seq}",
                error_code="invalid_fork_seq",
            )
        proj = ctx.projections or self._bus.state_store.projections(run_id)
        children = list(proj.run_state.lineage.get("children", ()))
        child = str(params.get("child_run_id") or f"{run_id}-fork-{len(children) + 1}")
        if child == str(run_id) or self._run_exists(RunId(child)):
            return _reject(
                ctx,
                reason=f"Fork target run '{child}' already exists",
                error_code="fork_target_exists",
            )
        purpose = str(params.get("purpose") or COUNTERFACTUAL_PURPOSE)
        payload: dict[str, Any] = {"child_run_id": child, "at_seq": at_seq, "purpose": purpose}
        for key in ("config_overrides", "budget_slice", "apply", "candidate_ids"):
            if params.get(key):
                payload[key] = params[key]

        bundle = self._covering_bundle(run_id, at_seq, proj.workspace)
        if isinstance(bundle, str) and bundle.startswith("!"):
            return _reject(ctx, reason=bundle[1:], error_code="no_bundle_covering_seq")
        if bundle is not None:
            payload["bundle_path"] = bundle
        return HandlerOutput(
            events=(EmittedEvent(event_type="run.forked", payload=payload),),
            result={"child_run_id": child, "at_seq": at_seq, "purpose": purpose},
        )

    def _handle_report(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        proj = ctx.projections or self._bus.state_store.projections(ctx.envelope.run_id)
        child = str(params["child_run_id"])
        known = {str(c.get("child_run_id")) for c in proj.run_state.lineage.get("children", ())}
        if child not in known:
            return _reject(
                ctx,
                reason=f"'{child}' is not a sub-run of '{ctx.envelope.run_id}'",
                error_code="unknown_subrun",
            )
        payload: dict[str, Any] = {"child_run_id": child, "accepted": bool(params["accepted"])}
        for key in ("selected_candidate_id", "rationale", "protocol"):
            if params.get(key) is not None:
                payload[key] = str(params[key])
        return HandlerOutput(
            events=(EmittedEvent(event_type="subrun.reported", payload=payload),),
            result=dict(payload),
        )

    def _run_exists(self, run_id: RunId) -> bool:
        if self._bus.event_log.last_seq(run_id) > 0:
            return True
        storage = self._bus.storage
        return storage is not None and storage.last_seq(run_id) > 0

    def _covering_bundle(self, run_id: RunId, at_seq: int, workspace: Any) -> str | None:
        """Bundle holding every commit the forest references at `at_seq` (None: no forest).

        Returns an error string prefixed with `!` when the run has a forest but no bundle
        captured after the last tree change at or before `at_seq`.
        """
        if workspace.base_sha is None:
            return None
        last_tree_seq = max(
            (
                e.seq
                for e in self._bus.event_log.events(run_id)
                if e.seq <= at_seq
                and (e.type.startswith("tree.") or e.type == "workspace.initialized")
            ),
            default=0,
        )
        covering = [b for b in workspace.bundles if int(b.get("seq", 0)) >= last_tree_seq]
        if not covering:
            return (
                f"!Run '{run_id}' has no repo.bundle covering its forest at seq {at_seq}; "
                "capture one with `workspace.bundle` first"
            )
        return str(covering[-1]["path"])

    # ------------------------------------------------------------------ materialization
    def _on_event(self, event: Event) -> None:
        if event.type == "run.forked":
            self.materialize(event)
        elif event.type == "phase.exit_condition_met":
            self._maybe_request_child_decision(event)
        elif event.type == "decision.completed":
            self._maybe_report(event)

    def materialize(self, fork_event: Event) -> RunId:
        """Seed + restore + diverge one child; safe to call again for the same fork."""
        parent = fork_event.run_id
        payload = fork_event.payload
        child = RunId(str(payload["child_run_id"]))
        at_seq = int(payload["at_seq"])
        with self._lock:
            if child in self._materializing:
                return child
            self._materializing.add(child)
        try:
            if self._bus.event_log.last_seq(child) == 0:
                self._bus.ensure_hydrated(child)
            if self._bus.event_log.last_seq(child) == 0:
                seeded: dict[str, Any] = {
                    "purpose": str(payload.get("purpose", COUNTERFACTUAL_PURPOSE)),
                    "fork_event_id": str(fork_event.event_id),
                }
                for key in ("budget_slice", "candidate_ids"):
                    if payload.get(key):
                        seeded[key] = payload[key]
                bundle = payload.get("bundle_path")
                if bundle is not None and self._restore_workspace is not None:
                    try:
                        trees = self._restore_workspace(parent, child, at_seq, str(bundle))
                        seeded["restored_trees"] = [dict(t) for t in trees]
                    except WorkspaceError as exc:
                        seeded["workspace_error"] = str(exc)
                self._bus.seed_forked_run(
                    child,
                    parent_run_id=parent,
                    at_seq=at_seq,
                    seeded_payload=seeded,
                    actor=self._actor,
                )
            if self._restore_runtime is not None:
                self._restore_runtime(child)
            self._apply(child, fork_event)
        finally:
            with self._lock:
                self._materializing.discard(child)
        return child

    def _apply(self, child: RunId, fork_event: Event) -> None:
        for idx, (primitive, params) in enumerate(child_apply_plan(fork_event.payload), start=1):
            env_id, cmd_id = fork_command_ids(child, "fork_apply", f"{idx:03d}")
            self._bus.dispatch(
                Envelope(
                    envelope_id=env_id,
                    command_id=cmd_id,
                    run_id=child,
                    actor=fork_event.actor,
                    mode=PrimitiveMode.COMMAND,
                    primitive=primitive,
                    params=params,
                    justification=f"fork of '{fork_event.run_id}' at seq "
                    f"{fork_event.payload['at_seq']}",
                )
            )

    def _maybe_request_child_decision(self, event: Event) -> None:
        child = event.run_id
        proj = self._bus.state_store.projections(child)
        lineage = proj.run_state.lineage
        if lineage.get("purpose") != DECISION_PURPOSE:
            return
        if event.seq <= int(lineage.get("forked_at_seq", 0)) + 1:
            return
        with self._lock:
            if child in self._child_decision_requested or child in self._reported:
                return
            self._child_decision_requested.add(child)
        params: dict[str, Any] = {"reason": "decision sub-run review completed"}
        raw_cids = event.payload.get("candidate_ids")
        if isinstance(raw_cids, (list, tuple)) and raw_cids:
            params["candidate_ids"] = [str(c) for c in raw_cids]
        elif event.payload.get("candidate_id") is not None:
            params["candidate_ids"] = [str(event.payload["candidate_id"])]
        elif isinstance(lineage.get("candidate_ids"), (list, tuple)) and lineage["candidate_ids"]:
            params["candidate_ids"] = [str(c) for c in lineage["candidate_ids"]]
        env_id, cmd_id = fork_command_ids(child, "subrun_dec", f"{event.seq:06d}")
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=child,
                actor=self._policy_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="decision.request",
                params=params,
                cause=event.event_id,
            )
        )

    def _maybe_report(self, event: Event) -> None:
        child = event.run_id
        proj = self._bus.state_store.projections(child)
        lineage = proj.run_state.lineage
        if lineage.get("purpose") != DECISION_PURPOSE:
            return
        # Only the child's own decisions count, never ones copied from the parent's prefix.
        forked_at = int(lineage.get("forked_at_seq", 0))
        if event.seq <= forked_at + 1:
            return
        with self._lock:
            if child in self._reported:
                return
            self._reported.add(child)
        parent = RunId(str(lineage["parent_run_id"]))
        accepted = bool(event.payload.get("accepted", False))
        params: dict[str, Any] = {
            "child_run_id": str(child),
            "accepted": accepted,
            "rationale": str(event.payload.get("rationale", "")),
            "protocol": str(event.payload.get("protocol", "")),
        }
        if event.payload.get("selected_candidate_id") is not None:
            params["selected_candidate_id"] = str(event.payload["selected_candidate_id"])
        env_id, cmd_id = fork_command_ids(parent, "subrun_report", str(child))
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=parent,
                actor=self._actor,
                mode=PrimitiveMode.COMMAND,
                primitive="subrun.report",
                params=params,
                cause=event.event_id,
            )
        )
        # If the decision sub-run spawned its own judge sessions, terminate the child cleanly
        # after reporting so judge sessions and surface dirs do not linger.
        spawned_in_child = any(
            rec.spawned_at_seq > forked_at for rec in proj.roster.agents.values()
        )
        if spawned_in_child and proj.run_state.status not in {"completed", "terminated"}:
            term_params: dict[str, Any] = {
                "outcome": "accepted" if accepted else "aborted",
                "reason": f"Decision sub-run reported to parent '{parent}'",
            }
            if accepted and event.payload.get("selected_candidate_id") is not None:
                term_params["selected_candidate_id"] = str(event.payload["selected_candidate_id"])
            t_env, t_cmd = fork_command_ids(child, "subrun_term", str(child))
            self._bus.dispatch(
                Envelope(
                    envelope_id=t_env,
                    command_id=t_cmd,
                    run_id=child,
                    actor=self._policy_actor,
                    mode=PrimitiveMode.COMMAND,
                    primitive="run.terminate",
                    params=term_params,
                    cause=event.event_id,
                )
            )

    def reconcile(self, run_ids: Sequence[RunId]) -> list[RunId]:
        """Finish forks a crash interrupted (child missing) and unreported decision sub-runs."""
        finished: list[RunId] = []
        for rid in run_ids:
            self._bus.ensure_hydrated(rid)
            for ev in self._bus.event_log.events(rid):
                if ev.type == "run.forked":
                    child = RunId(str(ev.payload["child_run_id"]))
                    self._bus.ensure_hydrated(child)
                    if self._bus.event_log.last_seq(child) == 0:
                        finished.append(self.materialize(ev))
        return finished


__all__ = [
    "COUNTERFACTUAL_PURPOSE",
    "DECISION_PURPOSE",
    "FORK_SERVICE_PRINCIPAL",
    "ForkService",
    "RuntimeRestorer",
    "WorkspaceRestorer",
    "child_apply_plan",
]
