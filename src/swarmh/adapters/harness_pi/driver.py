"""Pi CLI harness driver implementing HarnessDriverPort (ADR 0022)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from typing import Any

from swarmh.adapters.surface import PI_SURFACE_PROFILE, SurfaceRenderer, cleanup_surface_dir
from swarmh.core.domain import (
    CapabilitySupports,
    CwdRebindStrategy,
    HarnessCapabilityDescriptor,
    HarnessDriverError,
    HarnessLaunchRequest,
    HealthCapabilities,
    LimitCapabilities,
    LimitKind,
    PermissionChangeSupport,
    ResolvedLaunchPlan,
    ResolvedLaunchSettings,
    RunId,
    SessionSpawnSpec,
    TrustLease,
    TrustReconciliationReport,
)

PI_DEFAULT_MODEL = "default"
PI_DEFAULT_EFFORT = "medium"

_MODEL_ALIASES: Mapping[str, str] = {
    "default": PI_DEFAULT_MODEL,
    "pi": PI_DEFAULT_MODEL,
}

_PERMISSION_PROFILES: Mapping[str, tuple[str, ...]] = {
    "default": (),
    "workspace_write": (),
    "read_only": ("--tools", "read,grep,find,ls"),
    "auto_workspace": (),
    "full_access": (),
}


def detect_pi_version(pi_binary: str = "pi") -> str:
    """Probe `pi --version`; returns 'unknown' if unavailable."""
    try:
        proc = subprocess.run(
            [pi_binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    text = (proc.stdout or proc.stderr or "").strip()
    if not text:
        return "unknown"
    return text.splitlines()[-1].strip().split()[-1]


def build_pi_capability_descriptor(
    *,
    harness_version: str = "unknown",
) -> HarnessCapabilityDescriptor:
    """Build the capability descriptor for the Pi driver."""
    return HarnessCapabilityDescriptor(
        harness="pi",
        harness_version=harness_version,
        provider="multi",
        models=(PI_DEFAULT_MODEL,),
        default_model=PI_DEFAULT_MODEL,
        options={
            "effort": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
            "permission_profile": (
                "default",
                "read_only",
                "workspace_write",
                "auto_workspace",
                "full_access",
            ),
        },
        supports=CapabilitySupports(
            deliver_message_midrun=True,
            idle_detection="hc_status",
            token_usage="session_log",
            cost_reporting=False,
            permission_change_midrun=PermissionChangeSupport.REQUIRES_RESTART,
            mcp_tools=False,
        ),
        health=HealthCapabilities(
            preflight_probe=True,
            probe_timeout_s=90,
            heartbeat="status_events",
            staleness_detection=("idle", "no_progress", "tool_loop"),
        ),
        limits=LimitCapabilities(
            detects=(
                LimitKind.RATE_LIMIT,
                LimitKind.QUOTA_EXHAUSTED,
                LimitKind.CONTEXT_WINDOW_EXCEEDED,
                LimitKind.MODEL_UNAVAILABLE,
            ),
            fallbacks=("retry", "switch_model", "compact_context", "reduce_concurrency"),
            retry_hint=True,
        ),
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
    )


class PiHarnessDriver:
    """Pi CLI harness driver implementing HarnessDriverPort."""

    def __init__(
        self,
        *,
        pi_binary: str = "pi",
        harness_version: str | None = None,
    ) -> None:
        self._pi_binary = pi_binary
        resolved_version = (
            harness_version if harness_version is not None else detect_pi_version(pi_binary)
        )
        self._descriptor = build_pi_capability_descriptor(harness_version=resolved_version)
        self._leases: dict[str, TrustLease] = {}
        self._lease_seq = 0
        self._surface_dirs: dict[tuple[RunId, str], str] = {}

    @property
    def harness_id(self) -> str:
        return "pi"

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._descriptor

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        desc = self._descriptor
        requested_model = request.model if request.model is not None else "default"
        resolved_model = _MODEL_ALIASES.get(requested_model, requested_model)

        requested_effort = request.effort
        resolved_effort = requested_effort if requested_effort is not None else PI_DEFAULT_EFFORT
        if not desc.supports_effort(resolved_effort):
            allowed = desc.options.get("effort", ())
            msg = (
                f"Unsupported effort tier '{resolved_effort}' for harness 'pi' "
                f"(allowed: {list(allowed)})"
            )
            raise HarnessDriverError(msg)

        profile = request.permission_profile or "default"
        if profile not in _PERMISSION_PROFILES:
            msg = (
                f"Unsupported permission_profile '{profile}' for harness 'pi' "
                f"(allowed: {sorted(_PERMISSION_PROFILES.keys())})"
            )
            raise HarnessDriverError(msg)
        canonical_profile = "workspace_write" if profile == "default" else profile
        perm_args = _PERMISSION_PROFILES[profile]

        argv: list[str] = [self._pi_binary]
        if resolved_model != PI_DEFAULT_MODEL:
            argv.extend(["--model", resolved_model])
        argv.extend(["--thinking", resolved_effort, *perm_args])

        flags: dict[str, Any] = {
            "model": resolved_model,
            "thinking": resolved_effort,
            "permission_args": list(perm_args),
        }

        rendered = None
        if request.surface is not None:
            rendered = SurfaceRenderer.render(PI_SURFACE_PROFILE, request.surface)
            if rendered.surface_dir:
                self._surface_dirs[(request.run_id, request.agent_id)] = rendered.surface_dir
            argv.extend(rendered.argv_extra)
            flags["surface_tier"] = rendered.tier.value

        effective_sys = (
            rendered.system_prompt_text if rendered is not None else request.system_prompt
        )
        if effective_sys:
            argv.extend(["--append-system-prompt", effective_sys])
            flags["has_system_prompt"] = True

        effective_task = (
            rendered.task_prompt_text
            if rendered is not None and rendered.task_prompt_text is not None
            else request.task_prompt
        )
        if effective_task is not None:
            argv.append(effective_task)

        env = dict(request.env)
        if rendered is not None and rendered.env_extra:
            env.update(rendered.env_extra)
        harness_specific: dict[str, Any] = {
            "pi_binary": self._pi_binary,
            "effort_flag": "--thinking",
            "telemetry_source": desc.supports.token_usage,
        }
        if rendered is not None:
            harness_specific["surface_tier"] = rendered.tier.value
            harness_specific["surface"] = dict(rendered.metadata)

        resolved_settings = ResolvedLaunchSettings(
            harness=desc.harness,
            harness_version=desc.harness_version,
            provider=desc.provider,
            requested_model=requested_model,
            resolved_model=resolved_model,
            requested_effort=requested_effort,
            resolved_effort=resolved_effort,
            permission_profile=canonical_profile,
            argv=tuple(argv),
            flags=flags,
            env_keys=tuple(env.keys()),
            cwd=request.cwd,
            mcp_enabled=False,
            cwd_rebind_strategy=desc.cwd_rebind_strategy,
            harness_specific=harness_specific,
        )
        spawn_spec = SessionSpawnSpec(
            run_id=request.run_id,
            agent_id=request.agent_id,
            harness=desc.harness,
            argv=tuple(argv),
            cwd=request.cwd,
            env=env,
            name=request.name,
            labels=request.labels,
            no_parent=True,
            outlive_parent=True,
            no_notify=True,
            resolved_settings=resolved_settings,
            capability_descriptor=desc,
        )
        return ResolvedLaunchPlan(
            spawn_spec=spawn_spec,
            resolved_settings=resolved_settings,
            capability_descriptor=desc,
        )

    def setup_trust(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
    ) -> TrustLease:
        self._lease_seq += 1
        lease = TrustLease(
            lease_id=f"pi_{self._lease_seq:04d}",
            harness="pi",
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
            owner_pid=os.getpid(),
        )
        self._leases[lease.lease_id] = lease
        return lease

    def teardown_trust(self, lease: TrustLease) -> None:
        self._leases.pop(lease.lease_id, None)
        surface_dir = self._surface_dirs.pop((lease.run_id, lease.agent_id), None)
        cleanup_surface_dir(surface_dir)

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        removed: list[str] = []
        if active_run_ids is not None:
            keep = set(active_run_ids)
            for lease_id, lease in sorted(self._leases.items()):
                if lease.run_id not in keep:
                    del self._leases[lease_id]
                    removed.append(lease_id)
        return TrustReconciliationReport(removed_lease_ids=tuple(removed))


__all__ = [
    "PI_DEFAULT_EFFORT",
    "PI_DEFAULT_MODEL",
    "PiHarnessDriver",
    "build_pi_capability_descriptor",
    "detect_pi_version",
]
