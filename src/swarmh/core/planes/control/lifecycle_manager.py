"""Control-plane LifecycleManager: pause, resume, status, budget, terminate & report (M5-T6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    TERMINAL_RUN_STATES,
    TRUTH_BASED_DECISION_PROTOCOLS,
    CommandStatus,
    Event,
    FinalRunReport,
    RunId,
    RunLifecycleState,
    RunProjectionSet,
    configured_deterministic_decision_binding,
    find_verified_independent_evaluation,
    parse_agent_state,
    parse_run_state,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    PendingEffectSpec,
)

FINAL_REPORT_BLOB_KEY = "final_report.json"
BUDGET_WALL_CLOCK_TIMER_KIND = "budget_wall_clock"
_BUDGET_WALL_CLOCK_TIMER_ID = "budget_wall_clock"
_WALL_CLOCK_ACTIVE_STATES: frozenset[RunLifecycleState] = frozenset(
    {
        RunLifecycleState.RUNNING,
        RunLifecycleState.EVALUATING,
        RunLifecycleState.DECIDING,
    }
)


@dataclass
class _WallClockTrack:
    """In-memory wall-clock budget accumulator (pauses cleanly across run.paused/run.resumed)."""

    started_at: float | None = None
    elapsed_before_pause_s: float = 0.0
    max_wall_seconds: int | None = None
    fired: bool = False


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


class LifecycleManager:
    """Owns run pause/resume/status/budget/escalation and clean termination with final report.

    Invariants (arch_summary.md §7, §9, §11.1):
    - Never mutates state outside `CommandBus`.
    - Enforces the arch §9 hard truth-based invariant: `run.terminate(outcome="accepted")`
      under `truth_wins` / `satisficing` is REJECTED unless an independent artifact evaluation
      for the selected candidate's current revision verified `constraints_satisfied == true`.
    - Clean shutdown stops all still-active sessions via post-commit `session.stop` effects,
      transitions active agents to `exited`, records `run.report.written`, and schedules
      `report.persist` to write `final_report.json` to the artifact store.
    """

    def __init__(
        self,
        bus: CommandBus,
        *,
        scheduler: KernelScheduler | None = None,
    ) -> None:
        self._bus = bus
        self._scheduler = scheduler
        self._wall_tracks: dict[RunId, _WallClockTrack] = {}
        self._unsubscribe: Callable[[], None] | None = None
        self._bus.register_handler("run.pause", self._handle_pause)
        self._bus.register_handler("run.resume", self._handle_resume)
        self._bus.register_handler("run.terminate", self._handle_terminate)
        # The recovery service's terminate (ADR 0013): same teardown, outcome fixed to aborted.
        self._bus.register_handler("run.abandon", self._handle_terminate)
        self._bus.register_handler("run.status", self._handle_status)
        self._bus.register_handler("budget.set", self._handle_budget_set)
        self._bus.register_handler("budget.show", self._handle_budget_show)
        self._bus.register_handler("escalate", self._handle_escalate)
        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(
                self._on_wall_clock_event,
                event_types=(
                    "phase.started",
                    "config.approved",
                    "budget.updated",
                    "run.paused",
                    "run.resumed",
                    "run.terminated",
                    "deadline.reached",
                ),
            )

    def close(self) -> None:
        """Detach scheduler subscription cleanly."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._wall_tracks.clear()

    def _on_wall_clock_event(self, event: Event) -> None:
        if self._scheduler is None:
            return
        run_id = event.run_id
        now = self._bus.clock.monotonic()
        etype = event.type

        if etype == "run.terminated":
            self._wall_tracks.pop(run_id, None)
            return

        if (
            etype == "deadline.reached"
            and event.payload.get("kind") == BUDGET_WALL_CLOCK_TIMER_KIND
        ):
            track = self._wall_tracks.get(run_id)
            if track is not None:
                track.fired = True
            return

        proj = self._bus.state_store.projections(run_id)
        status = parse_run_state(proj.run_state.status)
        if status in TERMINAL_RUN_STATES:
            self._wall_tracks.pop(run_id, None)
            return

        max_wall = proj.budget.max_wall_seconds
        track = self._wall_tracks.setdefault(run_id, _WallClockTrack())

        if status is RunLifecycleState.PAUSED:
            if track.started_at is not None:
                track.elapsed_before_pause_s += max(0.0, now - track.started_at)
                track.started_at = None
            track.max_wall_seconds = max_wall
            self._scheduler.cancel_timer(_BUDGET_WALL_CLOCK_TIMER_ID, run_id=run_id)
            return

        if max_wall is None or max_wall <= 0:
            track.max_wall_seconds = max_wall
            self._scheduler.cancel_timer(_BUDGET_WALL_CLOCK_TIMER_ID, run_id=run_id)
            return

        if status not in _WALL_CLOCK_ACTIVE_STATES:
            track.max_wall_seconds = max_wall
            return

        # Re-arm if operator raised max_wall_seconds after a previous deadline fired.
        if track.fired and (track.max_wall_seconds is None or max_wall > track.max_wall_seconds):
            track.fired = False
        track.max_wall_seconds = max_wall

        if track.started_at is None:
            track.started_at = now
        if track.fired:
            return

        elapsed = track.elapsed_before_pause_s + max(0.0, now - track.started_at)
        remaining = max(0.0, float(max_wall) - elapsed)
        self._scheduler.schedule_timer(
            run_id,
            timer_id=_BUDGET_WALL_CLOCK_TIMER_ID,
            kind=BUDGET_WALL_CLOCK_TIMER_KIND,
            delay_seconds=remaining,
        )

    def _projections(self, ctx: CommandContext) -> RunProjectionSet:
        return (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )

    def _now_iso(self) -> str:
        ts = self._bus.clock.now().astimezone(UTC).replace(microsecond=0).isoformat()
        return ts.replace("+00:00", "Z")

    def _handle_pause(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current = parse_run_state(proj.run_state.status)
        if current not in {
            RunLifecycleState.INTAKE,
            RunLifecycleState.AWAITING_APPROVAL,
            RunLifecycleState.RUNNING,
            RunLifecycleState.EVALUATING,
            RunLifecycleState.DECIDING,
        }:
            return _reject(
                ctx,
                reason=f"Cannot pause run in state '{current.value}'",
                error_code="invalid_run_state",
            )
        payload: dict[str, Any] = {}
        if ctx.envelope.params.get("reason") is not None:
            payload["reason"] = str(ctx.envelope.params["reason"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="run.paused", payload=payload),),
            result={"status": RunLifecycleState.PAUSED.value, **payload},
        )

    def _handle_resume(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current = parse_run_state(proj.run_state.status)
        if current is not RunLifecycleState.PAUSED:
            return _reject(
                ctx,
                reason=f"Cannot resume run in state '{current.value}' (must be paused)",
                error_code="invalid_run_state",
            )
        payload: dict[str, Any] = {}
        if ctx.envelope.params.get("reason") is not None:
            payload["reason"] = str(ctx.envelope.params["reason"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="run.resumed", payload=payload),),
            result={"status": RunLifecycleState.RUNNING.value, **payload},
        )

    def _handle_budget_set(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current = parse_run_state(proj.run_state.status)
        if current in TERMINAL_RUN_STATES or current is RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Cannot update budget for run in state '{current.value}'",
                error_code="invalid_run_state",
            )
        payload: dict[str, Any] = {}
        for key in ("max_tokens", "max_cost_usd", "max_wall_seconds", "max_turns"):
            if ctx.envelope.params.get(key) is not None:
                payload[key] = ctx.envelope.params[key]
        return HandlerOutput(
            events=(EmittedEvent(event_type="budget.updated", payload=payload),),
            result=dict(payload),
        )

    def _handle_budget_show(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        return HandlerOutput(events=(), result=proj.budget.to_dict())

    def _handle_escalate(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        current = parse_run_state(proj.run_state.status)
        if current in TERMINAL_RUN_STATES or current is RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Cannot escalate for run in state '{current.value}'",
                error_code="invalid_run_state",
            )
        params = ctx.envelope.params
        payload: dict[str, Any] = {
            "reason": str(params["reason"]),
            "severity": str(params.get("severity", "warning")),
        }
        if "options" in params:
            payload["options"] = [str(o) for o in params["options"]]
        return HandlerOutput(
            events=(EmittedEvent(event_type="run.escalated", payload=payload),),
            result=dict(payload),
        )

    def _handle_status(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        include_agents = bool(ctx.envelope.params.get("include_agents", True))
        latest_dec = proj.control.latest_decision
        result: dict[str, Any] = {
            "run_id": str(proj.run_id),
            "at_seq": proj.at_seq,
            "status": proj.run_state.status,
            "aim": proj.run_state.aim,
            "approval_mode": proj.run_state.approval_mode.value,
            "current_phase_id": (
                str(proj.run_state.current_phase_id)
                if proj.run_state.current_phase_id is not None
                else None
            ),
            "topology": proj.topology.graph,
            "interaction_protocol": proj.run_state.interaction_protocol,
            "decision_protocol": proj.run_state.decision_protocol,
            "control_policy": proj.control.control_policy,
            "control_mode": proj.control.control_policy or "manual (no control policy)",
            "approved_objective_revision": proj.control.approved_objective_revision,
            "approved_config_revision": proj.control.approved_config_revision,
            "phase_count": len(proj.control.phases),
            "blackboard_post_count": len(proj.shared_state.posts),
            "hypothesis_count": len(proj.shared_state.hypotheses),
            "candidate_count": len(proj.candidates.candidates),
            "evaluation_count": len(proj.evaluation.results),
            "pending_approval_count": len(proj.run_state.pending_approvals),
            "latest_decision": latest_dec.to_dict() if latest_dec is not None else None,
            "outcome": proj.run_state.outcome,
            "selected_candidate_id": proj.run_state.selected_candidate_id,
            "final_report": (
                dict(proj.control.final_report) if proj.control.final_report is not None else None
            ),
            "budget": proj.budget.to_dict(),
        }
        if include_agents:
            result["agents"] = {
                aid: {"status": rec.status, "health": rec.health, "model": rec.model}
                for aid, rec in sorted(proj.roster.agents.items())
            }
        return HandlerOutput(events=(), result=result)

    def _handle_terminate(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = self._projections(ctx)
        current = parse_run_state(proj.run_state.status)
        if current is RunLifecycleState.UNINITIALIZED:
            return _reject(
                ctx,
                reason=f"Cannot terminate uninitialized run '{run_id}'",
                error_code="run_not_created",
            )
        if current in TERMINAL_RUN_STATES:
            return _reject(
                ctx,
                reason=f"Run '{run_id}' is already terminated (outcome={proj.run_state.outcome})",
                error_code="run_already_terminated",
            )

        params = ctx.envelope.params
        abandoned = ctx.envelope.primitive == "run.abandon"
        outcome = "aborted" if abandoned else str(params["outcome"])
        reason = str(params["reason"]) if params.get("reason") is not None else None
        selected = (
            str(params["selected_candidate_id"])
            if params.get("selected_candidate_id") is not None
            else proj.run_state.selected_candidate_id
        )
        if selected is None and outcome == "accepted":
            latest_dec = proj.control.latest_decision
            if latest_dec is not None and latest_dec.accepted:
                selected = latest_dec.selected_candidate_id

        # Hard invariant (arch_summary.md §9): truth-based runs cannot unlock
        # run.terminate(accepted) without independent artifact evaluation where
        # constraints_satisfied == true.
        if (
            outcome == "accepted"
            and proj.run_state.decision_protocol in TRUTH_BASED_DECISION_PROTOCOLS
        ):
            if selected is None or selected not in proj.candidates.candidates:
                return _reject(
                    ctx,
                    reason=(
                        f"Truth-based run ('{proj.run_state.decision_protocol}') cannot "
                        "terminate with outcome='accepted' without a verified selected candidate"
                    ),
                    error_code="truth_invariant_violation",
                )
            cand = proj.candidates.candidates[selected]
            req_eval_id, req_spec_digest = configured_deterministic_decision_binding(
                proj.evaluation.evaluators
            )
            pub_id: str | None = None
            for rev_entry in reversed(cand.revisions):
                if int(rev_entry.get("revision", -1)) == cand.current_revision:
                    actor_info = rev_entry.get("actor")
                    if isinstance(actor_info, Mapping) and actor_info.get("id"):
                        pub_id = str(actor_info["id"])
                    break
            verified = find_verified_independent_evaluation(
                selected,
                candidate_author_id=cand.author_id,
                candidate_revision=cand.current_revision,
                evaluation_results=proj.evaluation.results,
                required_criteria_revision=proj.control.approved_objective_revision,
                evaluation_requests=proj.evaluation.requests,
                candidate_publisher_id=pub_id,
                required_spec_digest=req_spec_digest,
                required_evaluator_id=req_eval_id,
            )
            if verified is None:
                return _reject(
                    ctx,
                    reason=(
                        f"Truth-based run ('{proj.run_state.decision_protocol}') cannot unlock "
                        f"run.terminate(accepted) for '{selected}': no independent artifact "
                        "evaluation with constraints_satisfied == true"
                    ),
                    error_code="truth_invariant_violation",
                )

        # Clean shutdown: collect all still-active agents to stop.
        active_agents = [
            (aid, rec)
            for aid, rec in sorted(proj.roster.agents.items())
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        ]
        active_ids = [aid for aid, _ in active_agents]

        events: list[EmittedEvent] = []
        pending_effects: list[PendingEffectSpec] = []

        fin_payload: dict[str, Any] = {
            "outcome": outcome,
            "active_agents": active_ids,
        }
        if reason is not None:
            fin_payload["reason"] = reason
        events.append(EmittedEvent(event_type="run.finalizing", payload=fin_payload))

        for aid, rec in active_agents:
            exit_payload: dict[str, Any] = {
                "agent_id": aid,
                "reason": f"run_terminated:{outcome}",
            }
            if rec.session_id is not None:
                exit_payload["session_id"] = rec.session_id
            events.append(EmittedEvent(event_type="agent.exited", payload=exit_payload))
            pending_effects.append(
                PendingEffectSpec(
                    kind="session.stop",
                    target_id=aid,
                    payload={
                        "agent_id": aid,
                        "session_id": rec.session_id,
                        "remove": True,
                    },
                    supports_dedup=True,
                )
            )

        # Compute deterministic final sequence for the report (finalizing + exits + report + term).
        final_seq = proj.at_seq + len(events) + 2
        roster_summary = {
            aid: ("exited" if aid in active_ids else rec.status)
            for aid, rec in sorted(proj.roster.agents.items())
        }
        report = FinalRunReport(
            run_id=str(run_id),
            outcome=outcome,
            reason=reason,
            selected_candidate_id=selected,
            aim=proj.run_state.aim,
            objective_revision=proj.control.approved_objective_revision,
            config_revision=proj.control.approved_config_revision,
            phases=tuple(p.to_dict() for p in proj.control.phases),
            decisions=tuple(d.to_dict() for d in proj.control.decisions),
            evaluation_ids=tuple(sorted(proj.evaluation.results.keys())),
            budget_summary=proj.budget.to_dict(),
            roster_summary=roster_summary,
            unresolved_teardown=(),
            terminated_at=self._now_iso(),
            at_seq=final_seq,
        )
        report_dict = report.to_dict()

        events.append(
            EmittedEvent(
                event_type="run.report.written",
                payload={
                    "report": report_dict,
                    "report_blob_key": FINAL_REPORT_BLOB_KEY,
                },
            )
        )
        pending_effects.append(
            PendingEffectSpec(
                kind="report.persist",
                target_id=str(run_id),
                payload={
                    "blob_key": FINAL_REPORT_BLOB_KEY,
                    "report": report_dict,
                },
                supports_dedup=True,
            )
        )

        term_payload: dict[str, Any] = {
            "outcome": outcome,
            "report_blob_key": FINAL_REPORT_BLOB_KEY,
        }
        if reason is not None:
            term_payload["reason"] = reason
        if selected is not None:
            term_payload["selected_candidate_id"] = selected
        events.append(EmittedEvent(event_type="run.terminated", payload=term_payload))

        return HandlerOutput(
            events=tuple(events),
            pending_effects=tuple(pending_effects),
            result={
                "run_id": str(run_id),
                "outcome": outcome,
                "reason": reason,
                "selected_candidate_id": selected,
                "stopped_agents": active_ids,
                "report_blob_key": FINAL_REPORT_BLOB_KEY,
                "report": report_dict,
            },
        )


__all__ = ["BUDGET_WALL_CLOCK_TIMER_KIND", "FINAL_REPORT_BLOB_KEY", "LifecycleManager"]
