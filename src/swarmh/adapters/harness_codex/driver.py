"""Codex CLI harness driver implementing HarnessDriverPort (M3-T5, arch §10.7, §10.8)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from swarmh.adapters.harness_codex.trust_journal import CodexTrustJournal
from swarmh.adapters.surface import CODEX_SURFACE_PROFILE, SurfaceRenderer, cleanup_surface_dir
from swarmh.core.domain import (
    AgentSurface,
    CapabilitySupports,
    CwdRebindStrategy,
    HarnessCapabilityDescriptor,
    HarnessDriverError,
    HarnessLaunchRequest,
    HealthCapabilities,
    LimitCapabilities,
    LimitKind,
    McpServerSpec,
    PermissionChangeSupport,
    ResolvedLaunchPlan,
    ResolvedLaunchSettings,
    RunId,
    SessionSpawnSpec,
    TrustLease,
    TrustReconciliationReport,
)

CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
CODEX_DEFAULT_EFFORT = "medium"

_MODEL_ALIASES: Mapping[str, str] = {
    "default": CODEX_DEFAULT_MODEL,
    "codex": CODEX_DEFAULT_MODEL,
    "sol": "gpt-6.2-sol",
}

_PERMISSION_PROFILES: Mapping[str, tuple[str, ...]] = {
    "default": ("--sandbox", "workspace-write", "--ask-for-approval", "on-request"),
    "workspace_write": ("--sandbox", "workspace-write", "--ask-for-approval", "on-request"),
    "read_only": ("--sandbox", "read-only", "--ask-for-approval", "on-request"),
    "auto_workspace": ("--sandbox", "workspace-write", "--ask-for-approval", "never"),
    "full_access": ("--dangerously-bypass-approvals-and-sandbox",),
}


def _to_toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_to_toml_literal(item) for item in value) + "]"
    if isinstance(value, Mapping):
        inner = ", ".join(f"{k} = {_to_toml_literal(v)}" for k, v in sorted(value.items()))
        return "{" + inner + "}"
    return json.dumps(str(value))


def detect_codex_version(codex_binary: str = "codex") -> str:
    """Probe the local `codex --version` output; returns 'unknown' if unavailable."""
    try:
        proc = subprocess.run(
            [codex_binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    text = (proc.stdout or proc.stderr or "").strip()
    if not text:
        return "unknown"
    # e.g. "codex-cli 0.174.0" -> "0.174.0"
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0].lower().startswith("codex"):
            return parts[1]
    return text.splitlines()[-1].strip()


def build_codex_capability_descriptor(
    *,
    harness_version: str = "0.174.0",
) -> HarnessCapabilityDescriptor:
    """Build the authoritative capability descriptor for the Codex driver (arch §10.7)."""
    return HarnessCapabilityDescriptor(
        harness="codex",
        harness_version=harness_version,
        provider="openai",
        models=("gpt-6.2-sol", "o3", "o4-mini"),
        default_model=CODEX_DEFAULT_MODEL,
        options={
            "effort": ("low", "medium", "high", "xhigh"),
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


class CodexHarnessDriver:
    """Codex CLI harness driver implementing HarnessDriverPort (M3-T5, arch §10.7-10.8)."""

    def __init__(
        self,
        *,
        codex_binary: str = "codex",
        harness_version: str | None = None,
        codex_home: Path | None = None,
        journal_path: Path | None = None,
        is_pid_alive: Callable[[int], bool] | None = None,
    ) -> None:
        self._codex_binary = codex_binary
        resolved_version = (
            harness_version if harness_version is not None else detect_codex_version(codex_binary)
        )
        self._descriptor = build_codex_capability_descriptor(harness_version=resolved_version)
        effective_home = (
            Path(codex_home)
            if codex_home is not None
            else Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        )
        self._codex_home = effective_home
        self._trust_journal = CodexTrustJournal(
            codex_home=effective_home,
            journal_path=journal_path,
            is_pid_alive=is_pid_alive,
        )
        self._surface_dirs: dict[tuple[RunId, str], str] = {}

    @property
    def harness_id(self) -> str:
        return "codex"

    @property
    def trust_journal(self) -> CodexTrustJournal:
        return self._trust_journal

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._descriptor

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        """Build a concrete Codex launch command & ResolvedLaunchSettings from the descriptor."""
        desc = self._descriptor
        requested_model = request.model if request.model is not None else "default"
        resolved_model = _MODEL_ALIASES.get(requested_model, requested_model)

        requested_effort = request.effort
        resolved_effort = requested_effort if requested_effort is not None else CODEX_DEFAULT_EFFORT
        if not desc.supports_effort(resolved_effort):
            allowed = desc.options.get("effort", ())
            msg = (
                f"Unsupported effort tier '{resolved_effort}' for harness 'codex' "
                f"(allowed: {list(allowed)})"
            )
            raise HarnessDriverError(msg)

        profile = request.permission_profile or "default"
        if profile not in _PERMISSION_PROFILES:
            msg = (
                f"Unsupported permission_profile '{profile}' for harness 'codex' "
                f"(allowed: {sorted(_PERMISSION_PROFILES.keys())})"
            )
            raise HarnessDriverError(msg)
        canonical_profile = "workspace_write" if profile == "default" else profile
        perm_args = _PERMISSION_PROFILES[profile]

        argv: list[str] = [
            self._codex_binary,
            "--no-daemon",
            "--model",
            resolved_model,
            "-c",
            f"model_reasoning_effort={_to_toml_literal(resolved_effort)}",
        ]

        flags: dict[str, Any] = {
            "no_daemon": True,
            "model": resolved_model,
            "model_reasoning_effort": resolved_effort,
            "permission_args": list(perm_args),
        }

        rendered = None
        if request.surface is not None:
            rendered = SurfaceRenderer.render(CODEX_SURFACE_PROFILE, request.surface)
            if rendered.surface_dir:
                self._surface_dirs[(request.run_id, request.agent_id)] = rendered.surface_dir
            argv.extend(rendered.argv_extra)
            flags["surface_tier"] = rendered.tier.value
            if request.surface.servers:
                flags["mcp_server_names"] = sorted(request.surface.servers.keys())
        elif request.mcp_config:
            if not desc.supports.mcp_tools:
                msg = "Codex capability descriptor reports mcp_tools=False"
                raise HarnessDriverError(msg)
            legacy_spec = _legacy_mcp_spec(request.mcp_config)
            rendered = SurfaceRenderer.render(
                CODEX_SURFACE_PROFILE,
                AgentSurface(servers={"swarmh": legacy_spec}),
            )
            argv.extend(rendered.argv_extra)
            # Keep any non-standard keys from legacy mcp_config rendered identically.
            standard = {"command", "args", "env", "env_vars", "url", "headers"}
            for key, value in sorted(request.mcp_config.items()):
                if key not in standard:
                    argv.extend(["-c", f"mcp_servers.swarmh.{key}={_to_toml_literal(value)}"])
            flags["mcp_server_keys"] = sorted(request.mcp_config.keys())

        effective_sys_prompt = (
            rendered.system_prompt_text
            if rendered is not None and rendered.system_prompt_text is not None
            else request.system_prompt
        )
        if effective_sys_prompt:
            argv.extend(["-c", f"developer_instructions={_to_toml_literal(effective_sys_prompt)}"])
            flags["has_system_prompt"] = True

        if request.extra_options.get("no_alt_screen"):
            argv.append("--no-alt-screen")
            flags["no_alt_screen"] = True

        argv.extend(perm_args)

        if request.cwd is not None:
            argv.extend(["-C", request.cwd])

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
        env.setdefault("CODEX_HOME", str(self._codex_home))

        harness_specific: dict[str, Any] = {
            "codex_binary": self._codex_binary,
            "effort_flag": "model_reasoning_effort",
            "telemetry_source": desc.supports.token_usage,
        }
        if rendered is not None and request.surface is not None:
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


def _legacy_mcp_spec(raw: Mapping[str, Any]) -> McpServerSpec:
    raw_args = raw.get("args", ())
    raw_env = raw.get("env", {})
    raw_env_vars = raw.get("env_vars", ())
    raw_headers = raw.get("headers", {})
    return McpServerSpec(
        name="swarmh",
        command=str(raw["command"]) if raw.get("command") is not None else None,
        args=tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else (),
        env={str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, Mapping) else {},
        env_vars=(
            tuple(str(v) for v in raw_env_vars) if isinstance(raw_env_vars, (list, tuple)) else ()
        ),
        url=str(raw["url"]) if raw.get("url") is not None else None,
        headers=(
            {str(k): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, Mapping)
            else {}
        ),
    )


__all__ = [
    "CODEX_DEFAULT_EFFORT",
    "CODEX_DEFAULT_MODEL",
    "CodexHarnessDriver",
    "build_codex_capability_descriptor",
    "detect_codex_version",
]
