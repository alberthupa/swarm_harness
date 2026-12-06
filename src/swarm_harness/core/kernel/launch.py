"""Command-bus handlers for agent launch resolution, descriptor recording, and post-commit spawn.

Implements M3-T4 (arch_summary.md §10.7, §13.1): resolves requested agent settings through
the registered HarnessDriverPort so the persisted run record captures exact resolved
model, effort, flags, argv, harness version, and capability descriptor — never just
the requested aliases.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain import (
    HarnessCapabilityDescriptor,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    PendingEffect,
    ResolvedLaunchSettings,
    SessionPort,
    SessionSpawnSpec,
)
from swarm_harness.core.kernel.bus import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
)


def _build_launch_request(ctx: CommandContext) -> HarnessLaunchRequest:
    params = ctx.envelope.params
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
        run_id=ctx.envelope.run_id,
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


def _serialize_spawn_spec(spec: SessionSpawnSpec) -> dict[str, Any]:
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
    """Post-commit EffectDispatcher that executes `session.spawn` effects via SessionPort."""

    def __init__(self, session_port: SessionPort) -> None:
        self._session_port = session_port
        self.spawned_sessions: dict[str, str] = {}

    def dispatch(self, effect: PendingEffect) -> None:
        if effect.kind != "session.spawn":
            return
        raw_spec = effect.payload.get("spawn_spec")
        if not isinstance(raw_spec, Mapping):
            msg = f"PendingEffect '{effect.effect_id}' missing 'spawn_spec' payload"
            raise HarnessDriverError(msg)
        raw_resolved = raw_spec.get("resolved_settings")
        raw_desc = raw_spec.get("capability_descriptor")
        spec = SessionSpawnSpec(
            run_id=effect.run_id,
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
        session_id = self._session_port.spawn(spec)
        self.spawned_sessions[effect.effect_id] = session_id


__all__ = [
    "SessionSpawnEffectDispatcher",
    "register_agent_launch_handlers",
]
