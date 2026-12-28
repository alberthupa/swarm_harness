"""Crash recovery of in-memory runtime state for active runs (M6-T5, ADR 0013, arch §8.5/§11.4).

Durable state (events, projections, pending effects) is already reconciled by `RestartReconciler`.
What a restarted daemon still lacks is everything held in memory: session bindings, plugin
activations and their bookkeeping, kernel timers, the preflight gate and per-run id counters.
`RunRecovery` restores those in two phases:

1. **Silent restore** (no commands): hydrate the run, rebind labelled sessions, re-activate the
   interaction / decision / control-policy plugins by warm-replaying their inputs with effects
   discarded, rebuild staleness tracking, re-arm interaction-clock / health-watch / limit-retry
   timers, rebuild an unfinished preflight gate.
2. **Commit and resume**: dispatch `run.recovered` (which bumps the run's recovery epoch so new
   internal command ids cannot collide with pre-crash ones), then resume pending jobs: sync
   session states, report lost sessions, execute unanswered health checks, re-run tree
   operations that were requested but never recorded (M7), continue the gate, and re-run a
   decision whose result was lost.

A run none of whose agents has a session left is over: recovery terminates it (`run.abandon`,
outcome `aborted`) instead of leaving it "running" forever or letting the recovery ladder
re-spawn its whole roster on every restart. A run that still has one live session, has no
roster yet, or waits for the human to approve its own `run.terminate` is left alone. This is a
policy of the daemon that owns real sessions (`abandon_orphaned`, which `swarmhd` turns on).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    Actor,
    ActorKind,
    CommandId,
    Envelope,
    EnvelopeId,
    PendingEffectStatus,
    PrimitiveMode,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionState,
    SessionStatus,
    StoragePort,
    parse_agent_state,
    session_state_to_agent_state,
)
from swarmh.core.kernel import (
    ApprovalGate,
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
)
from swarmh.core.planes.control import (
    ControlPolicyEngine,
    DecisionEngine,
    ObjectiveManager,
)
from swarmh.core.planes.evaluation import EvaluationGateway
from swarmh.core.planes.execution import (
    AgentManager,
    HealthMonitor,
    InteractionProtocolEngine,
    LimitWatcher,
    StalenessMonitor,
    WorkspaceManager,
)

RECOVERY_PRINCIPAL = "recovery_service"
LOST_AFTER_RESTART_REASON = "session not found after daemon restart"
ABANDONED_REASON = "no agent session survived the swarmhd restart"


@dataclass(frozen=True, slots=True)
class RunRecoveryReport:
    """What one run's recovery did (also recorded as the `run.recovered` event)."""

    run_id: RunId
    epoch: int
    rebound_sessions: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    lost_agents: tuple[str, ...] = ()
    orphan_sessions: tuple[str, ...] = ()
    rearmed_timers: tuple[str, ...] = ()
    restored_plugins: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    resumed: tuple[str, ...] = ()
    abandoned: bool = False


@dataclass
class _SessionPlan:
    rebound: dict[str, str] = field(default_factory=dict)
    lost: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    sync: list[SessionStatus] = field(default_factory=list)
    had_agents: bool = False


