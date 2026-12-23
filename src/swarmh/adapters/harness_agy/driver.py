"""Antigravity (`agy`) CLI harness driver implementing HarnessDriverPort (ADR 0022)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from swarmh.adapters.harness_agy.trust_journal import AgyTrustJournal
from swarmh.adapters.surface import AGY_SURFACE_PROFILE, SurfaceRenderer, cleanup_surface_dir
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
    parse_version_output,
)

AGY_DEFAULT_MODEL = "gemini-4-neon-high"
AGY_DEFAULT_EFFORT = "high"

_NEON_BY_EFFORT: Mapping[str, str] = {
    "low": "gemini-4-neon-low",
    "medium": "gemini-4-neon-medium",
    "high": "gemini-4-neon-high",
    "xhigh": "gemini-4-neon-xhigh",
    "max": "gemini-4-neon-xhigh",
}

_MODEL_ALIASES: Mapping[str, str] = {
    "default": AGY_DEFAULT_MODEL,
    "agy": AGY_DEFAULT_MODEL,
    "neon": AGY_DEFAULT_MODEL,
    "neon-low": "gemini-4-neon-low",
    "neon-medium": "gemini-4-neon-medium",
    "neon-high": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
}

_PERMISSION_PROFILES: Mapping[str, tuple[str, ...]] = {
    "default": ("--mode", "accept-edits"),
    "workspace_write": ("--mode", "accept-edits"),
    "read_only": ("--mode", "plan"),
    "auto_workspace": ("--mode", "auto"),
    "full_access": ("--dangerously-skip-permissions",),
}


def detect_agy_version(agy_binary: str = "agy") -> str:
    """Probe `agy --version`; returns 'unknown' if unavailable."""
    try:
        proc = subprocess.run(
            [agy_binary, "--version"],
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
    return parse_version_output(proc.stdout or proc.stderr or "")


def build_agy_capability_descriptor(
    *,
    harness_version: str = "unknown",
) -> HarnessCapabilityDescriptor:
    """Build the capability descriptor for the Antigravity (`agy`) driver."""
    return HarnessCapabilityDescriptor(
        harness="agy",
        harness_version=harness_version,
        provider="google",
        models=(
            "gemini-4-neon-high",
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-4-neon-xhigh",
        ),
        default_model=AGY_DEFAULT_MODEL,
        options={
            "effort": ("low", "medium", "high", "xhigh", "max"),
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
            mcp_tools=True,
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


class AgyHarnessDriver:
    """Antigravity (`agy`) CLI harness driver implementing HarnessDriverPort."""

    def __init__(
        self,
        *,
        agy_binary: str = "agy",
        harness_version: str | None = None,
        settings_path: Path | None = None,
        journal_path: Path | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
    ) -> None:
        self._agy_binary = agy_binary
        resolved_version = (
            harness_version if harness_version is not None else detect_agy_version(agy_binary)
        )
        self._descriptor = build_agy_capability_descriptor(harness_version=resolved_version)
        default_settings = Path(
            os.environ.get(
                "AGY_SETTINGS_PATH",
                str(Path.home() / ".gemini" / "antigravity-cli" / "settings.json"),
            )
        )
        self._trust_journal = AgyTrustJournal(
            settings_path=Path(settings_path) if settings_path is not None else default_settings,
            journal_path=journal_path,
            is_pid_alive=is_pid_alive,
        )
        self._surface_dirs: dict[tuple[RunId, str], str] = {}

    @property
    def harness_id(self) -> str:
        return "agy"

    @property
    def trust_journal(self) -> AgyTrustJournal:
        return self._trust_journal

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._descriptor

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        desc = self._descriptor
        requested_model = request.model if request.model is not None else "default"

        requested_effort = request.effort
        resolved_effort = requested_effort if requested_effort is not None else AGY_DEFAULT_EFFORT
        if not desc.supports_effort(resolved_effort):
            allowed = desc.options.get("effort", ())
            msg = (
                f"Unsupported effort tier '{resolved_effort}' for harness 'agy' "
                f"(allowed: {list(allowed)})"
            )
            raise HarnessDriverError(msg)

        if requested_model == "neon":
            resolved_model = _NEON_BY_EFFORT.get(resolved_effort, AGY_DEFAULT_MODEL)
        else:
            resolved_model = _MODEL_ALIASES.get(requested_model, requested_model)

        profile = request.permission_profile or "default"
        if profile not in _PERMISSION_PROFILES:
            msg = (
                f"Unsupported permission_profile '{profile}' for harness 'agy' "
                f"(allowed: {sorted(_PERMISSION_PROFILES.keys())})"
            )
            raise HarnessDriverError(msg)
        canonical_profile = "workspace_write" if profile == "default" else profile
        perm_args = _PERMISSION_PROFILES[profile]

        argv: list[str] = [
            self._agy_binary,
            "--model",
            resolved_model,
            "--effort",
            resolved_effort,
            *perm_args,
        ]
        flags: dict[str, Any] = {
            "model": resolved_model,
            "effort": resolved_effort,
            "permission_args": list(perm_args),
        }

        rendered = None
        if request.surface is not None:
            rendered = SurfaceRenderer.render(AGY_SURFACE_PROFILE, request.surface)
            if rendered.surface_dir:
                self._surface_dirs[(request.run_id, request.agent_id)] = rendered.surface_dir
            argv.extend(rendered.argv_extra)
            flags["surface_tier"] = rendered.tier.value

        effective_sys = (
            rendered.system_prompt_text
            if rendered is not None and rendered.system_prompt_text is not None
            else request.system_prompt
        )
        effective_task = (
            rendered.task_prompt_text
            if rendered is not None and rendered.task_prompt_text is not None
            else request.task_prompt
        )
        combined_prompt = _combine_prompts(effective_sys, effective_task)
        if combined_prompt is not None:
            argv.extend(["--prompt-interactive", combined_prompt])
            flags["has_system_prompt"] = bool(effective_sys)

        env = dict(request.env)
        if rendered is not None and rendered.env_extra:
            env.update(rendered.env_extra)
        harness_specific: dict[str, Any] = {
            "agy_binary": self._agy_binary,
            "effort_flag": "--effort",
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
            mcp_enabled=bool(rendered.mcp_enabled) if rendered is not None else False,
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
        return self._trust_journal.acquire(
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
        )

    def teardown_trust(self, lease: TrustLease) -> None:
        self._trust_journal.release(lease.lease_id)
        surface_dir = self._surface_dirs.pop((lease.run_id, lease.agent_id), None)
        cleanup_surface_dir(surface_dir)

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        return self._trust_journal.reconcile(active_run_ids=active_run_ids)


def _combine_prompts(system_prompt: str | None, task_prompt: str | None) -> str | None:
    if system_prompt and task_prompt:
        return f"{system_prompt}\n\n{task_prompt}"
    return task_prompt or system_prompt


__all__ = [
    "AGY_DEFAULT_EFFORT",
    "AGY_DEFAULT_MODEL",
    "AgyHarnessDriver",
    "build_agy_capability_descriptor",
    "detect_agy_version",
]
