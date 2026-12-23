"""Shared 3-slot SurfaceRenderer and built-in harness profiles (BACKLOG-1 §B)."""

from swarmh.adapters.surface.doctor import diagnose_surface
from swarmh.adapters.surface.packs import (
    BUILTIN_FRONT_PACK,
    BUILTIN_PARTICIPANT_PACK,
    ENTRY_POINT_GROUP,
    LoadedPack,
    PackError,
    PackStore,
)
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

__all__ = [
    "AGY_SURFACE_PROFILE",
    "BUILTIN_FRONT_PACK",
    "BUILTIN_PARTICIPANT_PACK",
    "CLAUDE_SURFACE_PROFILE",
    "CODEX_SURFACE_PROFILE",
    "ENTRY_POINT_GROUP",
    "GENERIC_TIER_C_PROFILE",
    "OPENCODE_SURFACE_PROFILE",
    "PI_SURFACE_PROFILE",
    "LoadedPack",
    "PackError",
    "PackStore",
    "SurfaceRenderer",
    "cleanup_surface_dir",
    "diagnose_surface",
]
