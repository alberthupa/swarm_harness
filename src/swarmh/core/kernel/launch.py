"""Command-bus handlers for agent launch resolution, descriptor recording, and post-commit spawn.

Implements M3-T4 (arch_summary.md §10.7, §13.1): resolves requested agent settings through
the registered HarnessDriverPort so the persisted run record captures exact resolved
model, effort, flags, argv, harness version, and capability descriptor — never just
the requested aliases.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from swarmh.core.domain import (
    EffectDispatcher,
    HarnessCapabilityDescriptor,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    PendingEffect,
    ResolvedLaunchSettings,
    RunId,
    SessionNotFoundError,
    SessionPort,
    SessionSpawnSpec,
    StoragePort,
    TrustLease,
)
from swarmh.core.kernel.bus import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
)


def build_launch_request(
    run_id: RunId,
    params: Mapping[str, Any],
) -> HarnessLaunchRequest:
    raw_options = params.get("options")
    options: dict[str, Any] = dict(raw_options) if isinstance(raw_options, Mapping) else {}

    raw_mcp = options.get("mcp_config")
    mcp_config = dict(raw_mcp) if isinstance(raw_mcp, Mapping) else {}
    raw_env = options.get("env")
    env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else {}
    raw_labels = options.get("labels")
    labels = (
        {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, Mapping) else {}
    )
    reserved_keys = {
        "cwd",
        "task_prompt",
        "system_prompt",
        "permission_profile",
        "mcp_config",
        "env",
        "labels",
        "name",
        "effort",
    }
    extra_options = {k: v for k, v in options.items() if k not in reserved_keys}

    effort_param = params.get("effort")
    if effort_param is None and options.get("effort") is not None:
        effort_param = options["effort"]

    return HarnessLaunchRequest(
        run_id=run_id,
        agent_id=str(params["agent_id"]),
        model=str(params["model"]) if params.get("model") is not None else None,
        effort=str(effort_param) if effort_param is not None else None,
        cwd=str(options["cwd"]) if options.get("cwd") is not None else None,
        task_prompt=(
            str(options["task_prompt"]) if options.get("task_prompt") is not None else None
        ),
        system_prompt=(
            str(options["system_prompt"]) if options.get("system_prompt") is not None else None
        ),
        permission_profile=str(options.get("permission_profile", "default")),
        mcp_config=mcp_config,
        extra_options=extra_options,
        env=env,
        labels=labels,
        name=str(options["name"]) if options.get("name") is not None else None,
    )


def _build_launch_request(ctx: CommandContext) -> HarnessLaunchRequest:
    return build_launch_request(ctx.envelope.run_id, ctx.envelope.params)


def serialize_spawn_spec(spec: SessionSpawnSpec) -> dict[str, Any]:
    return {
        "run_id": str(spec.run_id),
        "agent_id": spec.agent_id,
        "harness": spec.harness,
        "argv": list(spec.argv),
        "cwd": spec.cwd,
        "env": dict(spec.env),
        "name": spec.name,
        "labels": spec.effective_labels(),
        "no_parent": spec.no_parent,
        "outlive_parent": spec.outlive_parent,
        "no_notify": spec.no_notify,
        "resolved_settings": (
            spec.resolved_settings.to_dict() if spec.resolved_settings is not None else None
        ),
        "capability_descriptor": (
            spec.capability_descriptor.to_dict() if spec.capability_descriptor is not None else None
        ),
    }


def _serialize_spawn_spec(spec: SessionSpawnSpec) -> dict[str, Any]:
    return serialize_spawn_spec(spec)


def deserialize_spawn_spec(run_id: RunId, raw_spec: Mapping[str, Any]) -> SessionSpawnSpec:
    raw_resolved = raw_spec.get("resolved_settings")
    raw_desc = raw_spec.get("capability_descriptor")
    return SessionSpawnSpec(
        run_id=run_id,
        agent_id=str(raw_spec["agent_id"]),
        harness=str(raw_spec["harness"]),
        argv=tuple(str(a) for a in raw_spec["argv"]),
        cwd=str(raw_spec["cwd"]) if raw_spec.get("cwd") is not None else None,
        env={str(k): str(v) for k, v in dict(raw_spec.get("env", {})).items()},
        name=str(raw_spec["name"]) if raw_spec.get("name") is not None else None,
        labels={str(k): str(v) for k, v in dict(raw_spec.get("labels", {})).items()},
        no_parent=bool(raw_spec.get("no_parent", True)),
        outlive_parent=bool(raw_spec.get("outlive_parent", True)),
        no_notify=bool(raw_spec.get("no_notify", True)),
        resolved_settings=(
            ResolvedLaunchSettings.from_dict(raw_resolved)
            if isinstance(raw_resolved, Mapping)
            else None
        ),
        capability_descriptor=(
            HarnessCapabilityDescriptor.from_dict(raw_desc)
            if isinstance(raw_desc, Mapping)
            else None
        ),
    )


def register_agent_launch_handlers(
    bus: CommandBus,
    *,
    drivers: Mapping[str, HarnessDriverPort],
) -> None:
    """Register `agent.spawn` and `pairing.replace` handlers that record resolved settings."""
    driver_map = dict(drivers)

    def _require_driver(harness: str) -> HarnessDriverPort:
        driver = driver_map.get(harness)
        if driver is None:
            known = sorted(driver_map.keys())
            msg = f"No HarnessDriverPort registered for harness '{harness}' (registered: {known})"
            raise HarnessDriverError(msg)
        return driver

    def handle_agent_spawn(ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        harness = str(params["harness"])
        driver = _require_driver(harness)
        plan = driver.resolve_launch(_build_launch_request(ctx))

        resolved_dict = plan.resolved_settings.to_dict()
        descriptor_dict = plan.capability_descriptor.to_dict()
        fingerprint = plan.resolved_settings.pairing_fingerprint()

        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "harness": harness,
            "model": plan.resolved_settings.resolved_model,
            "effort": plan.resolved_settings.resolved_effort,
            "options": dict(params.get("options", {}))
            if isinstance(params.get("options"), Mapping)
            else {},
            "status": "starting",
            "resolved_settings": resolved_dict,
            "capability_descriptor": descriptor_dict,
            "pairing_fingerprint": fingerprint,
        }
        if params.get("role") is not None:
            payload["role"] = str(params["role"])

        return HandlerOutput(
            events=(EmittedEvent(event_type="agent.spawned", payload=payload),),
            pending_effects=(
                PendingEffectSpec(
                    kind="session.spawn",
                    target_id=agent_id,
                    payload={"spawn_spec": _serialize_spawn_spec(plan.spawn_spec)},
                    supports_dedup=True,
                ),
            ),
            result={
                "agent_id": agent_id,
                "harness": harness,
                "resolved_settings": resolved_dict,
                "capability_descriptor": descriptor_dict,
                "pairing_fingerprint": fingerprint,
            },
        )

    def handle_pairing_replace(ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        agent_id = str(params["agent_id"])
        harness = str(params["harness"])
        driver = _require_driver(harness)
        plan = driver.resolve_launch(_build_launch_request(ctx))

        resolved_dict = plan.resolved_settings.to_dict()
        descriptor_dict = plan.capability_descriptor.to_dict()
        fingerprint = plan.resolved_settings.pairing_fingerprint()

        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "harness": harness,
            "model": plan.resolved_settings.resolved_model,
            "reason": str(params.get("reason", "pairing_replaced")),
            "options": dict(params.get("options", {}))
            if isinstance(params.get("options"), Mapping)
            else {},
            "resolved_settings": resolved_dict,
            "capability_descriptor": descriptor_dict,
            "pairing_fingerprint": fingerprint,
        }

        return HandlerOutput(
            events=(EmittedEvent(event_type="pairing.replaced", payload=payload),),
            pending_effects=(
                PendingEffectSpec(
                    kind="session.spawn",
                    target_id=agent_id,
                    payload={"spawn_spec": _serialize_spawn_spec(plan.spawn_spec)},
                    supports_dedup=True,
                ),
            ),
            result={
                "agent_id": agent_id,
                "harness": harness,
                "resolved_settings": resolved_dict,
                "capability_descriptor": descriptor_dict,
                "pairing_fingerprint": fingerprint,
            },
        )

    bus.register_handler("agent.spawn", handle_agent_spawn)
    bus.register_handler("pairing.replace", handle_pairing_replace)


class SessionSpawnEffectDispatcher:
    """Post-commit EffectDispatcher executing session & trust-lease effects via ports."""

    def __init__(
        self,
        session_port: SessionPort,
        *,
        drivers: Mapping[str, HarnessDriverPort] | None = None,
        spawn_env_provider: Callable[[RunId, str], Mapping[str, str]] | None = None,
        on_spawned: Callable[[RunId, str, str], None] | None = None,
    ) -> None:
        self._session_port = session_port
        self._drivers: dict[str, HarnessDriverPort] = dict(drivers) if drivers is not None else {}
        self._spawn_env_provider = spawn_env_provider
        self._on_spawned = on_spawned
        self.spawned_sessions: dict[str, str] = {}
        self._sessions_by_agent: dict[tuple[RunId, str], str] = {}
        self._active_leases: dict[tuple[RunId, str], TrustLease] = {}

    @property
    def active_leases(self) -> Mapping[tuple[RunId, str], TrustLease]:
        return dict(self._active_leases)

    @property
    def sessions_by_agent(self) -> Mapping[tuple[RunId, str], str]:
        return dict(self._sessions_by_agent)

    def rebind(self, run_id: RunId, agent_id: str, session_id: str) -> None:
        """Bind a surviving session to its agent after a daemon restart (M6-T5)."""
        self._sessions_by_agent[(run_id, agent_id)] = session_id

    def session_id_for(self, run_id: RunId, agent_id: str) -> str | None:
        session_id = self._sessions_by_agent.get((run_id, agent_id))
        if session_id is not None:
            return session_id
        for status in self._session_port.list_sessions(run_id=run_id):
            if status.agent_id == agent_id:
                self._sessions_by_agent[(run_id, agent_id)] = status.session_id
                return status.session_id
        return None

    def _teardown_lease_for(self, run_id: RunId, agent_id: str) -> None:
        lease = self._active_leases.pop((run_id, agent_id), None)
        if lease is None:
            return
        driver = self._drivers.get(lease.harness)
        if driver is not None:
            driver.teardown_trust(lease)

    def dispatch(self, effect: PendingEffect) -> None:
        if effect.kind == "session.spawn":
            self._dispatch_spawn(effect)
        elif effect.kind == "session.stop":
            self._dispatch_stop(effect)
        elif effect.kind == "session.send":
            self._dispatch_send(effect)
        elif effect.kind == "session.interrupt":
            self._dispatch_interrupt(effect)

    def _dispatch_spawn(self, effect: PendingEffect) -> None:
        raw_spec = effect.payload.get("spawn_spec")
        if not isinstance(raw_spec, Mapping):
            msg = f"PendingEffect '{effect.effect_id}' missing 'spawn_spec' payload"
            raise HarnessDriverError(msg)
        spec = deserialize_spawn_spec(effect.run_id, raw_spec)
        if self._spawn_env_provider is not None:
            injected = dict(self._spawn_env_provider(effect.run_id, spec.agent_id))
            if injected:
                merged_env = {**injected, **dict(spec.env)}
                spec = dataclasses.replace(spec, env=merged_env)
        key = (effect.run_id, spec.agent_id)

        driver = self._drivers.get(spec.harness)
        new_lease: TrustLease | None = None
        if driver is not None and spec.cwd is not None:
            new_lease = driver.setup_trust(
                run_id=effect.run_id,
                agent_id=spec.agent_id,
                workspace_path=spec.cwd,
            )

        try:
            session_id = self._session_port.spawn(spec)
        except Exception:
            if new_lease is not None and driver is not None:
                driver.teardown_trust(new_lease)
            raise

        # Release any superseded lease for this agent only if harness or workspace changed;
        # restarting on the same harness/workspace reuses the freshly materialized surface dir.
        old_lease = self._active_leases.pop(key, None)
        if old_lease is not None and (
            old_lease.harness != spec.harness or old_lease.workspace_path != spec.cwd
        ):
            old_driver = self._drivers.get(old_lease.harness)
            if old_driver is not None:
                old_driver.teardown_trust(old_lease)
        if new_lease is not None:
            self._active_leases[key] = new_lease

        self.spawned_sessions[effect.effect_id] = session_id
        self._sessions_by_agent[key] = session_id
        if self._on_spawned is not None:
            self._on_spawned(effect.run_id, spec.agent_id, session_id)

    def _dispatch_stop(self, effect: PendingEffect) -> None:
        agent_id = str(effect.payload.get("agent_id", effect.target_id))
        key = (effect.run_id, agent_id)
        live_sid = self.session_id_for(effect.run_id, agent_id)
        payload_sid = (
            str(effect.payload["session_id"])
            if effect.payload.get("session_id") is not None
            else None
        )
        session_id = live_sid if live_sid is not None else payload_sid
        remove = bool(effect.payload.get("remove", True))
        preserve_surface = bool(effect.payload.get("preserve_surface", False))
        try:
            if session_id is not None:
                with contextlib.suppress(SessionNotFoundError):
                    self._session_port.stop(session_id, remove=remove)
        finally:
            self._sessions_by_agent.pop(key, None)
            if not preserve_surface:
                self._teardown_lease_for(effect.run_id, agent_id)

    def _dispatch_send(self, effect: PendingEffect) -> None:
        agent_id = str(effect.payload.get("agent_id", effect.target_id))
        session_id = (
            str(effect.payload["session_id"])
            if effect.payload.get("session_id") is not None
            else self.session_id_for(effect.run_id, agent_id)
        )
        if session_id is None:
            return
        text = str(effect.payload["text"])
        wait_until_idle = bool(effect.payload.get("wait_until_idle", False))
        force = bool(effect.payload.get("force", False))
        with contextlib.suppress(SessionNotFoundError):
            self._session_port.send(
                session_id,
                text,
                wait_until_idle=wait_until_idle,
                force=force,
            )

    def _dispatch_interrupt(self, effect: PendingEffect) -> None:
        agent_id = str(effect.payload.get("agent_id", effect.target_id))
        session_id = (
            str(effect.payload["session_id"])
            if effect.payload.get("session_id") is not None
            else self.session_id_for(effect.run_id, agent_id)
        )
        if session_id is None:
            return
        with contextlib.suppress(SessionNotFoundError):
            self._session_port.interrupt(session_id)


class ReportPersistEffectDispatcher:
    """Post-commit EffectDispatcher persisting FinalRunReport blobs via StoragePort (M5-T6)."""

    def __init__(self, storage: StoragePort | None) -> None:
        self._storage = storage
        self.written_reports: dict[RunId, str] = {}

    def dispatch(self, effect: PendingEffect) -> None:
        if effect.kind != "report.persist":
            return
        if self._storage is None:
            return
        blob_key = str(effect.payload.get("blob_key", "final_report.json"))
        report = effect.payload.get("report", {})
        encoded = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
        ref = self._storage.save_blob(effect.run_id, blob_key, encoded)
        self.written_reports[effect.run_id] = ref


class CompositeEffectDispatcher:
    """Composes multiple post-commit EffectDispatchers in deterministic order."""

    def __init__(self, dispatchers: Sequence[EffectDispatcher]) -> None:
        self._dispatchers: tuple[EffectDispatcher, ...] = tuple(dispatchers)

    def dispatch(self, effect: PendingEffect) -> None:
        for dispatcher in self._dispatchers:
            dispatcher.dispatch(effect)


__all__ = [
    "CompositeEffectDispatcher",
    "ReportPersistEffectDispatcher",
    "SessionSpawnEffectDispatcher",
    "build_launch_request",
    "deserialize_spawn_spec",
    "register_agent_launch_handlers",
    "serialize_spawn_spec",
]