class RunRecovery:
    """Restores in-memory runtime for runs found active in durable storage on daemon boot."""

    def __init__(
        self,
        *,
        bus: CommandBus,
        scheduler: KernelScheduler,
        storage: StoragePort,
        agent_manager: AgentManager,
        interaction_engine: InteractionProtocolEngine,
        decision_engine: DecisionEngine,
        policy_engine: ControlPolicyEngine,
        objective_manager: ObjectiveManager,
        health_monitor: HealthMonitor,
        limit_watcher: LimitWatcher,
        staleness_monitor: StalenessMonitor | None,
        workspace_manager: WorkspaceManager | None = None,
        approval_gate: ApprovalGate | None = None,
        evaluation_gateway: EvaluationGateway | None = None,
        abandon_orphaned: bool = False,
    ) -> None:
        self._bus = bus
        self._scheduler = scheduler
        self._storage = storage
        self._agents = agent_manager
        self._interaction = interaction_engine
        self._decision = decision_engine
        self._policy = policy_engine
        self._objectives = objective_manager
        self._health = health_monitor
        self._limits = limit_watcher
        self._staleness = staleness_monitor
        self._approvals = approval_gate
        self._workspace = workspace_manager
        self._evaluation_gateway = evaluation_gateway
        self._abandon_orphaned = abandon_orphaned
        self._plans: dict[RunId, _SessionPlan] = {}
        bus.register_handler("run.recovered", self._handle_run_recovered)

    def _handle_run_recovered(self, ctx: CommandContext) -> HandlerOutput:
        epoch = self._bus.state_store.projections(ctx.envelope.run_id).run_state.recoveries + 1
        payload: dict[str, Any] = {"epoch": epoch, **dict(ctx.envelope.params)}
        return HandlerOutput(
            events=(EmittedEvent(event_type="run.recovered", payload=payload),),
            result={"epoch": epoch},
        )

    # --- phase 0: before pending effects are re-dispatched ---------------------------------

    def rebind_sessions(self, run_ids: Sequence[RunId]) -> None:
        """Hydrate runs and rebind surviving sessions by label (before effect reconciliation)."""
        for run_id in run_ids:
            self._bus.ensure_hydrated(run_id)
            self._plans[run_id] = self._plan_sessions(run_id)

    def _plan_sessions(self, run_id: RunId) -> _SessionPlan:
        plan = _SessionPlan()
        proj = self._bus.state_store.projections(run_id)
        plan.had_agents = bool(proj.roster.agents)
        by_agent: dict[str, SessionStatus] = {}
        for status in self._agents.session_port.list_sessions(run_id=run_id, include_finished=True):
            if status.agent_id is None:
                continue
            prev = by_agent.get(status.agent_id)
            # Prefer a live session over a finished one for the same agent.
            if prev is None or (prev.state.is_terminal() and not status.state.is_terminal()):
                by_agent[status.agent_id] = status
        active_agents = {
            aid
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        }
        for aid in sorted(active_agents):
            rec = proj.roster.agents[aid]
            found = by_agent.get(aid)
            if found is None:
                plan.lost.append(aid)
                continue
            if not found.state.is_terminal():
                self._agents.rebind_session(run_id, aid, found.session_id)
                plan.rebound[aid] = found.session_id
            if session_state_to_agent_state(found.state).value != rec.status:
                plan.sync.append(found)
        for aid, status in sorted(by_agent.items()):
            if aid not in active_agents and not status.state.is_terminal():
                plan.orphans.append(status.session_id)
        return plan

    # --- phases 1 + 2 ----------------------------------------------------------------------

    def recover(self, run_id: RunId) -> RunRecoveryReport:
        self._bus.ensure_hydrated(run_id)
        plan = self._plans.pop(run_id, None) or self._plan_sessions(run_id)

        # Phase 1: silent restore (no commands dispatched).
        restored: dict[str, Any] = {
            "interaction": self._interaction.restore(run_id),
            "control_policy": self._policy.restore(run_id),
        }
        decision_id, pending_decision = self._decision.restore(run_id)
        restored["decision"] = decision_id
        restored.update(self._objectives.restore(run_id))
        timers: list[str] = []
        if self._staleness is not None and self._staleness.restore(run_id):
            timers.append("health_watch")
        timers.extend(self._limits.restore(run_id))
        timers.extend(
            t.timer_id
            for t in self._scheduler.active_timers(run_id)
            if t.kind == "interaction_clock"
        )
        if self._approvals is not None:
            # Supervised auto-approve timers, for the time left since each proposal (M8-T5).
            timers.extend(self._approvals.rearm(run_id))

        # Phase 2: record recovery (bumps the id epoch), then resume pending work.
        epoch = self._bus.state_store.projections(run_id).run_state.recoveries + 1
        effects = {
            status.value: 0
            for status in (PendingEffectStatus.AMBIGUOUS, PendingEffectStatus.FAILED)
        }
        for eff in self._storage.load_pending_effects(
            run_id=run_id,
            statuses=(PendingEffectStatus.AMBIGUOUS, PendingEffectStatus.FAILED),
        ):
            effects[eff.status.value] += 1
        params: dict[str, Any] = {
            "rebound_sessions": dict(sorted(plan.rebound.items())),
            "lost_agents": list(plan.lost),
            "orphan_sessions": list(plan.orphans),
            "rearmed_timers": sorted(timers),
            "restored_plugins": restored,
            "pending_effects": effects,
        }
        token = f"{run_id}_recover_{epoch:04d}"
        reply = self._bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{token}"),
                command_id=CommandId(f"cmd_{token}"),
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id=RECOVERY_PRINCIPAL),
                mode=PrimitiveMode.COMMAND,
                primitive="run.recovered",
                params=params,
            )
        )
        cause = reply.events[0].event_id if reply.events else None

        resumed: list[str] = []
        for status in plan.sync:
            self._agents.ingest_session_event(
                SessionEvent(
                    seq=0,
                    session_id=status.session_id,
                    kind=SessionEventKind.STATUS,
                    run_id=run_id,
                    state=status.state,
                    exit_code=status.exit_code,
                    reason=status.reason,
                ),
                agent_id=status.agent_id,
                cause=cause,
            )
            resumed.append(f"session_state:{status.agent_id}")
        # Every session is gone: end the run here, before reporting the losses makes the
        # recovery ladder re-spawn the whole roster (an autonomous run would do so unasked).
        if self._abandon_if_orphaned(run_id, plan, epoch, cause):
            resumed.append("abandoned")
            return RunRecoveryReport(
                run_id=run_id,
                epoch=epoch,
                rebound_sessions=MappingProxyType(dict(plan.rebound)),
                lost_agents=tuple(plan.lost),
                orphan_sessions=tuple(plan.orphans),
                rearmed_timers=tuple(sorted(timers)),
                restored_plugins=MappingProxyType(restored),
                resumed=tuple(resumed),
                abandoned=True,
            )
        proj = self._bus.state_store.projections(run_id)
        if proj.run_state.status == "paused":
            return RunRecoveryReport(
                run_id=run_id,
                epoch=epoch,
                rebound_sessions=MappingProxyType(dict(plan.rebound)),
                lost_agents=tuple(plan.lost),
                orphan_sessions=tuple(plan.orphans),
                rearmed_timers=tuple(sorted(timers)),
                restored_plugins=MappingProxyType(restored),
                resumed=tuple(resumed),
            )
        for aid in plan.lost:
            rec = proj.roster.agents.get(aid)
            self._agents.ingest_session_event(
                SessionEvent(
                    seq=0,
                    session_id=(rec.session_id if rec is not None and rec.session_id else ""),
                    kind=SessionEventKind.LOST,
                    run_id=run_id,
                    state=SessionState.LOST,
                    reason=LOST_AFTER_RESTART_REASON,
                ),
                agent_id=aid,
                cause=cause,
            )
            resumed.append(f"session_lost:{aid}")
        for request in self._health.pending_requests(run_id):
            self._health.execute_request_event(request)
            resumed.append(f"health_check:{request.payload['check_id']}")
        if self._workspace is not None:
            # Tree ops committed as requested but never recorded (M7-T3): re-run idempotently.
            for op_id in self._workspace.resume_pending(run_id):
                resumed.append(f"tree_op:{op_id}")
        if self._approvals is not None:
            # Granted before the crash but never executed: run them now, at most once.
            approved = self._bus.state_store.projections(run_id).run_state.approved_approvals
            for command_id in sorted(approved):
                if self._bus.execute_approved(run_id, command_id, cause=cause) is not None:
                    resumed.append(f"approval:{command_id}")
        self._objectives.resume_preflight_gate(run_id)
        if pending_decision is not None:
            self._decision.resume_pending(pending_decision)
            resumed.append(f"decision:{pending_decision.event_id}")
        if self._evaluation_gateway is not None:
            for eval_id in self._evaluation_gateway.resume_pending(run_id):
                resumed.append(f"evaluation:{eval_id}")
        return RunRecoveryReport(
            run_id=run_id,
            epoch=epoch,
            rebound_sessions=MappingProxyType(dict(plan.rebound)),
            lost_agents=tuple(plan.lost),
            orphan_sessions=tuple(plan.orphans),
            rearmed_timers=tuple(sorted(timers)),
            restored_plugins=MappingProxyType(restored),
            resumed=tuple(resumed),
        )

    def _abandon_if_orphaned(
        self, run_id: RunId, plan: _SessionPlan, epoch: int, cause: Any
    ) -> bool:
        """Terminate a run no agent of which has a live session left (see module docstring)."""
        proj = self._bus.state_store.projections(run_id)
        state = proj.run_state
        if not self._abandon_orphaned or not plan.had_agents or plan.rebound:
            return False
        if state.status in {"terminated", "paused"}:
            return False
        # A session bound since the plan was made (a spawn the reconciler re-dispatched) is live.
        if any(
            self._agents.session_id_for(run_id, aid) is not None
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES and aid not in plan.lost
        ):
            return False
        if any(p.get("primitive") == "run.terminate" for p in state.pending_approvals.values()):
            return False
        token = f"{run_id}_abandon_{epoch:04d}"
        reply = self._bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{token}"),
                command_id=CommandId(f"cmd_{token}"),
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id=RECOVERY_PRINCIPAL),
                mode=PrimitiveMode.COMMAND,
                primitive="run.abandon",
                params={"reason": ABANDONED_REASON},
                cause=cause,
            )
        )
        return bool(reply.events) and any(e.type == "run.terminated" for e in reply.events)


__all__ = [
    "ABANDONED_REASON",
    "LOST_AFTER_RESTART_REASON",
    "RECOVERY_PRINCIPAL",
    "RunRecovery",
    "RunRecoveryReport",
]
