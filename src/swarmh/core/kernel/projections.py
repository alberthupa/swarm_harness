"""Pure deterministic event-to-projection reducers for all five projections (M2-T3)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from swarmh.core.domain import (
    ALL_PROJECTION_NAMES,
    AgentRecord,
    AgentUsageRecord,
    ApprovalMode,
    BlackboardClaimRecord,
    BlackboardPostRecord,
    BudgetProjection,
    CandidateRecord,
    CandidatesProjection,
    ConfigRevision,
    ControlProjection,
    DecisionRecord,
    EvaluationProjection,
    Event,
    HarnessCapabilityDescriptor,
    HealthProjection,
    HypothesisRecord,
    ObjectiveRevision,
    PhaseId,
    PhaseRecord,
    ResolvedLaunchSettings,
    RosterProjection,
    RunId,
    RunProjectionSet,
    RunStateProjection,
    SequenceConflictError,
    SharedStateProjection,
    StoragePort,
    TopologyProjection,
    WorkspaceProjection,
    pairing_key,
)


def initial_projections(run_id: RunId) -> RunProjectionSet:
    """Return an empty, clean RunProjectionSet at sequence 0 for `run_id`."""
    return RunProjectionSet(
        run_id=run_id,
        at_seq=0,
        run_state=RunStateProjection(run_id=run_id, at_seq=0),
        roster=RosterProjection(run_id=run_id, at_seq=0),
        topology=TopologyProjection(run_id=run_id, at_seq=0),
        budget=BudgetProjection(run_id=run_id, at_seq=0),
        candidates=CandidatesProjection(run_id=run_id, at_seq=0),
        shared_state=SharedStateProjection(run_id=run_id, at_seq=0),
        control=ControlProjection(run_id=run_id, at_seq=0),
        evaluation=EvaluationProjection(run_id=run_id, at_seq=0),
        health=HealthProjection(run_id=run_id, at_seq=0),
        workspace=WorkspaceProjection(run_id=run_id, at_seq=0),
    )


def _fold_run_state(state: RunStateProjection, event: Event) -> RunStateProjection:
    revisions = dict(state.revisions)
    locks = set(state.locks)
    pending = {k: copy.deepcopy(dict(v)) for k, v in state.pending_approvals.items()}
    approved = {k: copy.deepcopy(dict(v)) for k, v in state.approved_approvals.items()}
    auto_approve_after_seconds = state.auto_approve_after_seconds
    permission_overrides = dict(state.permission_overrides)
    operator_denied = set(state.operator_denied_primitives)
    status = state.status
    aim = state.aim
    working_dir = state.working_dir
    approval_mode = state.approval_mode
    current_phase_id = event.phase_id if event.phase_id is not None else state.current_phase_id
    interaction_protocol = state.interaction_protocol
    decision_protocol = state.decision_protocol
    outcome = state.outcome
    termination_reason = state.termination_reason
    selected_candidate_id = state.selected_candidate_id
    applied_count = state.applied_count
    rejected_count = state.rejected_count

    etype = event.type
    payload = event.payload

    if etype == "run.created":
        status = "draft"
        aim = str(payload["aim"])
        if payload.get("working_dir") is not None:
            working_dir = str(payload["working_dir"])
        approval_mode = ApprovalMode(
            str(payload.get("approval_mode", ApprovalMode.SUPERVISED.value))
        )
        revisions["run"] = revisions.get("run", 0) + 1
        if "budget" in payload and isinstance(payload["budget"], Mapping):
            revisions["budget"] = revisions.get("budget", 0) + 1
        applied_count += 1
    elif etype == "run.intake.started":
        status = "intake"
        applied_count += 1
    elif etype == "run.awaiting_approval":
        status = "awaiting_approval"
        applied_count += 1
    elif etype in {"objective.proposed", "objective.amended"}:
        revisions["objective"] = int(payload.get("revision", revisions.get("objective", 0) + 1))
        if etype == "objective.amended" and status == "awaiting_approval":
            status = "intake"
        applied_count += 1
    elif etype == "objective.approved":
        applied_count += 1
    elif etype in {"config.proposed", "config.amended"}:
        revisions["config"] = int(payload.get("revision", revisions.get("config", 0) + 1))
        if etype == "config.amended" and status == "awaiting_approval":
            status = "intake"
        applied_count += 1
    elif etype == "config.approved":
        applied_count += 1
    elif etype == "run.paused":
        status = "paused"
        revisions["run"] = revisions.get("run", 0) + 1
        applied_count += 1
    elif etype == "run.resumed":
        status = "running"
        revisions["run"] = revisions.get("run", 0) + 1
        applied_count += 1
    elif etype == "run.escalated":
        if payload.get("severity") == "critical" and status in {
            "running",
            "evaluating",
            "deciding",
        }:
            status = "paused"
        applied_count += 1
    elif etype == "run.finalizing":
        status = "finalizing"
        applied_count += 1
    elif etype == "run.terminated":
        status = "terminated"
        outcome = str(payload["outcome"])
        if payload.get("reason") is not None:
            termination_reason = str(payload["reason"])
        if payload.get("selected_candidate_id") is not None:
            selected_candidate_id = str(payload["selected_candidate_id"])
        revisions["run"] = revisions.get("run", 0) + 1
        applied_count += 1
    elif etype == "phase.started":
        status = "running"
        if payload.get("phase_id") is not None:
            current_phase_id = PhaseId(str(payload["phase_id"]))
        revisions["phase"] = revisions.get("phase", 0) + 1
        applied_count += 1
    elif etype in {"phase.completed", "phase.ended"}:
        revisions["phase"] = revisions.get("phase", 0) + 1
        applied_count += 1
    elif etype == "evaluation.requested":
        if status == "running":
            status = "evaluating"
        applied_count += 1
    elif etype in {"evaluation.completed", "evaluation.failed", "evaluation.superseded"}:
        if status == "evaluating":
            status = "running"
        applied_count += 1
    elif etype in {"evaluation.checkpoint.requested", "evaluation.checkpoint.completed"}:
        # Checkpoints never alter run lifecycle status or phase.
        applied_count += 1
    elif etype == "decision.requested":
        if status in {"running", "evaluating"}:
            status = "deciding"
        applied_count += 1
    elif etype == "decision.completed":
        if status == "deciding":
            status = "running"
        if bool(payload.get("accepted")) and payload.get("selected_candidate_id") is not None:
            selected_candidate_id = str(payload["selected_candidate_id"])
        applied_count += 1
    elif etype == "topology.reconfigured":
        revisions["topology"] = revisions.get("topology", 0) + 1
        revisions["config"] = revisions.get("config", 0) + 1
        applied_count += 1
    elif etype == "interaction.switched":
        interaction_protocol = str(payload["protocol"])
        revisions["interaction"] = revisions.get("interaction", 0) + 1
        revisions["phase"] = revisions.get("phase", 0) + 1
        applied_count += 1
    elif etype == "decision.switched":
        decision_protocol = str(payload["protocol"])
        revisions["decision"] = revisions.get("decision", 0) + 1
        revisions["phase"] = revisions.get("phase", 0) + 1
        applied_count += 1
    elif etype == "budget.updated":
        revisions["budget"] = revisions.get("budget", 0) + 1
        applied_count += 1
    elif etype == "lock.updated":
        dim = str(payload["dimension"])
        if bool(payload["locked"]):
            locks.add(dim)
        else:
            locks.discard(dim)
        revisions["config"] = revisions.get("config", 0) + 1
        applied_count += 1
    elif etype == "primitive.pending_approval":
        cmd_id = str(payload["command_id"])
        record = copy.deepcopy(dict(payload))
        # The proposer and when it was queued: the approved execution re-runs as this actor
        # and the supervised auto-approve timer is measured from this time (ADR 0016).
        record.setdefault("actor", event.actor.to_dict())
        record.setdefault("pending_seq", event.seq)
        record.setdefault("pending_at", event.timestamp)
        pending[cmd_id] = record
    elif etype == "primitive.rejected":
        rejected_count += 1
    elif etype == "approval.granted":
        cmd_id = str(payload["command_id"])
        granted = pending.pop(cmd_id, None)
        if granted is not None:
            granted["granted_by"] = event.actor.to_dict()
            granted["grant_event_id"] = str(event.event_id)
            granted["auto"] = bool(payload.get("auto", False))
            approved[cmd_id] = granted
        applied_count += 1
    elif etype == "approval.denied":
        pending.pop(str(payload["command_id"]), None)
        applied_count += 1
    elif etype == "approval.executed":
        approved.pop(str(payload["command_id"]), None)
        applied_count += 1
    elif etype == "approval.configured":
        if payload.get("approval_mode") is not None:
            approval_mode = ApprovalMode(str(payload["approval_mode"]))
        if "auto_approve_after_seconds" in payload:
            raw_after = payload["auto_approve_after_seconds"]
            auto_approve_after_seconds = float(raw_after) if raw_after is not None else None
        if payload.get("permission_overrides") is not None:
            permission_overrides = {
                str(k): str(v) for k, v in dict(payload["permission_overrides"]).items()
            }
        if payload.get("operator_denied_primitives") is not None:
            operator_denied = {str(x) for x in payload["operator_denied_primitives"]}
        revisions["config"] = revisions.get("config", 0) + 1
        applied_count += 1
    else:
        applied_count += 1

    return RunStateProjection(
        run_id=state.run_id,
        at_seq=event.seq,
        status=status,
        aim=aim,
        working_dir=working_dir,
        approval_mode=approval_mode,
        current_phase_id=current_phase_id,
        interaction_protocol=interaction_protocol,
        decision_protocol=decision_protocol,
        locks=tuple(sorted(locks)),
        revisions=revisions,
        pending_approvals=pending,
        approved_approvals=approved,
        auto_approve_after_seconds=auto_approve_after_seconds,
        permission_overrides=permission_overrides,
        operator_denied_primitives=tuple(operator_denied),
        outcome=outcome,
        termination_reason=termination_reason,
        selected_candidate_id=selected_candidate_id,
        applied_count=applied_count,
        rejected_count=rejected_count,
        recoveries=state.recoveries + (1 if etype == "run.recovered" else 0),
        lineage=_fold_lineage(state.lineage, event),
    )


def _fold_lineage(lineage: Mapping[str, Any], event: Event) -> Mapping[str, Any]:
    """Fork lineage (M9-T5): a parent lists its children, a child names its parent."""
    payload = event.payload
    if event.type == "run.forked":
        children = [copy.deepcopy(dict(c)) for c in lineage.get("children", ())]
        children.append(
            {
                "child_run_id": str(payload["child_run_id"]),
                "at_seq": int(payload["at_seq"]),
                "purpose": str(payload.get("purpose", "counterfactual")),
                "fork_event_id": str(event.event_id),
            }
        )
        return {**copy.deepcopy(dict(lineage)), "children": children}
    if event.type == "run.fork.seeded":
        # A child starts with the parent's lineage copied in; it is replaced, not merged.
        return {
            "parent_run_id": str(payload["parent_run_id"]),
            "forked_at_seq": int(payload["at_seq"]),
            "purpose": str(payload.get("purpose", "counterfactual")),
            "fork_event_id": str(payload.get("fork_event_id", "")),
            "children": [],
        }
    return lineage


def _apply_fork_seed(state: RunProjectionSet, event: Event) -> RunProjectionSet:
    """Fold `run.fork.seeded` beyond lineage (M9-T5, ADR 0018).

    - The fork owns no live session: every agent is detached (`lost`, no session id), so no
      directive meant for the child can reach the parent's terminals.
    - A budget slice replaces the inherited limits.
    - Restored trees point at the child's own worktree paths.
    """
    payload = event.payload
    agents = {
        aid: replace(rec, status="lost", session_id=None, updated_at_seq=event.seq)
        if rec.status not in {"done", "exited", "failed", "lost"}
        else replace(rec, session_id=None)
        for aid, rec in state.roster.agents.items()
    }
    roster = replace(state.roster, agents=agents)
    budget = state.budget
    slice_ = payload.get("budget_slice")
    if isinstance(slice_, Mapping):
        changes = {
            k: slice_[k]
            for k in ("max_tokens", "max_cost_usd", "max_wall_seconds", "max_turns")
            if k in slice_
        }
        budget = replace(budget, **changes)
    workspace = state.workspace
    restored = payload.get("restored_trees")
    if isinstance(restored, (list, tuple)) and restored:
        trees = {k: dict(v) for k, v in workspace.trees.items()}
        for tree in restored:
            if isinstance(tree, Mapping) and str(tree.get("tree_id")) in trees:
                trees[str(tree["tree_id"])]["path"] = str(tree.get("path"))
        workspace = WorkspaceProjection.from_dict({**workspace.to_dict(), "trees": trees})
    # Forks inherit completed evaluation/checkpoint history only — pending work is cleared.
    eval_proj = state.evaluation
    if eval_proj.pending_checkpoints or any(
        r.get("status") == "pending" for r in eval_proj.requests.values()
    ):
        clean_reqs = {
            k: dict(v) for k, v in eval_proj.requests.items() if v.get("status") != "pending"
        }
        eval_proj = EvaluationProjection(
            run_id=eval_proj.run_id,
            at_seq=eval_proj.at_seq,
            evaluators=eval_proj.evaluators,
            requests=clean_reqs,
            results=eval_proj.results,
            latest_eval_id=eval_proj.latest_eval_id,
            diagnostics=eval_proj.diagnostics,
            checkpoints=eval_proj.checkpoints,
            pending_checkpoints={},
            latest_checkpoint_id=eval_proj.latest_checkpoint_id,
        )
    return RunProjectionSet(
        run_id=state.run_id,
        at_seq=state.at_seq,
        run_state=state.run_state,
        roster=roster,
        topology=state.topology,
        budget=budget,
        candidates=state.candidates,
        shared_state=state.shared_state,
        control=state.control,
        evaluation=eval_proj,
        health=state.health,
        workspace=workspace,
    )


def _fold_roster(roster: RosterProjection, event: Event) -> RosterProjection:
    agents = dict(roster.agents)
    etype = event.type
    payload = event.payload

    # Unwrap internal.signal.recorded if applicable for session/health signals.
    signal_primitive: str | None = None
    signal_params: Mapping[str, Any] = payload
    if etype == "internal.signal.recorded":
        signal_primitive = str(payload.get("primitive", ""))
        raw_params = payload.get("params", {})
        signal_params = raw_params if isinstance(raw_params, Mapping) else {}

    if etype == "agent.spawned":
        aid = str(payload["agent_id"])
        harness = str(payload["harness"])
        raw_resolved = payload.get("resolved_settings")
        resolved_settings = (
            ResolvedLaunchSettings.from_dict(raw_resolved)
            if isinstance(raw_resolved, Mapping)
            else None
        )
        raw_desc = payload.get("capability_descriptor")
        capability_descriptor = (
            HarnessCapabilityDescriptor.from_dict(raw_desc)
            if isinstance(raw_desc, Mapping)
            else None
        )
        model = (
            resolved_settings.resolved_model
            if resolved_settings is not None
            else str(payload["model"])
        )
        role = str(payload["role"]) if payload.get("role") is not None else None
        effort = (
            resolved_settings.resolved_effort
            if resolved_settings is not None
            else (str(payload["effort"]) if payload.get("effort") is not None else None)
        )
        options = (
            dict(payload.get("options", {})) if isinstance(payload.get("options"), Mapping) else {}
        )
        session_id = str(payload["session_id"]) if payload.get("session_id") is not None else None
        status = str(payload.get("status", "starting"))
        history_entry: dict[str, Any] = {
            "at_seq": event.seq,
            "harness": harness,
            "model": model,
            "effort": effort,
            "reason": "initial_spawn",
        }
        if resolved_settings is not None:
            history_entry["resolved_settings"] = resolved_settings.to_dict()
            history_entry["pairing_fingerprint"] = resolved_settings.pairing_fingerprint()
        if capability_descriptor is not None:
            history_entry["capability_descriptor"] = capability_descriptor.to_dict()
        agents[aid] = AgentRecord(
            agent_id=aid,
            harness=harness,
            model=model,
            role=role,
            effort=effort,
            options=options,
            status=status,
            health=str(payload.get("health", "healthy")),
            session_id=session_id,
            spawned_at_seq=event.seq,
            updated_at_seq=event.seq,
            restarts=0,
            pairing_history=(history_entry,),
            resolved_settings=resolved_settings,
            capability_descriptor=capability_descriptor,
        )
    elif etype == "agent.killed":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(
                existing,
                status=str(payload.get("status", "killed")),
                updated_at_seq=event.seq,
            )
    elif etype == "agent.blocked":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_sess = (
                str(payload["session_id"])
                if payload.get("session_id") is not None
                else existing.session_id
            )
            agents[aid] = replace(
                existing,
                status="blocked",
                session_id=new_sess,
                updated_at_seq=event.seq,
            )
    elif etype == "agent.exited":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_sess = (
                str(payload["session_id"])
                if payload.get("session_id") is not None
                else existing.session_id
            )
            agents[aid] = replace(
                existing,
                status="exited",
                session_id=new_sess,
                updated_at_seq=event.seq,
            )
    elif etype == "agent.stalled":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(existing, health="stalled", updated_at_seq=event.seq)
    elif etype == "agent.lost":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(existing, status="lost", updated_at_seq=event.seq)
    elif etype == "agent.failed":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(existing, status="failed", updated_at_seq=event.seq)
    elif etype == "agent.done":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(existing, status="done", updated_at_seq=event.seq)
    elif etype == "agent.restarted":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_sess = (
                str(payload["session_id"])
                if payload.get("session_id") is not None
                else existing.session_id
            )
            agents[aid] = replace(
                existing,
                status=str(payload.get("status", "starting")),
                session_id=new_sess,
                restarts=existing.restarts + 1,
                updated_at_seq=event.seq,
                # A cwd rebind restarts the agent in its view path (M7-T4, ADR 0015).
                options=(
                    dict(payload["options"])
                    if isinstance(payload.get("options"), Mapping)
                    else existing.options
                ),
            )
    elif etype == "agent.state.changed" or signal_primitive == "observe_session":
        aid = str(signal_params["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_state = str(signal_params["state"])
            new_sess = (
                str(signal_params["session_id"])
                if signal_params.get("session_id") is not None
                else existing.session_id
            )
            agents[aid] = replace(
                existing,
                status=new_state,
                session_id=new_sess,
                updated_at_seq=event.seq,
            )
    elif etype == "agent.health.changed" or signal_primitive == "agent.health.changed":
        aid = str(signal_params["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            agents[aid] = replace(
                existing,
                health=str(signal_params["new_state"]),
                updated_at_seq=event.seq,
            )
    elif etype == "agent.heartbeat" or signal_primitive == "agent.heartbeat":
        aid = str(signal_params["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_sess = (
                str(signal_params["session_id"])
                if signal_params.get("session_id") is not None
                else existing.session_id
            )
            agents[aid] = replace(
                existing,
                session_id=new_sess,
                updated_at_seq=event.seq,
            )
    elif etype == "pairing.replaced":
        aid = str(payload["agent_id"])
        existing = agents.get(aid)
        if existing is not None:
            new_harness = str(payload["harness"])
            raw_resolved = payload.get("resolved_settings")
            resolved_settings = (
                ResolvedLaunchSettings.from_dict(raw_resolved)
                if isinstance(raw_resolved, Mapping)
                else existing.resolved_settings
            )
            raw_desc = payload.get("capability_descriptor")
            capability_descriptor = (
                HarnessCapabilityDescriptor.from_dict(raw_desc)
                if isinstance(raw_desc, Mapping)
                else existing.capability_descriptor
            )
            new_model = (
                resolved_settings.resolved_model
                if resolved_settings is not None and isinstance(raw_resolved, Mapping)
                else str(payload["model"])
            )
            new_effort = (
                resolved_settings.resolved_effort
                if resolved_settings is not None and isinstance(raw_resolved, Mapping)
                else existing.effort
            )
            new_options = (
                dict(payload["options"])
                if isinstance(payload.get("options"), Mapping)
                else dict(existing.options)
            )
            entry: dict[str, Any] = {
                "at_seq": event.seq,
                "harness": new_harness,
                "model": new_model,
                "effort": new_effort,
                "reason": str(payload.get("reason", "pairing_replaced")),
            }
            if resolved_settings is not None and isinstance(raw_resolved, Mapping):
                entry["resolved_settings"] = resolved_settings.to_dict()
                entry["pairing_fingerprint"] = resolved_settings.pairing_fingerprint()
            if capability_descriptor is not None and isinstance(raw_desc, Mapping):
                entry["capability_descriptor"] = capability_descriptor.to_dict()
            agents[aid] = replace(
                existing,
                harness=new_harness,
                model=new_model,
                effort=new_effort,
                options=new_options,
                updated_at_seq=event.seq,
                pairing_history=(*existing.pairing_history, entry),
                resolved_settings=resolved_settings,
                capability_descriptor=capability_descriptor,
            )

    return RosterProjection(run_id=roster.run_id, at_seq=event.seq, agents=agents)


def _normalize_edges(raw_edges: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw_edges, (list, tuple)):
        return ()
    parsed: list[tuple[str, str]] = []
    for item in raw_edges:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            parsed.append((str(item[0]), str(item[1])))
        elif isinstance(item, Mapping) and "from" in item and "to" in item:
            parsed.append((str(item["from"]), str(item["to"])))
    return tuple(sorted(parsed))


def _fold_topology(topo: TopologyProjection, event: Event) -> TopologyProjection:
    etype = event.type
    payload = event.payload

    if etype == "topology.reconfigured":
        graph = str(payload["graph"])
        edges = _normalize_edges(payload["edges"]) if "edges" in payload else topo.edges
        roles = dict(topo.roles)
        if isinstance(payload.get("roles"), Mapping):
            roles = {str(k): str(v) for k, v in payload["roles"].items()}
        history_entry: dict[str, Any] = {
            "at_seq": event.seq,
            "graph": graph,
            "actor": event.actor.to_dict(),
        }
        if event.cause is not None:
            history_entry["cause"] = str(event.cause)
        return TopologyProjection(
            run_id=topo.run_id,
            at_seq=event.seq,
            revision=topo.revision + 1,
            graph=graph,
            edges=edges,
            roles=roles,
            history=(*topo.history, history_entry),
            spec=dict(payload["spec"]) if isinstance(payload.get("spec"), Mapping) else {},
        )

    if etype == "agent.spawned" and payload.get("role") is not None:
        roles = dict(topo.roles)
        roles[str(payload["agent_id"])] = str(payload["role"])
        return TopologyProjection(
            run_id=topo.run_id,
            at_seq=event.seq,
            revision=topo.revision,
            graph=topo.graph,
            edges=topo.edges,
            roles=roles,
            history=topo.history,
            spec=topo.spec,
        )

    if etype == "agent.killed":
        aid = str(payload["agent_id"])
        roles = {k: v for k, v in topo.roles.items() if k != aid}
        edges = tuple((a, b) for a, b in topo.edges if a != aid and b != aid)
        return TopologyProjection(
            run_id=topo.run_id,
            at_seq=event.seq,
            revision=topo.revision,
            graph=topo.graph,
            edges=edges,
            roles=roles,
            history=topo.history,
            spec=topo.spec,
        )

    return TopologyProjection(
        run_id=topo.run_id,
        at_seq=event.seq,
        revision=topo.revision,
        graph=topo.graph,
        edges=topo.edges,
        roles=topo.roles,
        history=topo.history,
        spec=topo.spec,
    )


def _fold_budget(budget: BudgetProjection, event: Event) -> BudgetProjection:
    etype = event.type
    payload = event.payload

    max_tokens = budget.max_tokens
    max_cost_usd = budget.max_cost_usd
    max_wall_seconds = budget.max_wall_seconds
    max_turns = budget.max_turns
    revision = budget.revision
    used_input = budget.used_input_tokens
    used_output = budget.used_output_tokens
    used_total = budget.used_total_tokens
    used_cost = budget.used_cost_usd
    used_turns = budget.used_turns
    used_tool_calls = budget.used_tool_calls
    health_probes = budget.health_probes
    by_agent = dict(budget.by_agent)

    if etype == "run.created" and isinstance(payload.get("budget"), Mapping):
        cfg = payload["budget"]
        if cfg.get("max_tokens") is not None:
            max_tokens = int(cfg["max_tokens"])
        if cfg.get("max_cost_usd") is not None:
            max_cost_usd = round(float(cfg["max_cost_usd"]), 10)
        if cfg.get("max_wall_seconds") is not None:
            max_wall_seconds = int(cfg["max_wall_seconds"])
        if cfg.get("max_turns") is not None:
            max_turns = int(cfg["max_turns"])
        revision += 1
    elif etype == "budget.updated":
        if payload.get("max_tokens") is not None:
            max_tokens = int(payload["max_tokens"])
        if payload.get("max_cost_usd") is not None:
            max_cost_usd = round(float(payload["max_cost_usd"]), 10)
        if payload.get("max_wall_seconds") is not None:
            max_wall_seconds = int(payload["max_wall_seconds"])
        if payload.get("max_turns") is not None:
            max_turns = int(payload["max_turns"])
        revision += 1
    else:
        usage_params: Mapping[str, Any] | None = None
        if etype == "agent.usage.recorded":
            usage_params = payload
        elif etype == "internal.signal.recorded" and payload.get("primitive") == "agent.usage":
            raw = payload.get("params")
            if isinstance(raw, Mapping):
                usage_params = raw

        if etype == "health.checked":
            used_cost = round(used_cost + float(payload.get("cost_usd", 0.0) or 0.0), 10)
            probe = payload.get("probe")
            if (
                not bool(payload.get("cached", False))
                and isinstance(probe, Mapping)
                and bool(probe.get("attempted", False))
            ):
                health_probes += 1

        if usage_params is not None:
            aid = str(usage_params["agent_id"])
            in_tok = int(usage_params.get("input_tokens", 0))
            out_tok = int(usage_params.get("output_tokens", 0))
            cost = round(float(usage_params.get("cost_usd", 0.0)), 10)
            tool_calls = int(usage_params.get("tool_calls", 0) or 0)
            tot_tok = in_tok + out_tok
            default_turns = 0 if (tool_calls > 0 and tot_tok == 0 and cost == 0.0) else 1
            turns = int(
                usage_params["turns"] if usage_params.get("turns") is not None else default_turns
            )

            used_input += in_tok
            used_output += out_tok
            used_total += tot_tok
            used_cost = round(used_cost + cost, 10)
            used_turns += turns
            used_tool_calls += tool_calls

            prev = by_agent.get(aid, AgentUsageRecord(agent_id=aid))
            by_agent[aid] = AgentUsageRecord(
                agent_id=aid,
                input_tokens=prev.input_tokens + in_tok,
                output_tokens=prev.output_tokens + out_tok,
                total_tokens=prev.total_tokens + tot_tok,
                cost_usd=round(prev.cost_usd + cost, 10),
                turns=prev.turns + turns,
                tool_calls=prev.tool_calls + tool_calls,
            )

    return BudgetProjection(
        run_id=budget.run_id,
        at_seq=event.seq,
        revision=revision,
        max_tokens=max_tokens,
        max_cost_usd=max_cost_usd,
        max_wall_seconds=max_wall_seconds,
        max_turns=max_turns,
        used_input_tokens=used_input,
        used_output_tokens=used_output,
        used_total_tokens=used_total,
        used_cost_usd=used_cost,
        used_turns=used_turns,
        used_tool_calls=used_tool_calls,
        health_probes=health_probes,
        by_agent=by_agent,
    )


def _fold_candidates(cands: CandidatesProjection, event: Event) -> CandidatesProjection:
    items = dict(cands.candidates)
    selected_id = cands.selected_candidate_id
    etype = event.type
    payload = event.payload

    if etype == "candidate.published":
        cid = str(payload["candidate_id"])
        summary = str(payload["summary"])
        artifact_ref = (
            str(payload["artifact_ref"]) if payload.get("artifact_ref") is not None else None
        )
        tree_commit = (
            str(payload["tree_commit"]) if payload.get("tree_commit") is not None else None
        )
        existing = items.get(cid)
        next_rev = (
            int(payload["revision"])
            if payload.get("revision") is not None
            else (existing.current_revision + 1 if existing is not None else 1)
        )
        rev_entry: dict[str, Any] = {
            "revision": next_rev,
            "summary": summary,
            "artifact_ref": artifact_ref,
            "tree_commit": tree_commit,
            "at_seq": event.seq,
            "actor": event.actor.to_dict(),
        }
        if payload.get("tree_id") is not None:
            rev_entry["tree_id"] = str(payload["tree_id"])
        if isinstance(payload.get("parent_candidate_ids"), (list, tuple)):
            rev_entry["parent_candidate_ids"] = [str(p) for p in payload["parent_candidate_ids"]]
        if existing is None:
            items[cid] = CandidateRecord(
                candidate_id=cid,
                author_id=event.actor.id,
                author_kind=event.actor.kind.value,
                current_revision=next_rev,
                summary=summary,
                artifact_ref=artifact_ref,
                tree_commit=tree_commit,
                revisions=(rev_entry,),
                approvals={},
                objections=(),
                status="published",
            )
        else:
            items[cid] = CandidateRecord(
                candidate_id=existing.candidate_id,
                author_id=existing.author_id,
                author_kind=existing.author_kind,
                current_revision=next_rev,
                summary=summary,
                artifact_ref=artifact_ref if artifact_ref is not None else existing.artifact_ref,
                tree_commit=tree_commit if tree_commit is not None else existing.tree_commit,
                revisions=(*existing.revisions, rev_entry),
                approvals=dict(existing.approvals),
                objections=existing.objections,
                status=existing.status,
            )
    elif etype == "candidate.approved":
        cid = str(payload["candidate_id"])
        existing = items.get(cid)
        if existing is not None:
            approvals = {k: dict(v) for k, v in existing.approvals.items()}
            approvals[event.actor.id] = {
                "revision": int(payload["revision"]),
                "note": str(payload["note"]) if payload.get("note") is not None else None,
                "at_seq": event.seq,
                "actor_kind": event.actor.kind.value,
            }
            items[cid] = replace(existing, approvals=approvals)
    elif etype == "candidate.objected":
        cid = str(payload["candidate_id"])
        existing = items.get(cid)
        if existing is not None:
            objection = {
                "actor_id": event.actor.id,
                "actor_kind": event.actor.kind.value,
                "revision": int(payload["revision"]),
                "reason": str(payload["reason"]),
                "at_seq": event.seq,
            }
            items[cid] = replace(existing, objections=(*existing.objections, objection))
    elif etype == "run.terminated" and payload.get("selected_candidate_id") is not None:
        selected_id = str(payload["selected_candidate_id"])
        existing = items.get(selected_id)
        if existing is not None:
            items[selected_id] = replace(existing, status="selected")

    return CandidatesProjection(
        run_id=cands.run_id,
        at_seq=event.seq,
        candidates=items,
        selected_candidate_id=selected_id,
    )


def _fold_shared_state(shared: SharedStateProjection, event: Event) -> SharedStateProjection:
    posts = list(shared.posts)
    claims = dict(shared.claims)
    hypotheses = dict(shared.hypotheses)
    etype = event.type
    payload = event.payload
    cause_str = str(event.cause) if event.cause is not None else None
    phase_str = str(event.phase_id) if event.phase_id is not None else None

    if etype == "blackboard.posted":
        post_id = str(payload.get("post_id", f"post_{event.run_id}_{event.seq:06d}"))
        raw_tags = payload.get("tags", ())
        tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, (list, tuple)) else ()
        posts.append(
            BlackboardPostRecord(
                post_id=post_id,
                topic=str(payload.get("topic", "")),
                body=str(payload.get("body", "")),
                tags=tags,
                author_id=event.actor.id,
                author_kind=event.actor.kind.value,
                at_seq=event.seq,
                timestamp=event.timestamp,
                cause=cause_str,
                phase_id=phase_str,
            )
        )
    elif etype == "blackboard.claimed":
        item_id = str(payload["item_id"])
        claims[item_id] = BlackboardClaimRecord(
            item_id=item_id,
            claimer_id=event.actor.id,
            claimer_kind=event.actor.kind.value,
            note=str(payload["note"]) if payload.get("note") is not None else None,
            at_seq=event.seq,
            timestamp=event.timestamp,
            cause=cause_str,
        )
    elif etype == "hypothesis.added":
        hid = str(payload["hypothesis_id"])
        raw_ev = payload.get("evidence", ())
        evidence = tuple(str(e) for e in raw_ev) if isinstance(raw_ev, (list, tuple)) else ()
        entry: dict[str, Any] = {
            "action": "opened",
            "actor_id": event.actor.id,
            "actor_kind": event.actor.kind.value,
            "at_seq": event.seq,
            "timestamp": event.timestamp,
        }
        if cause_str is not None:
            entry["cause"] = cause_str
        hypotheses[hid] = HypothesisRecord(
            hypothesis_id=hid,
            statement=str(payload["statement"]),
            status="open",
            author_id=event.actor.id,
            author_kind=event.actor.kind.value,
            evidence=evidence,
            created_at_seq=event.seq,
            updated_at_seq=event.seq,
            history=(entry,),
        )
    elif etype == "hypothesis.dismissed":
        hid = str(payload["hypothesis_id"])
        existing = hypotheses.get(hid)
        if existing is not None:
            entry = {
                "action": "dismissed",
                "actor_id": event.actor.id,
                "actor_kind": event.actor.kind.value,
                "reason": str(payload["reason"]),
                "at_seq": event.seq,
                "timestamp": event.timestamp,
            }
            if cause_str is not None:
                entry["cause"] = cause_str
            hypotheses[hid] = replace(
                existing,
                status="dismissed",
                updated_at_seq=event.seq,
                history=(*existing.history, entry),
            )
    elif etype == "hypothesis.reopened":
        hid = str(payload["hypothesis_id"])
        existing = hypotheses.get(hid)
        if existing is not None:
            entry = {
                "action": "reopened",
                "actor_id": event.actor.id,
                "actor_kind": event.actor.kind.value,
                "reason": str(payload["reason"]),
                "at_seq": event.seq,
                "timestamp": event.timestamp,
            }
            if cause_str is not None:
                entry["cause"] = cause_str
            hypotheses[hid] = replace(
                existing,
                status="open",
                updated_at_seq=event.seq,
                history=(*existing.history, entry),
            )

    return SharedStateProjection(
        run_id=shared.run_id,
        at_seq=event.seq,
        posts=tuple(posts),
        claims=claims,
        hypotheses=hypotheses,
    )


def _fold_control(
    control: ControlProjection,
    event: Event,
    *,
    current_topology: str | None,
    current_interaction: str | None,
    current_decision: str | None,
) -> ControlProjection:
    objectives = list(control.objectives)
    approved_obj = control.approved_objective_revision
    configs = list(control.configs)
    approved_cfg = control.approved_config_revision
    control_policy = control.control_policy
    control_policy_config = dict(control.control_policy_config)
    phases = list(control.phases)
    decisions = list(control.decisions)
    escalations = list(control.escalations)
    final_report = dict(control.final_report) if control.final_report is not None else None
    rsi_advice = dict(control.rsi_advice) if control.rsi_advice is not None else None

    etype = event.type
    payload = event.payload

    if etype in {"objective.proposed", "objective.amended"}:
        rev = int(payload.get("revision", len(objectives) + 1))
        objectives.append(
            ObjectiveRevision(
                revision=rev,
                statement=str(payload["statement"]),
                constraints=tuple(str(c) for c in payload.get("constraints", ())),
                success_criteria=tuple(str(s) for s in payload.get("success_criteria", ())),
                termination_conditions=tuple(
                    str(t) for t in payload.get("termination_conditions", ())
                ),
                author_id=event.actor.id,
                author_kind=event.actor.kind.value,
                at_seq=event.seq,
                approved=False,
            )
        )
        if etype == "objective.amended":
            approved_obj = None
    elif etype == "objective.approved":
        target_rev = int(payload["revision"])
        approved_by = str(payload.get("approved_by", event.actor.id))
        approved_obj = target_rev
        objectives = [
            replace(o, approved=True, approved_by=approved_by, approved_at_seq=event.seq)
            if o.revision == target_rev
            else o
            for o in objectives
        ]
    elif etype in {"config.proposed", "config.amended"}:
        rev = int(payload.get("revision", len(configs) + 1))
        cfg_policy = (
            str(payload["control_policy"])
            if payload.get("control_policy") is not None
            else control_policy
        )
        configs.append(
            ConfigRevision(
                revision=rev,
                topology=str(payload["topology"]),
                interaction=str(payload["interaction"]),
                decision=str(payload["decision"]),
                agents=tuple(dict(a) for a in payload.get("agents", ())),
                control_policy=cfg_policy,
                evaluators=tuple(dict(e) for e in payload.get("evaluators", ())),
                topology_config=(
                    dict(payload["topology_config"])
                    if isinstance(payload.get("topology_config"), Mapping)
                    else {}
                ),
                interaction_config=(
                    dict(payload["interaction_config"])
                    if isinstance(payload.get("interaction_config"), Mapping)
                    else {}
                ),
                decision_config=(
                    dict(payload["decision_config"])
                    if isinstance(payload.get("decision_config"), Mapping)
                    else {}
                ),
                control_policy_config=(
                    dict(payload["control_policy_config"])
                    if isinstance(payload.get("control_policy_config"), Mapping)
                    else {}
                ),
                author_id=event.actor.id,
                author_kind=event.actor.kind.value,
                at_seq=event.seq,
                approved=False,
            )
        )
        if cfg_policy is not None:
            control_policy = cfg_policy
        if isinstance(payload.get("control_policy_config"), Mapping):
            control_policy_config = dict(payload["control_policy_config"])
        if etype == "config.amended":
            approved_cfg = None
    elif etype == "config.approved":
        target_rev = int(payload["revision"])
        approved_by = str(payload.get("approved_by", event.actor.id))
        approved_cfg = target_rev
        configs = [
            replace(c, approved=True, approved_by=approved_by, approved_at_seq=event.seq)
            if c.revision == target_rev
            else c
            for c in configs
        ]
    elif etype == "phase.started":
        # Close previous open phase if still open.
        if phases and phases[-1].ended_at_seq is None:
            phases[-1] = replace(
                phases[-1],
                ended_at_seq=event.seq,
                exit_reason=phases[-1].exit_reason or "transitioned",
            )
        pid = str(payload.get("phase_id") or event.phase_id or f"phase_{len(phases) + 1}")
        idx = int(payload.get("index", len(phases) + 1))
        phases.append(
            PhaseRecord(
                phase_id=pid,
                index=idx,
                topology=(
                    str(payload["topology"])
                    if payload.get("topology") is not None
                    else current_topology
                ),
                interaction=(
                    str(payload["interaction"])
                    if payload.get("interaction") is not None
                    else current_interaction
                ),
                decision=(
                    str(payload["decision"])
                    if payload.get("decision") is not None
                    else current_decision
                ),
                started_at_seq=event.seq,
                trigger=str(payload["trigger"]) if payload.get("trigger") is not None else None,
            )
        )
    elif etype in {"phase.ended", "phase.completed"}:
        pid = str(payload.get("phase_id") or event.phase_id or "")
        for idx_p in range(len(phases) - 1, -1, -1):
            if (not pid or phases[idx_p].phase_id == pid) and phases[idx_p].ended_at_seq is None:
                phases[idx_p] = replace(
                    phases[idx_p],
                    ended_at_seq=event.seq,
                    exit_reason=(
                        str(payload["reason"])
                        if payload.get("reason") is not None
                        else phases[idx_p].exit_reason
                    ),
                )
                break
    elif etype == "phase.exit_condition_met":
        if phases and phases[-1].ended_at_seq is None:
            phases[-1] = replace(
                phases[-1],
                exit_reason=str(payload.get("reason", "exit_condition_met")),
            )
    elif etype == "topology.reconfigured" and phases and phases[-1].ended_at_seq is None:
        phases[-1] = replace(phases[-1], topology=str(payload["graph"]))
    elif etype == "interaction.switched" and phases and phases[-1].ended_at_seq is None:
        phases[-1] = replace(phases[-1], interaction=str(payload["protocol"]))
    elif etype == "decision.switched" and phases and phases[-1].ended_at_seq is None:
        phases[-1] = replace(phases[-1], decision=str(payload["protocol"]))
    elif etype == "decision.completed":
        decisions.append(
            DecisionRecord(
                protocol=str(payload["protocol"]),
                accepted=bool(payload["accepted"]),
                selected_candidate_id=(
                    str(payload["selected_candidate_id"])
                    if payload.get("selected_candidate_id") is not None
                    else None
                ),
                preserved_candidate_ids=tuple(
                    str(c) for c in payload.get("preserved_candidate_ids", ())
                ),
                rationale=str(payload.get("rationale", "")),
                verified_by_eval_id=(
                    str(payload["verified_by_eval_id"])
                    if payload.get("verified_by_eval_id") is not None
                    else None
                ),
                at_seq=event.seq,
                phase_id=str(event.phase_id) if event.phase_id is not None else None,
            )
        )
    elif etype == "run.escalated":
        escalations.append(
            {
                "at_seq": event.seq,
                "actor": event.actor.to_dict(),
                "reason": str(payload["reason"]),
                "severity": str(payload.get("severity", "warning")),
                "options": list(payload.get("options", ())),
            }
        )
    elif etype == "rsi.advice.recorded":
        raw_adv = payload.get("advice")
        rsi_advice = copy.deepcopy(dict(raw_adv)) if isinstance(raw_adv, Mapping) else None
    elif etype == "run.report.written":
        raw_rep = payload.get("report")
        if isinstance(raw_rep, Mapping):
            final_report = copy.deepcopy(dict(raw_rep))
    elif etype == "run.terminated" and phases and phases[-1].ended_at_seq is None:
        phases[-1] = replace(
            phases[-1],
            ended_at_seq=event.seq,
            exit_reason=phases[-1].exit_reason or f"terminated:{payload['outcome']}",
        )

    return ControlProjection(
        run_id=control.run_id,
        at_seq=event.seq,
        objectives=tuple(objectives),
        approved_objective_revision=approved_obj,
        configs=tuple(configs),
        approved_config_revision=approved_cfg,
        control_policy=control_policy,
        control_policy_config=control_policy_config,
        phases=tuple(phases),
        decisions=tuple(decisions),
        escalations=tuple(escalations),
        final_report=final_report,
        rsi_advice=rsi_advice,
    )


def _fold_evaluation(evaluation: EvaluationProjection, event: Event) -> EvaluationProjection:
    evaluators = list(evaluation.evaluators)
    requests = {k: copy.deepcopy(dict(v)) for k, v in evaluation.requests.items()}
    results = {k: copy.deepcopy(dict(v)) for k, v in evaluation.results.items()}
    checkpoints = {k: copy.deepcopy(dict(v)) for k, v in evaluation.checkpoints.items()}
    pending_checkpoints = {
        k: copy.deepcopy(dict(v)) for k, v in evaluation.pending_checkpoints.items()
    }
    latest_eval_id = evaluation.latest_eval_id
    latest_checkpoint_id = evaluation.latest_checkpoint_id

    etype = event.type
    payload = event.payload

    if etype == "evaluation.configured":
        raw_evals = payload.get("evaluators", ())
        if isinstance(raw_evals, (list, tuple)):
            evaluators = [copy.deepcopy(dict(e)) for e in raw_evals if isinstance(e, Mapping)]
    elif etype == "config.approved":
        # Preserve configured evaluators if not explicitly overridden.
        pass
    elif etype == "evaluation.requested":
        eid = str(payload["eval_id"])
        req_entry: dict[str, Any] = {
            "eval_id": eid,
            "category": str(payload["category"]),
            "evaluator_id": str(payload["evaluator_id"]),
            "criteria_revision": int(payload.get("criteria_revision", 1)),
            "candidate_ids": list(payload.get("candidate_ids", ())),
            "candidate_revisions": dict(payload.get("candidate_revisions", {})),
            "candidate_authors": dict(payload.get("candidate_authors", {})),
            "requested_at_seq": event.seq,
            "status": "pending",
        }
        for opt_key in ("spec_digest", "binding_digest", "phase", "binding"):
            if payload.get(opt_key) is not None:
                req_entry[opt_key] = copy.deepcopy(payload[opt_key])
        requests[eid] = req_entry
    elif etype == "evaluation.completed":
        eid = str(payload["eval_id"])
        req = requests.get(eid)
        if req is not None:
            req["status"] = "completed"
            req["recorded_at_seq"] = event.seq
        rec: dict[str, Any] = {
            "eval_id": eid,
            "category": str(payload["category"]),
            "at_seq": int(payload.get("at_seq", event.seq)),
            "requested_at_seq": (
                int(req["requested_at_seq"])
                if req is not None and req.get("requested_at_seq") is not None
                else int(payload.get("at_seq", event.seq))
            ),
            "recorded_at_seq": event.seq,
            "status": "completed",
            "evaluator_id": (
                str(payload["evaluator_id"])
                if payload.get("evaluator_id") is not None
                else (str(req["evaluator_id"]) if req is not None else None)
            ),
            "evaluator_version": (
                str(payload["evaluator_version"])
                if payload.get("evaluator_version") is not None
                else None
            ),
            "criteria_revision": int(
                payload.get(
                    "criteria_revision",
                    req["criteria_revision"] if req is not None else 1,
                )
            ),
            "candidate_revisions": dict(
                payload.get(
                    "candidate_revisions",
                    req.get("candidate_revisions", {}) if req is not None else {},
                )
            ),
            "artifact": (
                copy.deepcopy(dict(payload["artifact"]))
                if isinstance(payload.get("artifact"), Mapping)
                else {}
            ),
            "process": (
                copy.deepcopy(dict(payload["process"]))
                if isinstance(payload.get("process"), Mapping)
                else {}
            ),
            "recommended_action": (
                str(payload["recommended_action"])
                if payload.get("recommended_action") is not None
                else None
            ),
            "stale": bool(payload.get("stale", False)),
        }
        if payload.get("spec_digest") is not None:
            rec["spec_digest"] = str(payload["spec_digest"])
        elif req is not None and req.get("spec_digest") is not None:
            rec["spec_digest"] = str(req["spec_digest"])
        if payload.get("binding_digest") is not None:
            rec["binding_digest"] = str(payload["binding_digest"])
        if isinstance(payload.get("protected_path_violations"), Mapping):
            rec["protected_path_violations"] = copy.deepcopy(
                dict(payload["protected_path_violations"])
            )
        results[eid] = rec
        latest_eval_id = eid
    elif etype in {"evaluation.failed", "evaluation.superseded"}:
        eid = str(payload["eval_id"])
        terminal_status = "failed" if etype == "evaluation.failed" else "superseded"
        req = requests.get(eid)
        if req is not None:
            req["status"] = terminal_status
            req["recorded_at_seq"] = event.seq
            if payload.get("reason") is not None:
                req["reason"] = str(payload["reason"])
            if payload.get("error") is not None:
                req["error"] = copy.deepcopy(payload["error"])
        else:
            requests[eid] = {
                "eval_id": eid,
                "category": str(payload.get("category", "artifact")),
                "evaluator_id": payload.get("evaluator_id"),
                "criteria_revision": int(payload.get("criteria_revision", 1)),
                "requested_at_seq": int(payload.get("at_seq", event.seq)),
                "recorded_at_seq": event.seq,
                "status": terminal_status,
                "reason": payload.get("reason"),
            }
    elif etype == "evaluation.checkpoint.requested":
        eid = str(payload["eval_id"])
        cp_req: dict[str, Any] = {
            "eval_id": eid,
            "purpose": "checkpoint",
            "evaluator_id": str(payload["evaluator_id"]),
            "criteria_revision": int(payload.get("criteria_revision", 1)),
            "through_seq": int(payload.get("through_seq", event.seq - 1)),
            "requested_at_seq": event.seq,
            "status": "pending",
            "candidate_ids": list(payload.get("candidate_ids", ())),
            "candidate_revisions": dict(payload.get("candidate_revisions", {})),
            "candidate_authors": dict(payload.get("candidate_authors", {})),
        }
        for opt_key in (
            "spec_digest",
            "binding_digest",
            "phase",
            "tree_id",
            "run_facts",
            "binding",
            "coalesce_key",
        ):
            if payload.get(opt_key) is not None:
                cp_req[opt_key] = copy.deepcopy(payload[opt_key])
        pending_checkpoints[eid] = cp_req
    elif etype == "evaluation.checkpoint.completed":
        eid = str(payload["eval_id"])
        pending_rec = pending_checkpoints.pop(eid, None)
        req_seq = int(
            payload.get(
                "requested_at_seq",
                pending_rec["requested_at_seq"] if pending_rec is not None else event.seq,
            )
        )
        cp_done: dict[str, Any] = {
            "eval_id": eid,
            "purpose": "checkpoint",
            "status": str(payload.get("status", "complete")),
            "at_seq": int(payload.get("at_seq", req_seq)),
            "requested_at_seq": req_seq,
            "recorded_at_seq": event.seq,
            "through_seq": int(
                payload.get(
                    "through_seq",
                    pending_rec["through_seq"] if pending_rec is not None else max(0, req_seq - 1),
                )
            ),
            "evaluator_id": (
                str(payload["evaluator_id"])
                if payload.get("evaluator_id") is not None
                else (str(pending_rec["evaluator_id"]) if pending_rec is not None else None)
            ),
            "evaluator_version": (
                str(payload["evaluator_version"])
                if payload.get("evaluator_version") is not None
                else None
            ),
            "criteria_revision": int(
                payload.get(
                    "criteria_revision",
                    pending_rec["criteria_revision"] if pending_rec is not None else 1,
                )
            ),
            "spec_digest": (
                str(payload["spec_digest"])
                if payload.get("spec_digest") is not None
                else (
                    str(pending_rec["spec_digest"])
                    if pending_rec is not None and pending_rec.get("spec_digest") is not None
                    else None
                )
            ),
            "binding_digest": (
                str(payload["binding_digest"])
                if payload.get("binding_digest") is not None
                else (
                    str(pending_rec["binding_digest"])
                    if pending_rec is not None and pending_rec.get("binding_digest") is not None
                    else None
                )
            ),
            "candidate_revisions": dict(
                payload.get(
                    "candidate_revisions",
                    pending_rec.get("candidate_revisions", {}) if pending_rec is not None else {},
                )
            ),
            "checkpoint": (
                copy.deepcopy(dict(payload["checkpoint"]))
                if isinstance(payload.get("checkpoint"), Mapping)
                else {}
            ),
        }
        if payload.get("error") is not None:
            cp_done["error"] = copy.deepcopy(payload["error"])
        if payload.get("telemetry") is not None:
            cp_done["telemetry"] = copy.deepcopy(payload["telemetry"])
        if pending_rec is not None and pending_rec.get("phase") is not None:
            cp_done["phase"] = str(pending_rec["phase"])
        checkpoints[eid] = cp_done

        # Monotonic ordering by requested_at_seq (never completion time).
        if latest_checkpoint_id is None:
            latest_checkpoint_id = eid
        else:
            prev_cp = checkpoints.get(latest_checkpoint_id)
            prev_seq = int(prev_cp.get("requested_at_seq", 0)) if prev_cp is not None else -1
            if (req_seq, eid) >= (prev_seq, latest_checkpoint_id):
                latest_checkpoint_id = eid
    elif etype == "run.terminated":
        # Cancel all pending checkpoints and pending decision evaluation requests.
        for req in requests.values():
            if req.get("status") == "pending":
                req["status"] = "cancelled"
                req["recorded_at_seq"] = event.seq
        for eid in list(pending_checkpoints.keys()):
            pend = pending_checkpoints.pop(eid)
            checkpoints[eid] = {
                "eval_id": eid,
                "purpose": "checkpoint",
                "status": "cancelled",
                "at_seq": int(pend.get("requested_at_seq", event.seq)),
                "requested_at_seq": int(pend.get("requested_at_seq", event.seq)),
                "recorded_at_seq": event.seq,
                "through_seq": int(pend.get("through_seq", max(0, event.seq - 1))),
                "evaluator_id": pend.get("evaluator_id"),
                "criteria_revision": int(pend.get("criteria_revision", 1)),
                "spec_digest": pend.get("spec_digest"),
                "binding_digest": pend.get("binding_digest"),
                "candidate_revisions": dict(pend.get("candidate_revisions", {})),
                "checkpoint": {},
            }
    elif etype == "internal.signal.recorded" and payload.get("primitive") == "evaluation.completed":
        raw_params = payload.get("params")
        if isinstance(raw_params, Mapping) and "eval_id" in raw_params:
            eid = str(raw_params["eval_id"])
            results[eid] = {
                "eval_id": eid,
                "category": str(raw_params.get("category", "artifact")),
                "at_seq": int(raw_params.get("at_seq", event.seq)),
                "recorded_at_seq": event.seq,
                "artifact": (
                    copy.deepcopy(dict(raw_params["artifact"]))
                    if isinstance(raw_params.get("artifact"), Mapping)
                    else {}
                ),
                "process": (
                    copy.deepcopy(dict(raw_params["process"]))
                    if isinstance(raw_params.get("process"), Mapping)
                    else {}
                ),
                "recommended_action": (
                    str(raw_params["recommended_action"])
                    if raw_params.get("recommended_action") is not None
                    else None
                ),
                "stale": False,
            }
            latest_eval_id = eid

    diagnostics = evaluation.diagnostics
    if etype == "diagnostic.raised":
        diagnostics = (
            *diagnostics,
            {
                "seq": event.seq,
                "diagnostic": str(payload["diagnostic"]),
                "kind": str(payload["kind"]),
                "severity": str(payload["severity"]),
                "subject": payload.get("subject"),
                "evidence": copy.deepcopy(dict(payload.get("evidence", {}))),
                "suggested_primitive": copy.deepcopy(payload.get("suggested_primitive")),
            },
        )
    return EvaluationProjection(
        run_id=evaluation.run_id,
        at_seq=event.seq,
        evaluators=tuple(evaluators),
        requests=requests,
        results=results,
        latest_eval_id=latest_eval_id,
        diagnostics=diagnostics,
        checkpoints=checkpoints,
        pending_checkpoints=pending_checkpoints,
        latest_checkpoint_id=latest_checkpoint_id,
    )


def _fold_health(health: HealthProjection, event: Event) -> HealthProjection:
    etype = event.type
    payload = event.payload
    if etype == "limit.detected":
        limits = {k: dict(v) for k, v in health.limits.items()}
        key = str(payload["pairing"])
        per_kind = limits.setdefault(key, {})
        kind = str(payload["limit_kind"])
        per_kind[kind] = int(per_kind.get(kind, 0)) + 1
        return replace(health, at_seq=event.seq, limits=limits)
    if etype == "agent.health.changed":
        agents = {k: dict(v) for k, v in health.agents.items()}
        aid = str(payload["agent_id"])
        prev = agents.get(aid, {})
        new_state = str(payload["new_state"])
        healthy = new_state == "healthy"
        agents[aid] = {
            "state": new_state,
            "previous_state": str(payload["previous_state"]),
            "reason": str(payload["reason"]),
            "detector": payload.get("detector"),
            "evidence": copy.deepcopy(dict(payload.get("evidence", {}) or {})),
            "alerts": 0 if healthy else int(prev.get("alerts", 0)) + 1,
            "at_seq": event.seq,
        }
        return replace(health, at_seq=event.seq, agents=agents)
    if etype not in {"health.check.requested", "health.checked"}:
        if health.at_seq == event.seq:
            return health
        return replace(health, at_seq=event.seq)

    requests = {k: dict(v) for k, v in health.requests.items()}
    results = {k: dict(v) for k, v in health.results.items()}
    latest = dict(health.latest_by_pairing)
    check_id = str(payload["check_id"])
    if etype == "health.check.requested":
        req = copy.deepcopy(dict(payload))
        req["at_seq"] = event.seq
        requests[check_id] = req
    else:
        rec = copy.deepcopy(dict(payload))
        rec["at_seq"] = event.seq
        results[check_id] = rec
        latest[
            pairing_key(
                str(payload["harness"]),
                str(payload["model"]),
                str(payload["working_dir"]) if payload.get("working_dir") is not None else None,
            )
        ] = check_id
    return HealthProjection(
        run_id=health.run_id,
        at_seq=event.seq,
        requests=requests,
        results=results,
        latest_by_pairing=latest,
        agents={k: dict(v) for k, v in health.agents.items()},
    )


_TREE_HEAD_EVENTS: frozenset[str] = frozenset(
    {"tree.created", "tree.branched", "tree.checked_out", "tree.committed", "tree.merged"}
)


def _fold_workspace(ws: WorkspaceProjection, event: Event) -> WorkspaceProjection:
    """Fold the run git forest (M7-T3): every head move is kept with its op, seq and commit."""
    etype = event.type
    payload = event.payload
    if not etype.startswith(("tree.", "workspace.")):
        return ws if ws.at_seq == event.seq else replace(ws, at_seq=event.seq)

    trees = {k: dict(v) for k, v in ws.trees.items()}
    ops = {k: dict(v) for k, v in ws.ops.items()}
    views = {k: dict(v) for k, v in ws.views.items()}
    promotions = {k: dict(v) for k, v in ws.promotions.items()}
    merges = [dict(m) for m in ws.merges]
    bundles = [dict(b) for b in ws.bundles]
    base_sha, backend, source, run_dir = ws.base_sha, ws.backend, ws.source, ws.run_dir
    op_id = str(payload["op_id"]) if payload.get("op_id") is not None else None

    def _finish(status: str, **extra: Any) -> None:
        if op_id is not None and op_id in ops:
            ops[op_id] = {**ops[op_id], "status": status, "recorded_at_seq": event.seq, **extra}

    def _move_head(tree_id: str, commit: str, op: str) -> None:
        tree = trees.get(tree_id)
        if tree is None:
            return
        history = [dict(h) for h in tree.get("history", ())]
        history.append({"seq": event.seq, "op": op, "op_id": op_id, "commit": commit})
        trees[tree_id] = {**tree, "head": commit, "history": history}

    if etype == "tree.operation.requested":
        ops[str(payload["op_id"])] = {
            "op": str(payload["op"]),
            "params": copy.deepcopy(dict(payload.get("params", {}))),
            "status": "requested",
            "requested_at_seq": event.seq,
            "actor": event.actor.to_dict(),
        }
    elif etype == "workspace.initialized":
        base_sha = str(payload["base_sha"])
        backend = str(payload["backend"])
        source = str(payload["source"])
        run_dir = str(payload["run_dir"])
        root = dict(payload["root"])
        trees[str(root["tree_id"])] = {
            **root,
            "created_at_seq": event.seq,
            "history": [{"seq": event.seq, "op": "init", "op_id": op_id, "commit": base_sha}],
        }
        _finish("done")
    elif etype in {"tree.created", "tree.branched"}:
        tree = dict(payload["tree"])
        tid = str(tree["tree_id"])
        trees[tid] = {
            **tree,
            "created_at_seq": event.seq,
            "history": [
                {
                    "seq": event.seq,
                    "op": "create" if etype == "tree.created" else "branch",
                    "op_id": op_id,
                    "commit": str(tree["head"]),
                }
            ],
        }
        _finish("done")
    elif etype in _TREE_HEAD_EVENTS:
        op = {"tree.checked_out": "checkout", "tree.committed": "commit"}.get(etype, "merge")
        _move_head(str(payload["tree_id"]), str(payload["commit"]), op)
        if etype == "tree.merged":
            merges.append({**copy.deepcopy(dict(payload)), "seq": event.seq})
        _finish("done")
    elif etype == "tree.merge_conflicted":
        merges.append({**copy.deepcopy(dict(payload)), "seq": event.seq, "status": "conflict"})
        _finish("conflict", conflicts=list(payload.get("conflicts", ())))
    elif etype == "tree.promoted":
        promotions[str(payload["target_ref"])] = {
            "tree_id": str(payload["tree_id"]),
            "commit": str(payload["commit"]),
            "ref": str(payload["ref"]),
            "seq": event.seq,
        }
        _finish("done")
    elif etype == "workspace.bundled":
        bundles.append(
            {
                "seq": event.seq,
                "path": str(payload["path"]),
                "heads": dict(payload.get("heads", {})),
                "refs": dict(payload.get("refs", {})),
            }
        )
        _finish("done")
    elif etype == "tree.operation.failed":
        _finish("failed", error=str(payload.get("error", "")))
    elif etype == "workspace.assigned":
        views[str(payload["agent_id"])] = {
            "tree_id": str(payload["tree_id"]),
            "path": str(payload["view_path"]),
            "commit": str(payload["commit"]),
            "rebind": str(payload.get("rebind", "none")),
            "assigned_at_seq": event.seq,
        }

    return WorkspaceProjection(
        run_id=ws.run_id,
        at_seq=event.seq,
        base_sha=base_sha,
        backend=backend,
        source=source,
        run_dir=run_dir,
        trees=trees,
        views=views,
        ops=ops,
        merges=tuple(merges),
        promotions=promotions,
        bundles=tuple(bundles),
    )


def apply_event_to_projections(state: RunProjectionSet, event: Event) -> RunProjectionSet:
    """Pure deterministic fold of one committed Event into a RunProjectionSet."""
    if event.run_id != state.run_id:
        msg = f"Cannot fold event for run '{event.run_id}' into projections for '{state.run_id}'"
        raise ValueError(msg)
    expected_seq = state.at_seq + 1
    if event.seq != expected_seq:
        raise SequenceConflictError(str(state.run_id), expected_seq, event.seq)

    new_run_state = _fold_run_state(state.run_state, event)
    new_topology = _fold_topology(state.topology, event)
    folded = RunProjectionSet(
        run_id=state.run_id,
        at_seq=event.seq,
        run_state=new_run_state,
        roster=_fold_roster(state.roster, event),
        topology=new_topology,
        budget=_fold_budget(state.budget, event),
        candidates=_fold_candidates(state.candidates, event),
        shared_state=_fold_shared_state(state.shared_state, event),
        control=_fold_control(
            state.control,
            event,
            current_topology=new_topology.graph,
            current_interaction=new_run_state.interaction_protocol,
            current_decision=new_run_state.decision_protocol,
        ),
        evaluation=_fold_evaluation(state.evaluation, event),
        health=_fold_health(state.health, event),
        workspace=_fold_workspace(state.workspace, event),
    )
    if event.type == "run.fork.seeded":
        folded = _apply_fork_seed(folded, event)
    return folded


def fold_events(
    run_id: RunId,
    events: Sequence[Event],
    *,
    initial: RunProjectionSet | None = None,
) -> RunProjectionSet:
    """Fold an ordered sequence of events starting from `initial` (or empty seq 0 state)."""
    current = initial if initial is not None else initial_projections(run_id)
    if current.run_id != run_id:
        msg = f"Initial projections run_id '{current.run_id}' does not match '{run_id}'"
        raise ValueError(msg)
    for ev in events:
        current = apply_event_to_projections(current, ev)
    return current


def load_projection_set(storage: StoragePort, run_id: RunId) -> RunProjectionSet | None:
    """Load all five persisted projections for `run_id`; return None if incomplete or skewed."""
    loaded: dict[str, Mapping[str, Any]] = {}
    for name in ALL_PROJECTION_NAMES:
        data = storage.load_projection(run_id, name)
        if data is None:
            return None
        loaded[name] = data
    try:
        return RunProjectionSet.from_projection_map(run_id, loaded)
    except (KeyError, ValueError):
        return None


def save_projection_set(storage: StoragePort, projections: RunProjectionSet) -> None:
    """Persist all five derived projections for `projections.run_id` into storage."""
    for name, data in projections.as_projection_map().items():
        storage.save_projection(projections.run_id, name, data)


__all__ = [
    "apply_event_to_projections",
    "fold_events",
    "initial_projections",
    "load_projection_set",
    "save_projection_set",
]
