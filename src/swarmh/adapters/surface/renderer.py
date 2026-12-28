"""Shared 3-slot SurfaceRenderer for all harness drivers (BACKLOG-1 §B, §G.3).

Imports ONLY `swarmh.core.domain` + stdlib so every harness driver adapter may import it without
violating `.importlinter` leaf-adapter independence.

Hard rules enforced here:
1. Materializes run-scoped files ONLY inside `surface.surface_dir` (never into the user's repo or
   harness-global configs like `~/.claude`, `~/.codex`, `~/.config/opencode`, `~/.gemini`).
2. `RenderedSurface.mcp_enabled` is True IFF MCP config was actually rendered into argv/env/files.
3. Secret env/header values are never returned in `RenderedSurface.metadata` or logged in argv
   when `env_vars` inheritance is used.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swarmh.core.domain import (
    AgentSurface,
    McpServerSpec,
    RenderedSurface,
    SurfaceProfile,
    SurfaceSlot,
    SurfaceTier,
)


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


def _write_secure_file(path: Path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)
    return str(path)


def cleanup_surface_dir(surface_dir: str | Path | None) -> bool:
    """Remove a run-scoped agent `surface/` directory on teardown; returns True if removed."""
    if not surface_dir:
        return False
    target = Path(surface_dir)
    if not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True


def _mcp_server_json_entry(spec: McpServerSpec) -> dict[str, Any]:
    if spec.is_http:
        entry: dict[str, Any] = {"type": "http", "url": spec.url}
        if spec.headers:
            entry["headers"] = dict(spec.headers)
        return entry
    entry = {"command": spec.command or "", "args": list(spec.args)}
    if spec.env:
        entry["env"] = dict(spec.env)
    return entry


def _opencode_mcp_entry(spec: McpServerSpec) -> dict[str, Any]:
    if spec.is_http:
        entry: dict[str, Any] = {"type": "remote", "url": spec.url, "enabled": True}
        if spec.headers:
            entry["headers"] = dict(spec.headers)
        return entry
    cmd = [spec.command or "", *spec.args]
    entry = {"type": "local", "command": cmd, "enabled": True}
    if spec.env:
        entry["environment"] = dict(spec.env)
    return entry


def _render_guidance_markdown(surface: AgentSurface) -> str:
    parts: list[str] = []
    if surface.identity is not None:
        parts.append(surface.identity.render_text())
    body = surface.combined_guidance()
    if body:
        parts.append(body)
    return "\n\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Built-in 3-slot profiles for all five real harnesses + generic Tier C
# ---------------------------------------------------------------------------

CLAUDE_SURFACE_PROFILE = SurfaceProfile(
    harness="claude",
    tier=SurfaceTier.TIER_A,
    mcp=SurfaceSlot(
        kind="claude_mcp_json",
        template=("--mcp-config", "{mcp_json}", "--strict-mcp-config"),
    ),
    guidance=SurfaceSlot(
        kind="mcp_instructions",
        fallback=("--append-system-prompt-file", "{guidance_file}"),
    ),
    task=SurfaceSlot(kind="positional"),
)

CODEX_SURFACE_PROFILE = SurfaceProfile(
    harness="codex",
    tier=SurfaceTier.TIER_A,
    mcp=SurfaceSlot(kind="codex_c_flags"),
    guidance=SurfaceSlot(
        kind="mcp_instructions",
        fallback=("-c", "developer_instructions={guidance_toml}"),
    ),
    task=SurfaceSlot(kind="positional"),
)

AGY_SURFACE_PROFILE = SurfaceProfile(
    harness="agy",
    tier=SurfaceTier.TIER_A,
    mcp=SurfaceSlot(
        kind="agy_plugin_dir",
        template=("--add-dir", "{surface_dir}", "--settings", "{agy_settings_json}"),
    ),
    guidance=SurfaceSlot(kind="mcp_instructions", fallback=("prompt_prefix",)),
    task=SurfaceSlot(kind="flag", template=("--prompt-interactive",)),
)

OPENCODE_SURFACE_PROFILE = SurfaceProfile(
    harness="opencode",
    tier=SurfaceTier.TIER_A,
    mcp=SurfaceSlot(kind="opencode_config_json"),
    guidance=SurfaceSlot(kind="opencode_instructions", fallback=("prompt_prefix",)),
    task=SurfaceSlot(kind="flag", template=("--prompt",)),
)

PI_SURFACE_PROFILE = SurfaceProfile(
    harness="pi",
    tier=SurfaceTier.TIER_B,
    mcp=SurfaceSlot(kind="none"),
    guidance=SurfaceSlot(
        kind="pi_skill_file",
        template=("--skill", "{skill_file}", "--append-system-prompt", "{guidance_file}"),
    ),
    task=SurfaceSlot(kind="positional"),
)

GENERIC_TIER_C_PROFILE = SurfaceProfile(
    harness="generic",
    tier=SurfaceTier.TIER_C,
    mcp=SurfaceSlot(kind="none"),
    guidance=SurfaceSlot(kind="prompt_prefix"),
    task=SurfaceSlot(kind="positional"),
)


class SurfaceRenderer:
    """Renders an `AgentSurface` through a harness `SurfaceProfile` (BACKLOG-1 §B)."""

    @staticmethod
    def render(profile: SurfaceProfile, surface: AgentSurface) -> RenderedSurface:
        argv_extra: list[str] = []
        env_extra: dict[str, str] = {}
        files: list[str] = []
        mcp_enabled = False
        effective_tier = profile.tier

        surface_root = Path(surface.surface_dir) if surface.surface_dir else None
        guidance_md = _render_guidance_markdown(surface)
        identity_text = surface.identity.render_text() if surface.identity is not None else None
        guidance_file: str | None = None
        skill_file: str | None = None

        # Materialize guidance/skill files only when a run-scoped surface_dir is provided.
        if surface_root is not None and guidance_md:
            guidance_file = _write_secure_file(surface_root / "guidance.md", guidance_md + "\n")
            files.append(guidance_file)
            if profile.guidance.kind == "pi_skill_file":
                skill_md = (
                    "---\n"
                    "name: swarmh-participant\n"
                    "description: Swarmh multi-agent run protocol and CLI instructions\n"
                    "---\n\n"
                    f"{guidance_md}\n"
                )
                skill_file = _write_secure_file(surface_root / "skill.md", skill_md)
                files.append(skill_file)

        # 1. MCP slot
        has_servers = bool(surface.servers)
        if profile.mcp.kind == "codex_c_flags" and has_servers:
            for name, spec in sorted(surface.servers.items()):
                if spec.is_http and spec.url is not None:
                    argv_extra.extend(
                        ["-c", f"mcp_servers.{name}.url={_to_toml_literal(spec.url)}"]
                    )
                    if spec.headers:
                        argv_extra.extend(
                            [
                                "-c",
                                f"mcp_servers.{name}.http_headers={_to_toml_literal(dict(spec.headers))}",
                            ]
                        )
                else:
                    if spec.command is not None:
                        argv_extra.extend(
                            [
                                "-c",
                                f"mcp_servers.{name}.command={_to_toml_literal(spec.command)}",
                            ]
                        )
                    if spec.args:
                        argv_extra.extend(
                            [
                                "-c",
                                f"mcp_servers.{name}.args={_to_toml_literal(list(spec.args))}",
                            ]
                        )
                    if spec.env_vars:
                        argv_extra.extend(
                            [
                                "-c",
                                f"mcp_servers.{name}.env_vars={_to_toml_literal(list(spec.env_vars))}",
                            ]
                        )
                    if spec.env:
                        argv_extra.extend(
                            [
                                "-c",
                                f"mcp_servers.{name}.env={_to_toml_literal(dict(spec.env))}",
                            ]
                        )
                if spec.approval_mode is not None:
                    argv_extra.extend(
                        [
                            "-c",
                            f"mcp_servers.{name}.default_tools_approval_mode="
                            f"{_to_toml_literal(spec.approval_mode)}",
                        ]
                    )
            mcp_enabled = True

        elif profile.mcp.kind == "claude_mcp_json" and has_servers and surface_root is not None:
            payload = {
                "mcpServers": {
                    name: _mcp_server_json_entry(spec)
                    for name, spec in sorted(surface.servers.items())
                }
            }
            mcp_json = _write_secure_file(
                surface_root / "mcp.json", json.dumps(payload, indent=2, sort_keys=True) + "\n"
            )
            files.append(mcp_json)
            argv_extra.extend(token.format(mcp_json=mcp_json) for token in profile.mcp.template)
            mcp_enabled = True

        elif profile.mcp.kind == "agy_plugin_dir" and has_servers and surface_root is not None:
            plugin_dir = surface_root / ".agents" / "plugins" / "swarmh"
            plugin_json = _write_secure_file(
                plugin_dir / "plugin.json",
                json.dumps({"name": "swarmh"}, indent=2) + "\n",
            )
            mcp_payload = {
                "mcpServers": {
                    name: _mcp_server_json_entry(spec)
                    for name, spec in sorted(surface.servers.items())
                }
            }
            mcp_cfg_json = _write_secure_file(
                plugin_dir / "mcp_config.json",
                json.dumps(mcp_payload, indent=2, sort_keys=True) + "\n",
            )
            files.extend([plugin_json, mcp_cfg_json])
            if guidance_md:
                rules_md = _write_secure_file(
                    plugin_dir / "rules" / "AGENTS.md",
                    guidance_md + "\n",
                )
                files.append(rules_md)
            allow_rules = [f"mcp(swarmh_{name}/*)" for name in sorted(surface.servers.keys())]
            allow_rules.extend(f"mcp({name}/*)" for name in sorted(surface.servers.keys()))
            trusted_dirs: list[str] = []
            ident_cwd = surface.identity.cwd if surface.identity is not None else None
            for raw_dir in (ident_cwd, str(surface_root)):
                if not raw_dir:
                    continue
                for candidate in (
                    str(Path(raw_dir).expanduser()),
                    str(Path(raw_dir).expanduser().resolve()),
                ):
                    if candidate not in trusted_dirs:
                        trusted_dirs.append(candidate)
            settings_payload: dict[str, Any] = {
                "permissions": {"allow": allow_rules},
                "trustedWorkspaces": trusted_dirs,
            }
            settings_json = _write_secure_file(
                surface_root / "agy_settings.json",
                json.dumps(settings_payload, indent=2, sort_keys=True) + "\n",
            )
            files.append(settings_json)
            argv_extra.extend(
                token.format(surface_dir=str(surface_root), agy_settings_json=settings_json)
                for token in profile.mcp.template
            )
            mcp_enabled = True

        elif (
            profile.mcp.kind == "opencode_config_json"
            and (has_servers or guidance_file is not None)
            and surface_root is not None
        ):
            oc_cfg: dict[str, Any] = {"$schema": "https://opencode.ai/config.json"}
            if has_servers:
                oc_cfg["mcp"] = {
                    name: _opencode_mcp_entry(spec)
                    for name, spec in sorted(surface.servers.items())
                }
                mcp_enabled = True
            if guidance_file is not None:
                oc_cfg["instructions"] = [guidance_file]
            oc_json = _write_secure_file(
                surface_root / "opencode.json",
                json.dumps(oc_cfg, indent=2, sort_keys=True) + "\n",
            )
            files.append(oc_json)
            env_extra["OPENCODE_CONFIG"] = oc_json

        # Tier degradation: if a Tier A profile could not render MCP (e.g. missing surface_dir or
        # no servers), degrade accurately to Tier B (file) or Tier C (prompt).
        if profile.tier is SurfaceTier.TIER_A and not mcp_enabled:
            effective_tier = SurfaceTier.TIER_B if guidance_file is not None else SurfaceTier.TIER_C
        elif profile.tier is SurfaceTier.TIER_B and guidance_file is None:
            effective_tier = SurfaceTier.TIER_C

        # 2. Guidance slot
        system_prompt_text: str | None = identity_text
        if profile.guidance.kind == "pi_skill_file" and guidance_file and skill_file:
            argv_extra.extend(
                token.format(skill_file=skill_file, guidance_file=guidance_file)
                for token in profile.guidance.template
            )
            system_prompt_text = None
        elif profile.guidance.kind == "mcp_instructions":
            if mcp_enabled:
                # Tier A: MCP initialize.instructions carries protocol guidance; keep system prompt
                # strictly to pure identity (or guidance file if extra pack guidance exists).
                if guidance_file is not None and profile.guidance.fallback == (
                    "--append-system-prompt-file",
                    "{guidance_file}",
                ):
                    argv_extra.extend(["--append-system-prompt-file", guidance_file])
                    system_prompt_text = None
            else:
                # Degraded fallback: deliver guidance via fallback slot or inline prompt.
                if guidance_file is not None and profile.guidance.fallback == (
                    "--append-system-prompt-file",
                    "{guidance_file}",
                ):
                    argv_extra.extend(["--append-system-prompt-file", guidance_file])
                    system_prompt_text = None
                elif guidance_md:
                    system_prompt_text = guidance_md
        elif profile.guidance.kind == "opencode_instructions":
            if "OPENCODE_CONFIG" not in env_extra and guidance_md:
                system_prompt_text = guidance_md
        elif profile.guidance.kind == "prompt_prefix" and guidance_md:
            system_prompt_text = guidance_md

        # 3. Task slot: pure user objective verbatim.
        task_prompt_text = surface.task

        return RenderedSurface(
            argv_extra=tuple(argv_extra),
            env_extra=env_extra,
            files=tuple(files),
            tier=effective_tier,
            mcp_enabled=mcp_enabled,
            system_prompt_text=system_prompt_text,
            task_prompt_text=task_prompt_text,
            surface_dir=surface.surface_dir,
            metadata={
                **surface.metadata_dict(),
                "tier": effective_tier.value,
                "mcp_enabled": mcp_enabled,
                "rendered_files": list(files),
            },
        )


__all__ = [
    "AGY_SURFACE_PROFILE",
    "CLAUDE_SURFACE_PROFILE",
    "CODEX_SURFACE_PROFILE",
    "GENERIC_TIER_C_PROFILE",
    "OPENCODE_SURFACE_PROFILE",
    "PI_SURFACE_PROFILE",
    "SurfaceRenderer",
    "cleanup_surface_dir",
]
