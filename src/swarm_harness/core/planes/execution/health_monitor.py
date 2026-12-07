"""Execution-plane HealthMonitor: preflight `health.check` with a verdict cache (M6-T2, ADR 0010).

Flow (mirrors the evaluation request/result split, §8.5 post-commit I/O):
1. `health.check` validates and commits `health.check.requested {check_id, ...}`.
2. Post-commit, the monitor resolves the harness's `HealthCheckerPort`, serves a cached verdict
   when the cache key is fresh, otherwise runs the checker (static checks + bounded probe).
3. It submits the internal `health.checked` primitive as service principal `health_monitor`;
   the verdict enters state only through that committed event.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CheckStatus,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    HealthCheckerPort,
    HealthCheckItem,
    HealthVerdict,
    PreflightReport,
    PreflightRequest,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
    classify_preflight,
    preflight_cache_key,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    internal_command_ids,
)

HEALTH_MONITOR_PRINCIPAL = "health_monitor"
DEFAULT_HEALTH_CACHE_TTL_SECONDS = 3600.0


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


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    verdict_params: Mapping[str, Any]
    expires_at: float


class HealthMonitor:
    """Owns `health.check` / `health.checked` / `health.status` and the preflight verdict cache."""

    def __init__(
        self,
        bus: CommandBus,
        *,
        checkers: Mapping[str, HealthCheckerPort] | None = None,
        scheduler: KernelScheduler | None = None,
        cache_ttl_seconds: float = DEFAULT_HEALTH_CACHE_TTL_SECONDS,
        auto_execute: bool = True,
    ) -> None:
        self._bus = bus
        self._checkers: dict[str, HealthCheckerPort] = dict(checkers) if checkers else {}
        self._cache_ttl = float(cache_ttl_seconds)
        self._auto_execute = auto_execute
        self._cache: dict[str, _CacheEntry] = {}
        self._service_actor = Actor(kind=ActorKind.SERVICE, id=HEALTH_MONITOR_PRINCIPAL)
        self._lock = threading.Lock()
        self._check_seq_by_run: dict[RunId, int] = {}
        self._cmd_seq_by_run: dict[RunId, int] = {}

        self._bus.register_handler("health.check", self._handle_check)
        self._bus.register_handler("health.checked", self._handle_checked)
        self._bus.register_handler("health.status", self._handle_status)

        if scheduler is not None:
            self._unsubscribe = scheduler.subscribe(
                self._on_event, event_types=("health.check.requested",)
            )
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    # --- public API ------------------------------------------------------------------------

    @property
    def checkers(self) -> Mapping[str, HealthCheckerPort]:
        return dict(self._checkers)

    def register_checker(self, checker: HealthCheckerPort) -> None:
        self._checkers[checker.harness_id] = checker

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def close(self) -> None:
        self._unsubscribe()

    # --- id helpers ------------------------------------------------------------------------

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _projections(self, ctx: CommandContext) -> RunProjectionSet:
        return (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )

    # --- handlers --------------------------------------------------------------------------

    def _handle_check(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        proj = self._projections(ctx)
        # Check ids derive from the committed request count so replays and restarts agree.
        existing = len(proj.health.requests)
        with self._lock:
            seq = max(self._check_seq_by_run.get(ctx.envelope.run_id, 0), existing) + 1
            self._check_seq_by_run[ctx.envelope.run_id] = seq
        check_id = f"hc_{ctx.envelope.run_id}_{seq:04d}"

        payload: dict[str, Any] = {
            "check_id": check_id,
            "harness": str(params["harness"]),
            "model": str(params["model"]),
        }
        for key in ("working_dir", "effort", "agent_id"):
            if params.get(key) is not None:
                payload[key] = str(params[key])
        if params.get("probe_timeout_seconds") is not None:
            timeout = int(params["probe_timeout_seconds"])
            if timeout <= 0:
                return _reject(
                    ctx,
                    reason=f"probe_timeout_seconds must be > 0, got {timeout}",
                    error_code="invalid_probe_timeout",
                )
            payload["probe_timeout_seconds"] = timeout
        if isinstance(params.get("options"), Mapping):
            payload["options"] = copy.deepcopy(dict(params["options"]))

        return HandlerOutput(
            events=(EmittedEvent(event_type="health.check.requested", payload=payload),),
            result={"check_id": check_id, "status": "requested"},
        )

    def _handle_checked(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        proj = self._projections(ctx)
        check_id = str(params["check_id"])
        request = proj.health.requests.get(check_id)
        if request is None:
            return _reject(
                ctx,
                reason=f"Unknown health check '{check_id}'",
                error_code="health_check_not_found",
            )
        if check_id in proj.health.results:
            return _reject(
                ctx,
                reason=f"Health check '{check_id}' already has a verdict",
                error_code="health_check_already_recorded",
            )
        payload: dict[str, Any] = {
            "check_id": check_id,
            "harness": str(request["harness"]),
            "model": str(request["model"]),
            "verdict": HealthVerdict(str(params["verdict"])).value,
            "items": [copy.deepcopy(dict(i)) for i in params["items"]],
            "cache_key": str(params["cache_key"]),
            "cached": bool(params["cached"]),
            "cost_usd": round(float(params.get("cost_usd", 0.0) or 0.0), 10),
        }
        for key in ("working_dir", "agent_id"):
            if request.get(key) is not None:
                payload[key] = str(request[key])
        if isinstance(params.get("probe"), Mapping):
            payload["probe"] = copy.deepcopy(dict(params["probe"]))
        payload["missing_capabilities"] = [str(c) for c in params.get("missing_capabilities", ())]
        if params.get("harness_version") is not None:
            payload["harness_version"] = str(params["harness_version"])
        return HandlerOutput(
            events=(EmittedEvent(event_type="health.checked", payload=payload),),
            result={"check_id": check_id, "verdict": payload["verdict"]},
        )

    def _handle_status(self, ctx: CommandContext) -> HandlerOutput:
        proj = self._projections(ctx)
        agent_id = ctx.envelope.params.get("agent_id")
        preflight = {
            key: copy.deepcopy(dict(proj.health.results[cid]))
            for key, cid in proj.health.latest_by_pairing.items()
            if cid in proj.health.results
        }
        agents = {k: copy.deepcopy(dict(v)) for k, v in proj.health.agents.items()}
        if agent_id is not None:
            aid = str(agent_id)
            preflight = {k: v for k, v in preflight.items() if v.get("agent_id") == aid}
            agents = {k: v for k, v in agents.items() if k == aid}
        pending = sorted(cid for cid in proj.health.requests if cid not in proj.health.results)
        return HandlerOutput(
            events=(),
            result={"preflight": preflight, "agents": agents, "pending_checks": pending},
        )

    # --- post-commit execution -------------------------------------------------------------

    def _run_checker(
        self, checker: HealthCheckerPort | None, request: PreflightRequest
    ) -> PreflightReport:
        if checker is None:
            return PreflightReport(
                items=(
                    HealthCheckItem(
                        name="no_health_checker",
                        status=CheckStatus.WARN,
                        detail=f"No health checker registered for harness '{request.harness}'",
                    ),
                ),
            )
        try:
            return checker.preflight(request)
        except Exception as exc:
            return PreflightReport(
                items=(
                    HealthCheckItem(
                        name="checker_error",
                        status=CheckStatus.FAIL,
                        detail=f"{type(exc).__name__}: {exc}",
                    ),
                ),
            )

    def pending_requests(self, run_id: RunId) -> list[Event]:
        """`health.check.requested` events with no recorded verdict (lost in a crash)."""
        done = {
            str(e.payload["check_id"])
            for e in self._bus.event_log.events(run_id)
            if e.type == "health.checked"
        }
        return [
            e
            for e in self._bus.event_log.events(run_id)
            if e.type == "health.check.requested" and str(e.payload["check_id"]) not in done
        ]

    def execute_request_event(self, event: Event) -> None:
        """Run (or serve from cache) the preflight for a committed `health.check.requested`."""
        payload = event.payload
        run_id = event.run_id
        raw_opts = payload.get("options")
        options = dict(raw_opts) if isinstance(raw_opts, Mapping) else {}
        timeout = payload.get("probe_timeout_seconds")
        request = PreflightRequest(
            run_id=run_id,
            check_id=str(payload["check_id"]),
            harness=str(payload["harness"]),
            model=str(payload["model"]),
            working_dir=str(payload["working_dir"]) if payload.get("working_dir") else None,
            effort=str(payload["effort"]) if payload.get("effort") is not None else None,
            options=options,
            probe_timeout_s=float(timeout) if timeout is not None else None,
        )
        checker = self._checkers.get(request.harness)
        try:
            identity = checker.cache_identity(request) if checker is not None else "no_checker"
        except Exception as exc:
            identity = f"identity_error:{type(exc).__name__}"
        cache_key = preflight_cache_key(
            harness=request.harness,
            identity=identity,
            model=request.model,
            effort=request.effort,
            options=options,
        )

        now = self._bus.clock.monotonic()
        with self._lock:
            entry = self._cache.get(cache_key)
            hit = entry is not None and entry.expires_at > now
        if hit and entry is not None:
            params = copy.deepcopy(dict(entry.verdict_params))
            params.update({"cached": True, "cost_usd": 0.0})
        else:
            report = self._run_checker(checker, request)
            verdict = classify_preflight(report)
            params = {
                "verdict": verdict.value,
                "items": [i.to_dict() for i in report.items],
                "missing_capabilities": list(report.missing_capabilities),
                "cache_key": cache_key,
                "cached": False,
                "cost_usd": float(report.probe.cost_usd) if report.probe is not None else 0.0,
            }
            if report.probe is not None:
                params["probe"] = report.probe.to_dict()
            if report.harness_version is not None:
                params["harness_version"] = report.harness_version
            # Checker errors / missing checkers are not cached: they say nothing durable.
            cacheable = checker is not None and not any(
                i.name == "checker_error" for i in report.items
            )
            if cacheable:
                with self._lock:
                    self._cache[cache_key] = _CacheEntry(
                        verdict_params=copy.deepcopy(params),
                        expires_at=now + self._cache_ttl,
                    )
        params["check_id"] = request.check_id

        env_id, cmd_id = self._next_cmd_ids(run_id, "hcres")
        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._service_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="health.checked",
                params=params,
                cause=event.event_id,
            )
        )

    def _on_event(self, event: Event) -> None:
        if not self._auto_execute or event.type != "health.check.requested":
            return
        self.execute_request_event(event)


__all__ = ["DEFAULT_HEALTH_CACHE_TTL_SECONDS", "HEALTH_MONITOR_PRINCIPAL", "HealthMonitor"]
