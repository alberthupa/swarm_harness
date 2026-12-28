"""Execution-plane AgentManager: lifecycle state machine & session orchestration (M4-T1, M4-T6)."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    SPAWNABLE_VERDICTS,
    Actor,
    ActorKind,
    AgentLifecycleState,
    AgentRecord,
    AgentSurface,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EventId,
    HarnessDriverError,
    HarnessDriverPort,
    HealthVerdict,
    InvalidAgentTransitionError,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
    SessionEvent,
    SessionEventKind,
    SessionPort,
    TrustReconciliationReport,
    pairing_key,
    parse_agent_state,
    session_state_to_agent_state,
    validate_agent_transition,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
    SessionSpawnEffectDispatcher,
    build_launch_request,
    internal_command_ids,
    serialize_spawn_spec,
)


def _reject(
    ctx: CommandContext,
    *,
    reason: str,
    error_code: str,
) -> HandlerOutput:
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


DEFAULT_NUDGE_PROMPT = (
    "Health check from the swarm supervisor: no progress has been observed from you recently. "
    "Re-read the shared state, then continue your task or report what blocks you."
)


def _continuation_effect(agent_id: str, text: str) -> PendingEffectSpec:
    """Post-spawn continuation prompt; resolves the *new* session at dispatch time."""
    return PendingEffectSpec(
        kind="session.send",
        target_id=agent_id,
        payload={"agent_id": agent_id, "text": text, "wait_until_idle": False, "force": False},
        supports_dedup=False,
    )


class AgentManager:
    """Manages agent lifecycle transitions and session-port dispatch strictly via CommandBus.

    Invariants (arch_summary.md §3.2, §10.1, §10.6):
    - Never mutates projections or event logs directly; all state changes flow through bus handlers.
    - Every session spawn, stop, send, and interrupt runs strictly post-commit via SessionPort.
    - Every HarnessDriverPort trust lease is acquired before spawn and torn down on stop/kill.
    """

    def __init__(
        self,
        bus: CommandBus,
        session_port: SessionPort,
        *,
        drivers: Mapping[str, HarnessDriverPort] | None = None,
        effect_dispatcher: SessionSpawnEffectDispatcher | None = None,
        attach_dispatcher: bool = True,
        require_preflight: bool = False,
        spawn_env_provider: Callable[[RunId, str], Mapping[str, str]] | None = None,
        on_session_spawned: Callable[[RunId, str, str], None] | None = None,
        surface_provider: Callable[[RunId, str, Mapping[str, Any]], AgentSurface | None]
        | None = None,
    ) -> None:
        self._bus = bus
        self._require_preflight = require_preflight
        self._session_port = session_port
        self._drivers: dict[str, HarnessDriverPort] = dict(drivers) if drivers is not None else {}
        self._surface_provider = surface_provider
        self._dispatcher = (
            effect_dispatcher
            if effect_dispatcher is not None
            else SessionSpawnEffectDispatcher(
                session_port,
                drivers=self._drivers,
                spawn_env_provider=spawn_env_provider,
                on_spawned=on_session_spawned,
            )
        )
        self._seq_lock = threading.Lock()
        self._seq_counter_by_run: dict[RunId, int] = {}

        if attach_dispatcher:
            self._bus.set_effect_dispatcher(self._dispatcher)

        self._register_handlers()

    @property
    def effect_dispatcher(self) -> SessionSpawnEffectDispatcher:
        return self._dispatcher

    @property
    def drivers(self) -> Mapping[str, HarnessDriverPort]:
        return dict(self._drivers)

    def register_driver(self, driver: HarnessDriverPort) -> None:
        """Register an additional HarnessDriverPort."""
        self._drivers[driver.harness_id] = driver

    def rebind_session(self, run_id: RunId, agent_id: str, session_id: str) -> None:
        """Re-attach a surviving labelled session to its agent (crash recovery, ADR 0013)."""
        self._dispatcher.rebind(run_id, agent_id, session_id)

    @property
    def session_port(self) -> SessionPort:
        return self._session_port

    def session_id_for(self, run_id: RunId, agent_id: str) -> str | None:
        """Return the current bound session_id for `(run_id, agent_id)` if known."""
        live_sid = self._dispatcher.session_id_for(run_id, agent_id)
        if live_sid is not None:
            return live_sid
        proj = self._bus.state_store.projections(run_id)
        rec = proj.roster.agents.get(agent_id)
        if rec is not None and rec.session_id is not None:
            return rec.session_id
        return None

    def get_agent(self, run_id: RunId, agent_id: str) -> AgentRecord | None:
        """Return the projected AgentRecord for `(run_id, agent_id)` if present."""
        return self._bus.state_store.projections(run_id).roster.agents.get(agent_id)

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> dict[str, TrustReconciliationReport]:
        """Invoke `reconcile_trust` on every registered HarnessDriverPort (M4-T6)."""
        reports: dict[str, TrustReconciliationReport] = {}
        for harness_id, driver in sorted(self._drivers.items()):
            reports[harness_id] = driver.reconcile_trust(active_run_ids=active_run_ids)
        return reports

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._seq_counter_by_run.get(run_id, 0) + 1
            self._seq_counter_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _resolve_session_owner(
        self,
        event: SessionEvent,
        *,
        explicit_agent_id: str | None = None,
    ) -> tuple[RunId | None, str | None]:
        run_id = event.run_id
        agent_id = explicit_agent_id
        if agent_id is None and isinstance(event.data.get("agent_id"), str):
            agent_id = str(event.data["agent_id"])
        if agent_id is None:
            raw_labels = event.data.get("labels")
            if isinstance(raw_labels, Mapping) and isinstance(raw_labels.get("swarm_agent"), str):
                agent_id = str(raw_labels["swarm_agent"])
        if run_id is None or agent_id is None:
            for (rid, aid), sid in self._dispatcher.sessions_by_agent.items():
                if sid == event.session_id:
                    run_id = run_id if run_id is not None else rid
                    agent_id = agent_id if agent_id is not None else aid
                    break
        if run_id is None or agent_id is None:
            try:
                status = self._session_port.status(event.session_id)
            except Exception:
                return run_id, agent_id
            run_id = run_id if run_id is not None else status.run_id
            agent_id = agent_id if agent_id is not None else status.agent_id
        return run_id, agent_id

    def ingest_session_event(
        self,
        event: SessionEvent,
        *,
        agent_id: str | None = None,
        cause: EventId | None = None,
    ) -> CommandReply | None:
        """Translate a SessionPort push event into an `observe_session` primitive on CommandBus.

        LIMIT events become `limit.detected` submitted by `limit_watcher` (ADR 0012 §1).
        """
        if event.kind is SessionEventKind.LIMIT and event.limit is not None:
            return self._ingest_limit(event, agent_id=agent_id, cause=cause)
        if event.kind not in {
            SessionEventKind.CREATED,
            SessionEventKind.STATUS,
            SessionEventKind.FINISHED,
            SessionEventKind.LOST,
            SessionEventKind.RESTARTED,
        }:
            return None
        if event.state is None:
            return None

        run_id, resolved_agent_id = self._resolve_session_owner(event, explicit_agent_id=agent_id)
        if run_id is None or resolved_agent_id is None:
            return None

        target_state = session_state_to_agent_state(event.state)
        summary_parts: list[str] = []
        if event.reason:
            summary_parts.append(event.reason)
        if event.blocked_kind:
            summary_parts.append(f"blocked:{event.blocked_kind}")
        if isinstance(event.data.get("message"), str) and event.data["message"]:
            summary_parts.append(str(event.data["message"]))
        if event.exit_code is not None:
            summary_parts.append(f"exit_code={event.exit_code}")

        params: dict[str, Any] = {
            "session_id": event.session_id,
            "agent_id": resolved_agent_id,
            "state": target_state.value,
        }
        if summary_parts:
            params["summary"] = "; ".join(summary_parts)

        env_id, cmd_id = self._next_cmd_ids(run_id, "obs")
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id="session_observer"),
                mode=PrimitiveMode.COMMAND,
                primitive="observe_session",
                params=params,
                cause=cause,
            )
        )

    def _ingest_limit(
        self,
        event: SessionEvent,
        *,
        agent_id: str | None,
        cause: EventId | None,
    ) -> CommandReply | None:
        run_id, resolved_agent_id = self._resolve_session_owner(event, explicit_agent_id=agent_id)
        if run_id is None or resolved_agent_id is None or event.limit is None:
            return None
        params: dict[str, Any] = {
            "agent_id": resolved_agent_id,
            "limit_kind": event.limit.value,
            "detail": event.reason or event.limit.value,
            "session_id": event.session_id,
        }
        if event.retry_after_s is not None:
            params["retry_after_seconds"] = float(event.retry_after_s)
        env_id, cmd_id = self._next_cmd_ids(run_id, "limit")
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id="limit_watcher"),
                mode=PrimitiveMode.COMMAND,
                primitive="limit.detected",
                params=params,
                cause=cause,
            )
        )

    def report_stall(
        self,
        run_id: RunId,
        agent_id: str,
        *,
        reason: str,
        previous_state: str = "healthy",
        cause: EventId | None = None,
    ) -> CommandReply:
        """Emit a stall health transition through `agent.health.changed` via CommandBus."""
        env_id, cmd_id = self._next_cmd_ids(run_id, "stall")
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=Actor(kind=ActorKind.SERVICE, id="health_monitor"),
                mode=PrimitiveMode.COMMAND,
                primitive="agent.health.changed",
                params={
                    "agent_id": agent_id,
                    "previous_state": previous_state,
                    "new_state": "stalled",
                    "reason": reason,
                },
                cause=cause,
            )
        )

    def _require_driver(self, harness: str) -> HarnessDriverPort:
        driver = self._drivers.get(harness)
        if driver is None:
            known = sorted(self._drivers.keys())
            msg = f"No HarnessDriverPort registered for harness '{harness}' (registered: {known})"
            raise HarnessDriverError(msg)
        return driver

    def _with_view_cwd(
        self, run_id: RunId, agent_id: str, params: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Resolve an agent's cwd: custom option -> assigned tree view -> run working_dir."""
        proj = self._bus.state_store.projections(run_id)
        view = proj.workspace.views.get(agent_id)
        raw_options = params.get("options")
        options = dict(raw_options) if isinstance(raw_options, Mapping) else {}
        explicit_cwd = options.get("cwd")
        if view is not None and (
            explicit_cwd is None or explicit_cwd == proj.run_state.working_dir
        ):
            options["cwd"] = str(view["path"])
            return {**params, "options": options}
        if explicit_cwd is not None:
            return params
        if proj.run_state.working_dir is not None:
            options["cwd"] = proj.run_state.working_dir
            return {**params, "options": options}
        return params

    def _build_spawn_events_and_effect(
        self,
        run_id: RunId,
        params: Mapping[str, Any],
        *,
        health_fields: Mapping[str, Any] | None = None,
    ) -> tuple[EmittedEvent, PendingEffectSpec, dict[str, Any]]:
        agent_id = str(params["agent_id"])
        harness = str(params["harness"])
        driver = self._require_driver(harness)
        params = self._with_view_cwd(run_id, agent_id, params)
        req = build_launch_request(run_id, params)
        if self._surface_provider is not None and req.surface is None:
            surface = self._surface_provider(run_id, agent_id, params)
            if surface is not None:
                req = dataclasses.replace(req, surface=surface)
        plan = driver.resolve_launch(req)

        resolved_dict = plan.resolved_settings.to_dict()
        descriptor_dict = plan.capability_descriptor.to_dict()
        fingerprint = plan.resolved_settings.pairing_fingerprint()

        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "harness": harness,
            "model": plan.resolved_settings.resolved_model,
            "effort": plan.resolved_settings.resolved_effort,
            "options": (
                dict(params.get("options", {}))
                if isinstance(params.get("options"), Mapping)
                else {}
            ),
            "status": AgentLifecycleState.STARTING.value,
            "resolved_settings": resolved_dict,
            "capability_descriptor": descriptor_dict,
            "pairing_fingerprint": fingerprint,
        }
        if params.get("role") is not None:
            payload["role"] = str(params["role"])
        if health_fields:
            payload.update(dict(health_fields))

        event = EmittedEvent(event_type="agent.spawned", payload=payload)
        effect = PendingEffectSpec(
            kind="session.spawn",
            target_id=agent_id,
            payload={"spawn_spec": serialize_spawn_spec(plan.spawn_spec)},
            supports_dedup=True,
        )
        result = {
            "agent_id": agent_id,
            "harness": harness,
            "status": AgentLifecycleState.STARTING.value,
            "resolved_settings": resolved_dict,
            "capability_descriptor": descriptor_dict,
            "pairing_fingerprint": fingerprint,
        }
        return event, effect, result

    def _register_handlers(self) -> None:
        self._bus.register_handler("agent.spawn", self._handle_agent_spawn)
        self._bus.register_handler("agent.kill", self._handle_agent_kill)
        self._bus.register_handler("agent.restart", self._handle_agent_restart)
        self._bus.register_handler("agents.expand", self._handle_agents_expand)
        self._bus.register_handler("agents.reduce", self._handle_agents_reduce)
        self._bus.register_handler("agent.send", self._handle_agent_send)
        self._bus.register_handler("agent.nudge", self._handle_agent_nudge)
        self._bus.register_handler("pairing.replace", self._handle_pairing_replace)
        self._bus.register_handler("observe_session", self._handle_observe_session)
        self._bus.register_handler("agent.health.changed", self._handle_agent_health_changed)

    def _projections_for(self, ctx: CommandContext) -> RunProjectionSet:
        return (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )

    def _roster_for(self, ctx: CommandContext) -> Mapping[str, AgentRecord]:
        return self._projections_for(ctx).roster.agents

    def _preflight_gate(
        self, ctx: CommandContext, params: Mapping[str, Any], *, require_verdict: bool = True
    ) -> tuple[HandlerOutput | None, dict[str, Any]]:
        """Defense-in-depth spawn gate on the run's preflight verdicts (ADR 0010 §6)."""
        options = params.get("options")
        cwd = (
            str(options["cwd"])
            if isinstance(options, Mapping) and options.get("cwd") is not None
            else None
        )
        harness = str(params["harness"])
        model = str(params["model"])
        record = self._projections_for(ctx).health.latest_for_pairing(
            pairing_key(harness, model, cwd)
        )
        if record is None:
            if self._require_preflight and require_verdict:
                return (
                    _reject(
                        ctx,
                        reason=(
                            f"No preflight verdict for pairing {harness}/{model} in "
                            f"'{cwd or ''}'; run health.check first"
                        ),
                        error_code="preflight_required",
                    ),
                    {},
                )
            return None, {}
        verdict = HealthVerdict(str(record["verdict"]))
        if verdict not in SPAWNABLE_VERDICTS:
            return (
                _reject(
                    ctx,
                    reason=(
                        f"Pairing {harness}/{model} is unhealthy "
                        f"(check '{record['check_id']}'); refusing to spawn"
                    ),
                    error_code="unhealthy_pairing",
                ),
                {},
            )
        return None, {"health_check_id": str(record["check_id"]), "health_verdict": verdict.value}

    def _handle_agent_spawn(self, ctx: CommandContext) -> HandlerOutput:
        agent_id = str(ctx.envelope.params["agent_id"])
        existing = self._roster_for(ctx).get(agent_id)
        if existing is not None:
            cur_state = parse_agent_state(existing.status)
            if cur_state in ACTIVE_AGENT_STATES:
                return _reject(
                    ctx,
                    reason=f"Agent '{agent_id}' is already active (state={cur_state.value})",
                    error_code="agent_already_active",
                )
            try:
                validate_agent_transition(agent_id, cur_state, AgentLifecycleState.STARTING)
            except InvalidAgentTransitionError as exc:
                return _reject(ctx, reason=str(exc), error_code="invalid_agent_transition")

        gate_reject, health_fields = self._preflight_gate(ctx, ctx.envelope.params)
        if gate_reject is not None:
            return gate_reject
        event, effect, result = self._build_spawn_events_and_effect(
            ctx.envelope.run_id,
            ctx.envelope.params,
            health_fields=health_fields,
        )
        return HandlerOutput(events=(event,), pending_effects=(effect,), result=result)

    def _handle_agent_kill(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        reason = str(params.get("reason", "killed"))
        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )

        cur_state = parse_agent_state(existing.status)
        if cur_state is AgentLifecycleState.EXITED:
            return _reject(
                ctx,
                reason=f"Agent '{agent_id}' has already exited",
                error_code="agent_already_exited",
            )

        session_id = self.session_id_for(ctx.envelope.run_id, agent_id)
        killed_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "reason": reason,
            "status": AgentLifecycleState.EXITED.value,
        }
        exited_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "reason": reason,
        }
        if session_id is not None:
            exited_payload["session_id"] = session_id

        stop_payload: dict[str, Any] = {"agent_id": agent_id, "remove": True}
        if session_id is not None:
            stop_payload["session_id"] = session_id

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="agent.killed", payload=killed_payload),
                EmittedEvent(event_type="agent.exited", payload=exited_payload),
            ),
            pending_effects=(
                PendingEffectSpec(
                    kind="session.stop",
                    target_id=agent_id,
                    payload=stop_payload,
                    supports_dedup=True,
                ),
            ),
            result={
                "agent_id": agent_id,
                "status": AgentLifecycleState.EXITED.value,
                "reason": reason,
            },
        )

    def _handle_agent_restart(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        reason = str(params.get("reason", "restarted"))
        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )
        delay = float(params.get("delay_seconds", 0) or 0)
        if delay < 0:
            return _reject(
                ctx, reason="delay_seconds must be >= 0", error_code="invalid_delay_seconds"
            )
        if delay > 0:
            # Backoff retry (ADR 0012 §2): record intent; LimitWatcher arms the timer and the
            # policy proposes the actual restart when it fires.
            return HandlerOutput(
                events=(
                    EmittedEvent(
                        event_type="agent.restart.scheduled",
                        payload={"agent_id": agent_id, "delay_seconds": delay, "reason": reason},
                    ),
                ),
                result={"agent_id": agent_id, "scheduled": True, "delay_seconds": delay},
            )
        continuation = (
            str(params["continuation"]) if params.get("continuation") is not None else None
        )
        event, effects = self.plan_respawn(
            ctx.envelope.run_id, existing, reason=reason, continuation=continuation
        )
        return HandlerOutput(
            events=(event,),
            pending_effects=effects,
            result={
                "agent_id": agent_id,
                "status": AgentLifecycleState.STARTING.value,
                "restarts": existing.restarts + 1,
            },
        )

    def plan_respawn(
        self,
        run_id: RunId,
        existing: AgentRecord,
        *,
        reason: str,
        continuation: str | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> tuple[EmittedEvent, tuple[PendingEffectSpec, ...]]:
        """Plan stop + spawn (+ continuation) for one agent, keeping its identity.

        Used by `agent.restart` and by the workspace manager's `respawn_with_handoff` cwd rebind
        (M7-T4): `options` overrides the launch options (e.g. the new cwd) and is recorded on
        `agent.restarted` so the roster keeps the cwd the session actually runs in.
        """
        agent_id = existing.agent_id
        driver = self._require_driver(existing.harness)
        new_options = dict(options) if options is not None else dict(existing.options)
        relaunch_params: dict[str, Any] = {
            "agent_id": agent_id,
            "harness": existing.harness,
            "model": existing.model,
            "effort": existing.effort,
            "options": new_options,
        }
        if continuation is not None:
            relaunch_params["continuation"] = continuation
        req = build_launch_request(run_id, relaunch_params)
        if self._surface_provider is not None and req.surface is None:
            surface = self._surface_provider(run_id, agent_id, relaunch_params)
            if surface is not None:
                req = dataclasses.replace(req, surface=surface)
        plan = driver.resolve_launch(req)

        old_session_id = self.session_id_for(run_id, agent_id)
        effects: list[PendingEffectSpec] = []
        if old_session_id is not None:
            effects.append(
                PendingEffectSpec(
                    kind="session.stop",
                    target_id=agent_id,
                    payload={
                        "agent_id": agent_id,
                        "session_id": old_session_id,
                        "remove": True,
                        "preserve_surface": True,
                    },
                    supports_dedup=True,
                )
            )
        effects.append(
            PendingEffectSpec(
                kind="session.spawn",
                target_id=agent_id,
                payload={"spawn_spec": serialize_spawn_spec(plan.spawn_spec)},
                supports_dedup=True,
            )
        )
        # Real harness surfaces already receive `continuation` as their initial launch task;
        # non-surface (e.g. fake) drivers receive it via post-spawn `session.send`.
        if continuation is not None and req.surface is None:
            effects.append(_continuation_effect(agent_id, continuation))
        restarted_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "reason": reason,
            "status": AgentLifecycleState.STARTING.value,
        }
        if continuation is not None:
            restarted_payload["continuation"] = continuation
        if options is not None:
            restarted_payload["options"] = new_options
        return (
            EmittedEvent(event_type="agent.restarted", payload=restarted_payload),
            tuple(effects),
        )

    def _handle_agents_expand(self, ctx: CommandContext) -> HandlerOutput:
        raw_agents = ctx.envelope.params["agents"]
        roster = self._roster_for(ctx)
        events: list[EmittedEvent] = []
        effects: list[PendingEffectSpec] = []
        spawned_ids: list[str] = []
        seen_ids: set[str] = set()

        for item in raw_agents:
            if not isinstance(item, Mapping):
                return _reject(
                    ctx,
                    reason="Each item in 'agents' must be an object",
                    error_code="invalid_agent_spec",
                )
            if not all(k in item for k in ("agent_id", "harness", "model")):
                return _reject(
                    ctx,
                    reason="Each agent spec requires 'agent_id', 'harness', and 'model'",
                    error_code="invalid_agent_spec",
                )
            aid = str(item["agent_id"])
            if aid in seen_ids or (
                aid in roster and parse_agent_state(roster[aid].status) in ACTIVE_AGENT_STATES
            ):
                return _reject(
                    ctx,
                    reason=f"Agent '{aid}' is duplicate or already active",
                    error_code="agent_already_active",
                )
            seen_ids.add(aid)
            gate_reject, health_fields = self._preflight_gate(ctx, item)
            if gate_reject is not None:
                return gate_reject
            ev, eff, _ = self._build_spawn_events_and_effect(
                ctx.envelope.run_id, item, health_fields=health_fields
            )
            events.append(ev)
            effects.append(eff)
            spawned_ids.append(aid)

        return HandlerOutput(
            events=tuple(events),
            pending_effects=tuple(effects),
            result={"spawned_agent_ids": spawned_ids},
        )

    def _handle_agents_reduce(self, ctx: CommandContext) -> HandlerOutput:
        agent_ids = [str(aid) for aid in ctx.envelope.params["agent_ids"]]
        reason = str(ctx.envelope.params.get("reason", "reduced"))
        roster = self._roster_for(ctx)

        events: list[EmittedEvent] = []
        effects: list[PendingEffectSpec] = []
        for aid in agent_ids:
            existing = roster.get(aid)
            if existing is None:
                return _reject(
                    ctx,
                    reason=f"Unknown agent '{aid}'",
                    error_code="agent_not_found",
                )
            session_id = self.session_id_for(ctx.envelope.run_id, aid)
            events.append(
                EmittedEvent(
                    event_type="agent.killed",
                    payload={
                        "agent_id": aid,
                        "reason": reason,
                        "status": AgentLifecycleState.EXITED.value,
                    },
                )
            )
            exited_payload: dict[str, Any] = {"agent_id": aid, "reason": reason}
            stop_payload: dict[str, Any] = {"agent_id": aid, "remove": True}
            if session_id is not None:
                exited_payload["session_id"] = session_id
                stop_payload["session_id"] = session_id
            events.append(EmittedEvent(event_type="agent.exited", payload=exited_payload))
            effects.append(
                PendingEffectSpec(
                    kind="session.stop",
                    target_id=aid,
                    payload=stop_payload,
                    supports_dedup=True,
                )
            )

        return HandlerOutput(
            events=tuple(events),
            pending_effects=tuple(effects),
            result={"reduced_agent_ids": agent_ids},
        )

    def _handle_agent_send(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        text = str(params["text"])
        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )
        cur_state = parse_agent_state(existing.status)
        if cur_state in {
            AgentLifecycleState.EXITED,
            AgentLifecycleState.FAILED,
            AgentLifecycleState.DONE,
        }:
            return _reject(
                ctx,
                reason=f"Cannot send to agent '{agent_id}' in terminal state '{cur_state.value}'",
                error_code="agent_not_running",
            )

        send_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "text": text,
            "wait_until_idle": False,
            "force": False,
        }
        live_sid = self.session_id_for(ctx.envelope.run_id, agent_id)
        if live_sid is not None:
            send_payload["session_id"] = live_sid

        return HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="agent.directive.sent",
                    payload={"agent_id": agent_id, "text": text},
                ),
            ),
            pending_effects=(
                PendingEffectSpec(
                    kind="session.send",
                    target_id=agent_id,
                    payload=send_payload,
                    supports_dedup=False,
                ),
            ),
            result={"agent_id": agent_id, "queued": True},
        )

    def _handle_agent_nudge(self, ctx: CommandContext) -> HandlerOutput:
        """Non-destructive progress nudge, optionally interrupting first (ADR 0011 §5)."""
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        interrupt = bool(params.get("interrupt", False))
        prompt = str(params.get("prompt") or DEFAULT_NUDGE_PROMPT)
        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(ctx, reason=f"Unknown agent '{agent_id}'", error_code="agent_not_found")
        cur_state = parse_agent_state(existing.status)
        if cur_state not in ACTIVE_AGENT_STATES:
            return _reject(
                ctx,
                reason=f"Cannot nudge agent '{agent_id}' in state '{cur_state.value}'",
                error_code="agent_not_running",
            )
        base: dict[str, Any] = {"agent_id": agent_id}
        live_sid = self.session_id_for(ctx.envelope.run_id, agent_id)
        if live_sid is not None:
            base["session_id"] = live_sid
        effects: list[PendingEffectSpec] = []
        if interrupt:
            effects.append(
                PendingEffectSpec(
                    kind="session.interrupt",
                    target_id=agent_id,
                    payload=dict(base),
                    supports_dedup=False,
                )
            )
        effects.append(
            PendingEffectSpec(
                kind="session.send",
                target_id=agent_id,
                payload={
                    **base,
                    "text": prompt,
                    # Never block the daemon's runtime_lock waiting for an active turn to finish;
                    # the session adapter queues turn-gated delivery asynchronously when working.
                    "wait_until_idle": False,
                    "force": interrupt,
                },
                supports_dedup=False,
            )
        )
        return HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="agent.nudged",
                    payload={"agent_id": agent_id, "prompt": prompt, "interrupt": interrupt},
                ),
            ),
            pending_effects=tuple(effects),
            result={"agent_id": agent_id, "nudged": True, "interrupt": interrupt},
        )

    def _handle_pairing_replace(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        harness = str(params["harness"])
        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )

        # Continuity (ADR 0012 §3): inherit worktree/options and effort unless overridden.
        launch_params: dict[str, Any] = dict(params)
        if not isinstance(params.get("options"), Mapping):
            launch_params["options"] = dict(existing.options)
        if params.get("effort") is None and existing.effort is not None:
            launch_params["effort"] = existing.effort
        launch_params.pop("continuation", None)
        launch_params.pop("reason", None)
        gate_reject, _ = self._preflight_gate(ctx, launch_params, require_verdict=False)
        if gate_reject is not None:
            return gate_reject
        continuation = (
            str(params["continuation"]) if params.get("continuation") is not None else None
        )

        driver = self._require_driver(harness)
        plan = driver.resolve_launch(build_launch_request(ctx.envelope.run_id, launch_params))

        resolved_dict = plan.resolved_settings.to_dict()
        descriptor_dict = plan.capability_descriptor.to_dict()
        fingerprint = plan.resolved_settings.pairing_fingerprint()

        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "harness": harness,
            "model": plan.resolved_settings.resolved_model,
            "reason": str(params.get("reason", "pairing_replaced")),
            "options": dict(launch_params["options"]),
            "resolved_settings": resolved_dict,
            "capability_descriptor": descriptor_dict,
            "pairing_fingerprint": fingerprint,
        }

        effects: list[PendingEffectSpec] = []
        old_session_id = self.session_id_for(ctx.envelope.run_id, agent_id)
        if old_session_id is not None:
            effects.append(
                PendingEffectSpec(
                    kind="session.stop",
                    target_id=agent_id,
                    payload={
                        "agent_id": agent_id,
                        "session_id": old_session_id,
                        "remove": True,
                        "preserve_surface": True,
                    },
                    supports_dedup=True,
                )
            )
        effects.append(
            PendingEffectSpec(
                kind="session.spawn",
                target_id=agent_id,
                payload={"spawn_spec": serialize_spawn_spec(plan.spawn_spec)},
                supports_dedup=True,
            )
        )
        if launch_params.get("effort") is not None:
            payload["effort"] = str(launch_params["effort"])
        if continuation is not None:
            payload["continuation"] = continuation
            effects.append(_continuation_effect(agent_id, continuation))

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="pairing.replaced", payload=payload),
                EmittedEvent(
                    event_type="agent.state.changed",
                    payload={
                        "agent_id": agent_id,
                        "previous_state": parse_agent_state(existing.status).value,
                        "state": AgentLifecycleState.STARTING.value,
                    },
                ),
            ),
            pending_effects=tuple(effects),
            result={
                "agent_id": agent_id,
                "harness": harness,
                "resolved_settings": resolved_dict,
                "capability_descriptor": descriptor_dict,
                "pairing_fingerprint": fingerprint,
            },
        )

    def _handle_observe_session(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        session_id = str(params["session_id"])
        raw_state = str(params["state"])
        summary = str(params["summary"]) if params.get("summary") is not None else None

        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )

        try:
            current_state = parse_agent_state(existing.status)
            target_state = validate_agent_transition(agent_id, current_state, raw_state)
        except (ValueError, InvalidAgentTransitionError) as exc:
            return _reject(
                ctx,
                reason=str(exc),
                error_code="invalid_agent_transition",
            )

        state_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "previous_state": current_state.value,
            "state": target_state.value,
            "session_id": session_id,
        }
        if summary is not None:
            state_payload["summary"] = summary

        emitted: list[EmittedEvent] = [
            EmittedEvent(event_type="agent.state.changed", payload=state_payload)
        ]

        if target_state is AgentLifecycleState.BLOCKED:
            blocked_payload: dict[str, Any] = {
                "agent_id": agent_id,
                "session_id": session_id,
            }
            if summary is not None:
                blocked_payload["reason"] = summary
            emitted.append(EmittedEvent(event_type="agent.blocked", payload=blocked_payload))
        elif target_state is AgentLifecycleState.EXITED:
            exited_payload: dict[str, Any] = {
                "agent_id": agent_id,
                "session_id": session_id,
            }
            if summary is not None:
                exited_payload["reason"] = summary
                if "exit_code=" in summary:
                    code_part = summary.split("exit_code=", 1)[1].split(";", 1)[0].strip()
                    if code_part.lstrip("-").isdigit():
                        exited_payload["exit_code"] = int(code_part)
            emitted.append(EmittedEvent(event_type="agent.exited", payload=exited_payload))
        elif target_state is AgentLifecycleState.LOST:
            lost_payload: dict[str, Any] = {"agent_id": agent_id, "session_id": session_id}
            if summary is not None:
                lost_payload["reason"] = summary
            emitted.append(EmittedEvent(event_type="agent.lost", payload=lost_payload))
        elif target_state is AgentLifecycleState.FAILED:
            failed_payload: dict[str, Any] = {"agent_id": agent_id, "session_id": session_id}
            if summary is not None:
                failed_payload["reason"] = summary
            emitted.append(EmittedEvent(event_type="agent.failed", payload=failed_payload))
        elif target_state is AgentLifecycleState.DONE:
            emitted.append(
                EmittedEvent(
                    event_type="agent.done",
                    payload={"agent_id": agent_id, "session_id": session_id},
                )
            )

        return HandlerOutput(
            events=tuple(emitted),
            result={
                "agent_id": agent_id,
                "previous_state": current_state.value,
                "state": target_state.value,
                "session_id": session_id,
            },
        )

    def _handle_agent_health_changed(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        previous_state = str(params["previous_state"])
        new_state = str(params["new_state"])
        reason = str(params["reason"])

        existing = self._roster_for(ctx).get(agent_id)
        if existing is None:
            return _reject(
                ctx,
                reason=f"Unknown agent '{agent_id}'",
                error_code="agent_not_found",
            )

        health_payload: dict[str, Any] = {
            "agent_id": agent_id,
            "previous_state": previous_state,
            "new_state": new_state,
            "reason": reason,
        }
        if params.get("detector") is not None:
            health_payload["detector"] = str(params["detector"])
        if isinstance(params.get("evidence"), Mapping):
            health_payload["evidence"] = dict(params["evidence"])
        emitted: list[EmittedEvent] = [
            EmittedEvent(event_type="agent.health.changed", payload=health_payload)
        ]
        if new_state == "stalled":
            emitted.append(
                EmittedEvent(
                    event_type="agent.stalled",
                    payload={
                        "agent_id": agent_id,
                        "reason": reason,
                        "previous_state": previous_state,
                    },
                )
            )

        return HandlerOutput(
            events=tuple(emitted),
            result={
                "agent_id": agent_id,
                "previous_state": previous_state,
                "new_state": new_state,
            },
        )


__all__ = ["AgentManager"]
