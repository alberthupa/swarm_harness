"""Pure domain model for the agent surface: servers, guidance, profiles, tiers (BACKLOG-1 §B).

Domain-pure (no filesystem I/O, no harness-specific code): describes *what* an agent receives
(MCP servers, guidance documents, identity, pure user objective) and declaratively *how* a
harness profile maps those three slots onto flags, environment variables, or run-scoped files.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any


def _freeze_str_map(raw: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType({str(k): str(v) for k, v in raw.items()})


def _freeze_any_map(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(copy.deepcopy(dict(raw)))


class SurfaceTier(StrEnum):
    """Capability ladder for agent surface delivery (BACKLOG-1 §B)."""

    TIER_A = "tier_a"  # MCP: typed tools + initialize.instructions + swarmh_brief
    TIER_B = "tier_b"  # Skill/guidance file + swarmh CLI
    TIER_C = "tier_c"  # Inline prompt fallback (unknown harness)


@dataclass(frozen=True, slots=True)
class McpServerSpec:
    """Declarative specification for one MCP server attached to an agent session.

    Secret hygiene: `env` and `headers` hold runtime-resolved values when spawned, but
    `to_metadata_dict()` emits ONLY key names (`env_keys`, `env_vars`, `header_keys`), never
    values, so secrets are never written into events or resolved settings.
    """

    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    env_vars: tuple[str, ...] = ()
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    approval_mode: str | None = None
    pack_id: str | None = None
    pack_version: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", tuple(str(a) for a in self.args))
        object.__setattr__(self, "env", _freeze_str_map(self.env))
        object.__setattr__(self, "env_vars", tuple(str(v) for v in self.env_vars))
        object.__setattr__(self, "headers", _freeze_str_map(self.headers))

    @property
    def is_http(self) -> bool:
        return self.url is not None and self.command is None

    def to_metadata_dict(self) -> dict[str, Any]:
        """Secret-safe summary suitable for events and `resolved_settings`."""
        data: dict[str, Any] = {"name": self.name}
        if self.command is not None:
            data["command"] = self.command
            data["args"] = list(self.args)
        if self.url is not None:
            data["url"] = self.url
        if self.env:
            data["env_keys"] = sorted(self.env.keys())
        if self.env_vars:
            data["env_vars"] = list(self.env_vars)
        if self.headers:
            data["header_keys"] = sorted(self.headers.keys())
        if self.approval_mode is not None:
            data["approval_mode"] = self.approval_mode
        if self.pack_id is not None:
            data["pack_id"] = self.pack_id
        if self.pack_version is not None:
            data["pack_version"] = self.pack_version
        return data


@dataclass(frozen=True, slots=True)
class GuidanceDoc:
    """One ordered markdown guidance document attached to an agent surface."""

    id: str
    title: str
    content: str
    source: str = "builtin"


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    """Pure identity context for a spawned participant (no protocol prose)."""

    run_id: str
    agent_id: str
    peers: tuple[str, ...] = ()
    cwd: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "peers", tuple(str(p) for p in self.peers))

    def render_text(self) -> str:
        peers = ", ".join(p for p in self.peers if p != self.agent_id) or "(none)"
        cwd_part = f" Cwd: {self.cwd}." if self.cwd else ""
        return (
            f"You are swarmh participant '{self.agent_id}' in run '{self.run_id}'. "
            f"Peers: {peers}.{cwd_part}"
        )


@dataclass(frozen=True, slots=True)
class PackRecord:
    """Secret-safe audit record for one resolved tool pack attached to a run."""

    pack_id: str
    version: str
    source: str
    commands: tuple[str, ...] = ()
    env_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "commands", tuple(str(c) for c in self.commands))
        object.__setattr__(self, "env_keys", tuple(sorted({str(k) for k in self.env_keys})))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "source": self.source,
            "commands": list(self.commands),
            "env_keys": list(self.env_keys),
        }


@dataclass(frozen=True, slots=True)
class AgentSurface:
    """Harness-neutral description of everything a spawned participant receives (BACKLOG-1 §B)."""

    servers: Mapping[str, McpServerSpec] = field(default_factory=lambda: MappingProxyType({}))
    guidance: tuple[GuidanceDoc, ...] = ()
    identity: AgentIdentity | None = None
    task: str | None = None
    surface_dir: str | None = None
    packs: tuple[PackRecord, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.servers, MappingProxyType):
            object.__setattr__(self, "servers", MappingProxyType(dict(self.servers)))
        object.__setattr__(self, "guidance", tuple(self.guidance))
        object.__setattr__(self, "packs", tuple(self.packs))

    def combined_guidance(self) -> str:
        parts = [doc.content.strip() for doc in self.guidance if doc.content.strip()]
        return "\n\n".join(parts)

    def metadata_dict(self) -> dict[str, Any]:
        """Secret-safe summary for `resolved_settings` and audit events."""
        return {
            "servers": {
                name: spec.to_metadata_dict() for name, spec in sorted(self.servers.items())
            },
            "guidance_ids": [doc.id for doc in self.guidance],
            "packs": [p.to_dict() for p in self.packs],
        }


@dataclass(frozen=True, slots=True)
class SurfaceSlot:
    """Declarative slot describing how one harness binds MCP, guidance, or task."""

    kind: str
    template: tuple[str, ...] = ()
    fallback: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "template", tuple(str(t) for t in self.template))
        object.__setattr__(self, "fallback", tuple(str(f) for f in self.fallback))


@dataclass(frozen=True, slots=True)
class SurfaceProfile:
    """3-slot declarative harness profile rendered by the shared SurfaceRenderer (BACKLOG-1 §B)."""

    harness: str
    tier: SurfaceTier
    mcp: SurfaceSlot
    guidance: SurfaceSlot
    task: SurfaceSlot


@dataclass(frozen=True, slots=True)
class RenderedSurface:
    """Concrete argv/env/files materialized by `SurfaceRenderer.render(profile, surface)`."""

    argv_extra: tuple[str, ...] = ()
    env_extra: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    files: tuple[str, ...] = ()
    tier: SurfaceTier = SurfaceTier.TIER_C
    mcp_enabled: bool = False
    system_prompt_text: str | None = None
    task_prompt_text: str | None = None
    surface_dir: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv_extra", tuple(str(a) for a in self.argv_extra))
        object.__setattr__(self, "env_extra", _freeze_str_map(self.env_extra))
        object.__setattr__(self, "files", tuple(str(f) for f in self.files))
        object.__setattr__(self, "metadata", _freeze_any_map(self.metadata))


__all__ = [
    "AgentIdentity",
    "AgentSurface",
    "GuidanceDoc",
    "McpServerSpec",
    "PackRecord",
    "RenderedSurface",
    "SurfaceProfile",
    "SurfaceSlot",
    "SurfaceTier",
]
