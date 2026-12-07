"""Execution-plane LimitWatcher: typed provider limits and backoff timers (M6-T4, ADR 0012).

- Handles internal `limit.detected` (service principal `limit_watcher`): enriches it with the
  agent's current pairing and the per-pairing occurrence count.
- Arms a `limit_retry` kernel timer for every `agent.restart.scheduled` (backoff retry) and
  cancels it when the agent is restarted, replaced, killed, or the run ends. When it fires, the
  control policy decides whether to restart (it sees `deadline.reached {kind: limit_retry}`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from swarm_harness.core.domain import CommandStatus, Event, LimitKind, pairing_key
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
)

LIMIT_RETRY_TIMER_KIND = "limit_retry"
LIMIT_WATCHER_PRINCIPAL = "limit_watcher"


def limit_retry_timer_id(agent_id: str) -> str:
    return f"{LIMIT_RETRY_TIMER_KIND}:{agent_id}"


class LimitWatcher:
    """Records classified limits and owns retry-backoff timers (arch §11.1.1)."""

    def __init__(self, bus: CommandBus, scheduler: KernelScheduler) -> None:
        self._bus = bus
        self._scheduler = scheduler
        bus.register_handler("limit.detected", self._handle_limit_detected)
        self._unsubscribe: Callable[[], None] = scheduler.subscribe(
            self._on_event,
            event_types=(
                "agent.restart.scheduled",
                "agent.restarted",
                "pairing.replaced",
                "agent.killed",
                "run.terminated",
            ),
        )

    def close(self) -> None:
        self._unsubscribe()

    def _handle_limit_detected(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        kind = LimitKind(str(params["limit_kind"]))
        proj = self._bus.state_store.projections(ctx.envelope.run_id)
        record = proj.roster.agents.get(agent_id)
        if record is None:
            return HandlerOutput(
                events=(
                    EmittedEvent(
                        event_type="primitive.rejected",
                        payload={
                            "command_id": str(ctx.envelope.command_id),
                            "envelope_id": str(ctx.envelope.envelope_id),
                            "primitive": ctx.envelope.primitive,
                            "reason": f"Unknown agent '{agent_id}'",
                            "error_code": "agent_not_found",
                        },
                    ),
                ),
                status=CommandStatus.REJECTED,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )
        cwd = record.options.get("cwd")
        key = pairing_key(record.harness, record.model, str(cwd) if cwd is not None else None)
        occurrence = int(proj.health.limits.get(key, {}).get(kind.value, 0)) + 1
        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "limit_kind": kind.value,
            "detail": str(params["detail"]),
            "harness": record.harness,
            "model": record.model,
            "pairing": key,
            "occurrence": occurrence,
        }
        if params.get("retry_after_seconds") is not None:
            payload["retry_after_seconds"] = float(params["retry_after_seconds"])
        if params.get("session_id") is not None:
            payload["session_id"] = str(params["session_id"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="limit.detected", payload=payload),),
            result={"agent_id": agent_id, "limit_kind": kind.value, "occurrence": occurrence},
        )

    def _on_event(self, event: Event) -> None:
        run_id = event.run_id
        if event.type == "run.terminated":
            for timer in self._scheduler.active_timers(run_id):
                if timer.kind == LIMIT_RETRY_TIMER_KIND:
                    self._scheduler.cancel_timer(timer.timer_id, run_id=run_id)
            return
        agent_id = str(event.payload.get("agent_id", ""))
        if not agent_id:
            return
        timer_id = limit_retry_timer_id(agent_id)
        if event.type == "agent.restart.scheduled":
            self._scheduler.schedule_timer(
                run_id,
                timer_id=timer_id,
                kind=LIMIT_RETRY_TIMER_KIND,
                delay_seconds=float(event.payload["delay_seconds"]),
                target_id=agent_id,
            )
            return
        self._scheduler.cancel_timer(timer_id, run_id=run_id)


__all__ = [
    "LIMIT_RETRY_TIMER_KIND",
    "LIMIT_WATCHER_PRINCIPAL",
    "LimitWatcher",
    "limit_retry_timer_id",
]
