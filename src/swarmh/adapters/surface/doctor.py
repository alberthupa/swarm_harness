"""Surface smoke probe for `swarmh doctor --surface <harness>` (BACKLOG-1 §G.7)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swarmh.adapters.surface.probe_mcp import PROBE_TOOL_NAME
from swarmh.adapters.surface.renderer import (
    AGY_SURFACE_PROFILE,
    CLAUDE_SURFACE_PROFILE,
    CODEX_SURFACE_PROFILE,
    GENERIC_TIER_C_PROFILE,
    OPENCODE_SURFACE_PROFILE,
    PI_SURFACE_PROFILE,
    SurfaceRenderer,
    cleanup_surface_dir,
)
from swarmh.core.domain import (
    AgentIdentity,
    AgentSurface,
    GuidanceDoc,
    McpServerSpec,
    SurfaceProfile,
)

_PROFILES_BY_HARNESS: Mapping[str, SurfaceProfile] = {
    "claude": CLAUDE_SURFACE_PROFILE,
    "codex": CODEX_SURFACE_PROFILE,
    "agy": AGY_SURFACE_PROFILE,
    "opencode": OPENCODE_SURFACE_PROFILE,
    "pi": PI_SURFACE_PROFILE,
}

_BINARIES_BY_HARNESS: Mapping[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "agy": "agy",
    "opencode": "opencode",
    "pi": "pi",
}


def _live_probe_argv(
    harness: str, binary: str, rendered_argv: tuple[str, ...], prompt: str
) -> list[str] | None:
    if harness == "codex":
        return [
            binary,
            "exec",
            "--sandbox",
            "workspace-write",
            "-c",
            'approval_policy="never"',
            "--skip-git-repo-check",
            *rendered_argv,
            prompt,
        ]
    if harness == "agy":
        return [binary, *rendered_argv, "--print-timeout", "25s", "--print", prompt]
    if harness == "claude":
        return [binary, *rendered_argv, "-p", prompt]
    if harness == "opencode":
        return [binary, "run", prompt]
    return None


def diagnose_surface(
    harness: str,
    *,
    state_dir: Path | str,
    live: bool = True,
    timeout_s: float = 35.0,
) -> dict[str, Any]:
    """Render and optionally live-probe a harness's MCP/guidance surface."""
    profile = _PROFILES_BY_HARNESS.get(harness, GENERIC_TIER_C_PROFILE)
    binary_name = _BINARIES_BY_HARNESS.get(harness, harness)
    binary_path = shutil.which(binary_name)

    base = Path(state_dir).resolve() / "doctor"
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f"surface-{harness}-", dir=str(base)))
    sdir = tmp / "surface"
    log_path = tmp / "probe.jsonl"
    try:
        surface = AgentSurface(
            servers={
                "swarmh_probe": McpServerSpec(
                    name="swarmh_probe",
                    command=sys.executable,
                    args=("-m", "swarmh.adapters.surface.probe_mcp", "--log", str(log_path)),
                    env_vars=("PATH", "PYTHONPATH"),
                    approval_mode="approve",
                )
            },
            guidance=(GuidanceDoc(id="doctor", title="Doctor", content="Call probe tool."),),
            identity=AgentIdentity(run_id="doctor_probe", agent_id=harness, peers=()),
            task=f"Call the `{PROBE_TOOL_NAME}` MCP tool and reply with its output.",
            surface_dir=str(sdir),
        )
        rendered = SurfaceRenderer.render(profile, surface)
        result: dict[str, Any] = {
            "harness": harness,
            "tier": rendered.tier.value,
            "binary": binary_name,
            "binary_found": binary_path is not None,
            "mcp_rendered": rendered.mcp_enabled,
            "argv_extra": list(rendered.argv_extra),
            "env_keys": sorted(rendered.env_extra.keys()),
            "files_count": len(rendered.files),
            "live_checked": False,
            "probe_initialized": False,
            "probe_listed": False,
            "probe_called": False,
            "ok": False,
            "notes": [],
        }
        if not rendered.mcp_enabled:
            result["ok"] = binary_path is not None
            result["notes"].append(f"harness '{harness}' runs at {rendered.tier.value} (no MCP)")
            return result

        if not live or binary_path is None:
            result["ok"] = rendered.mcp_enabled and (binary_path is not None or not live)
            if binary_path is None:
                result["notes"].append(f"binary '{binary_name}' not found on PATH")
            return result

        cmd = _live_probe_argv(
            harness,
            binary_path,
            rendered.argv_extra,
            f"Call the `{PROBE_TOOL_NAME}` MCP tool once and reply DONE.",
        )
        if cmd is None:
            result["ok"] = True
            result["notes"].append(f"no non-interactive live probe command for '{harness}'")
            return result

        env = {**os.environ, **dict(rendered.env_extra)}
        result["live_checked"] = True
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(tmp),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            result["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            result["notes"].append(f"live probe timed out after {timeout_s:.0f}s")

        events: list[str] = []
        if log_path.is_file():
            for line in log_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    events.append(str(json.loads(line).get("event", "")))
        result["probe_initialized"] = "initialize" in events
        result["probe_listed"] = "tools/list" in events
        result["probe_called"] = "tools/call" in events
        result["ok"] = bool(result["probe_initialized"] or result["probe_listed"])
        if not result["ok"]:
            result["notes"].append(
                f"probe MCP server was not contacted by '{harness}'; verify CLI MCP flag support"
            )
        return result
    finally:
        cleanup_surface_dir(tmp)


__all__ = ["diagnose_surface"]
