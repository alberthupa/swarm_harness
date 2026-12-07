"""Approval gates: supervised auto-approve timers and crash resume (M8-T5, ADR 0016).

The command bus owns approval correctness: `approval.grant` / `approval.deny` only act on a
pending command, and a granted command is executed (re-authorized, as its original actor) right
after the grant commits. What the bus cannot do alone is *time*: in `supervised` mode a run may
set `auto_approve_after_seconds`, after which a still-pending primitive is granted
automatically unless the user denied (vetoed) it first. `ApprovalGate` arms one kernel timer per
pending primitive, cancels it on grant/deny, and on timer expiry dispatches the internal
`approval.expire` primitive as the `approval_gate` service principal.

After a daemon restart `resume(run_id)` re-arms timers for the remaining time (measured from
the pending event's timestamp) and executes approvals that were granted but never executed.
"""

from __future__ import annotations

import threading
from datetime import datetime

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    ApprovalMode,
    Envelope,
    Event,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel.bus import CommandBus
from swarm_harness.core.kernel.ids import internal_command_ids
from swarm_harness.core.kernel.scheduler import KernelScheduler

APPROVAL_GATE_PRINCIPAL = "approval_gate"
APPROVAL_TIMEOUT_KIND = "approval_timeout"

_WATCHED_EVENTS: frozenset[str] = frozenset(
    {
        "primitive.pending_approval",
        "approval.granted",
        "approval.denied",
        "approval.configured",
        "deadline.reached",
    }
)


def approval_timer_id(command_id: str) -> str:
    return f"approval:{command_id}"


def _parse_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


class ApprovalGate:
    """Arms supervised auto-approve timers and resumes granted approvals after a restart."""

    def __init__(self, bus: CommandBus, scheduler: KernelScheduler) -> None:
        self._bus = bus
        self._scheduler = scheduler
        self._actor = Actor(kind=ActorKind.SERVICE, id=APPROVAL_GATE_PRINCIPAL)
        self._seq_lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}
        self._unsubscribe = scheduler.subscribe(self._on_event, event_types=_WATCHED_EVENTS)

    def close(self) -> None:
        self._unsubscribe()

    def _on_event(self, event: Event) -> None:
        etype = event.type
        if etype == "primitive.pending_approval":
            self._arm(event.run_id, str(event.payload["command_id"]))
        elif etype in {"approval.granted", "approval.denied"}:
            self._scheduler.cancel_timer(
                approval_timer_id(str(event.payload["command_id"])), run_id=event.run_id
            )
        elif etype == "approval.configured":
            self.rearm(event.run_id)
        elif etype == "deadline.reached" and event.payload.get("kind") == APPROVAL_TIMEOUT_KIND:
            target = event.payload.get("target_id")
            if target is not None:
                self._expire(event, str(target))

    def _arm(self, run_id: RunId, command_id: str) -> bool:
        """Arm (or re-arm) the auto-approve timer for one pending command, if configured."""
        rs = self._bus.state_store.projections(run_id).run_state
        record = rs.pending_approvals.get(command_id)
        timer_id = approval_timer_id(command_id)
        if (
            record is None
            or rs.approval_mode is not ApprovalMode.SUPERVISED
            or rs.auto_approve_after_seconds is None
        ):
            self._scheduler.cancel_timer(timer_id, run_id=run_id)
            return False
        elapsed = 0.0
        pending_at = _parse_ts(record.get("pending_at"))
        if pending_at is not None:
            elapsed = max(0.0, (self._bus.clock.now() - pending_at).total_seconds())
        delay = max(0.0, rs.auto_approve_after_seconds - elapsed)
        self._scheduler.schedule_timer(
            run_id,
            timer_id=timer_id,
            kind=APPROVAL_TIMEOUT_KIND,
            delay_seconds=delay,
            target_id=command_id,
        )
        return True

    def rearm(self, run_id: RunId) -> list[str]:
        """Re-arm timers for every pending approval of the run (settings changed or restart)."""
        pending = self._bus.state_store.projections(run_id).run_state.pending_approvals
        return [approval_timer_id(cmd) for cmd in sorted(pending) if self._arm(run_id, cmd)]

    def _expire(self, cause: Event, command_id: str) -> None:
        run_id = cause.run_id
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        env_id, cmd_id = internal_command_ids(self._bus, run_id, "apprexp", seq)
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._actor,
                mode=PrimitiveMode.COMMAND,
                primitive="approval.expire",
                params={"command_id": command_id},
                cause=cause.event_id,
                idempotency_key=f"approval-expire-{command_id}",
            )
        )

    def resume(self, run_id: RunId) -> tuple[list[str], list[str]]:
        """Restart hook: re-arm pending timers; execute granted-but-unexecuted approvals.

        Returns `(rearmed_timer_ids, executed_command_ids)`.
        """
        self._bus.ensure_hydrated(run_id)
        timers = self.rearm(run_id)
        executed: list[str] = []
        approved = self._bus.state_store.projections(run_id).run_state.approved_approvals
        for command_id in sorted(approved):
            if self._bus.execute_approved(run_id, command_id) is not None:
                executed.append(command_id)
        return timers, executed


__all__ = [
    "APPROVAL_GATE_PRINCIPAL",
    "APPROVAL_TIMEOUT_KIND",
    "ApprovalGate",
    "approval_timer_id",
]
