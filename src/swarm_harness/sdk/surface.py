"""Generated registry surface shipped with the SDK (M8-T2, arch §14/§15 rule 5).

`registry_surface.json` is `PrimitiveRegistry.export_schema()` written by
`scripts/generate_surfaces.py` (`task primitives:gen`) — the same document swarmd serves from
`registry.describe`. Every client surface is built from it: CLI subcommands and flags, the
cockpit command palette, help text. No client hard-codes a command list; the registry/surface
parity guard (`tests/arch/test_registry_parity.py`) fails when this file is stale.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

SURFACE_RESOURCE = "registry_surface.json"


@dataclass(frozen=True, slots=True)
class ParamSurface:
    name: str
    type: str
    required: bool = False
    description: str = ""
    enum: tuple[Any, ...] = ()
    items_type: str | None = None
    nullable: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParamSurface:
        return cls(
            name=str(data["name"]),
            type=str(data["type"]),
            required=bool(data.get("required", False)),
            description=str(data.get("description", "")),
            enum=tuple(data.get("enum", ())),
            items_type=str(data["items_type"]) if data.get("items_type") else None,
            nullable=bool(data.get("nullable", False)),
        )


@dataclass(frozen=True, slots=True)
class PrimitiveSurface:
    name: str
    category: str
    description: str
    params: tuple[ParamSurface, ...]
    structural: bool = False
    internal: bool = False
    read_only: bool = False
    allow_additional_params: bool = False
    policy_action: str | None = None
    lock_dimension: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrimitiveSurface:
        return cls(
            name=str(data["name"]),
            category=str(data["category"]),
            description=str(data.get("description", "")),
            params=tuple(ParamSurface.from_dict(p) for p in data.get("params", ())),
            structural=bool(data.get("structural", False)),
            internal=bool(data.get("internal_only", False)),
            read_only=bool(data.get("read_only", False)),
            allow_additional_params=bool(data.get("allow_additional_params", False)),
            policy_action=data.get("policy_action"),
            lock_dimension=data.get("lock_dimension"),
        )

    def param(self, name: str) -> ParamSurface | None:
        return next((p for p in self.params if p.name == name), None)


@dataclass(frozen=True, slots=True)
class RegistrySurface:
    version: int
    primitives: tuple[PrimitiveSurface, ...]

    @classmethod
    def from_schema(cls, data: Mapping[str, Any]) -> RegistrySurface:
        prims = tuple(PrimitiveSurface.from_dict(p) for p in data.get("primitives", ()))
        return cls(version=int(data.get("version", 1)), primitives=prims)

    def names(self) -> frozenset[str]:
        return frozenset(p.name for p in self.primitives)

    def get(self, name: str) -> PrimitiveSurface | None:
        return next((p for p in self.primitives if p.name == name), None)

    def public(self) -> tuple[PrimitiveSurface, ...]:
        """Primitives a client can call (internal service primitives excluded)."""
        return tuple(p for p in self.primitives if not p.internal)


@cache
def load_surface() -> RegistrySurface:
    raw = resources.files("swarm_harness.sdk").joinpath(SURFACE_RESOURCE).read_text("utf-8")
    return RegistrySurface.from_schema(json.loads(raw))


def render_surface_json(schema: Mapping[str, Any]) -> str:
    """Canonical text of `registry_surface.json` for a registry export (generator + guard)."""
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def coerce_param(param: ParamSurface, raw: str) -> Any:
    """Parse a user-typed string into the registry param type (CLI flags, cockpit palette).

    Objects and arrays take JSON; arrays of scalars also take `a,b,c`. Raises `ValueError`.
    """
    if param.nullable and raw == "null":
        return None
    try:
        return _coerce(param.type, param.items_type, raw)
    except ValueError as exc:  # json.JSONDecodeError is a ValueError
        msg = f"{param.name}: expected {param.type}, got {raw!r}"
        raise ValueError(msg) from exc


def _coerce(kind: str, items_type: str | None, raw: str) -> Any:
    if kind == "string":
        return raw
    if kind == "integer":
        return int(raw)
    if kind == "number":
        value = float(raw)
        return int(value) if value.is_integer() and "." not in raw else value
    if kind == "boolean":
        lowered = raw.lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
        raise ValueError(raw)
    if kind == "object":
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError(raw)
        return value
    if kind == "array":
        if raw.lstrip().startswith("["):
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError(raw)
            return parsed
        if items_type in {None, "object", "array", "any"}:
            raise ValueError(raw)
        return [_coerce(items_type or "string", None, part.strip()) for part in raw.split(",")]
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def param_usage(param: ParamSurface) -> str:
    kind = param.type
    if param.type == "array" and param.items_type:
        kind = f"array<{param.items_type}>"
    if param.enum:
        kind = "|".join(str(v) for v in param.enum)
    flag = f"--{param.name.replace('_', '-')} {kind.upper() if not param.enum else kind}"
    return flag if param.required else f"[{flag}]"


def primitive_help(prim: PrimitiveSurface) -> str:
    """Help text for one primitive (CLI `swarm help <primitive>`, cockpit palette)."""
    tags = [t for t, on in (("structural", prim.structural), ("read-only", prim.read_only)) if on]
    if prim.internal:
        tags.append("internal: service principals only")
    if prim.lock_dimension:
        tags.append(f"lockable: {prim.lock_dimension}")
    header = f"{prim.name} — {prim.description}"
    lines = [header + (f" ({', '.join(tags)})" if tags else "")]
    usage = " ".join(param_usage(p) for p in prim.params)
    lines.append(f"  usage: swarm {prim.name} --run RUN_ID {usage}".rstrip())
    for p in prim.params:
        detail = p.description or ""
        lines.append(
            f"    --{p.name.replace('_', '-'):<26} {p.type}{' (required)' if p.required else ''}"
            + (f"  {detail}" if detail else "")
        )
    return "\n".join(lines)


def overview_help(surface: RegistrySurface | None = None) -> str:
    """One line per primitive, grouped by category (CLI `swarm help`)."""
    surface = surface if surface is not None else load_surface()
    lines = [f"Primitives (registry v{surface.version}):"]
    for category in sorted({p.category for p in surface.primitives}):
        lines.append(f"  [{category}]")
        for p in sorted(
            (p for p in surface.primitives if p.category == category), key=lambda p: p.name
        ):
            lines.append(f"    {p.name:<24} {p.description}")
    return "\n".join(lines)


__all__ = [
    "SURFACE_RESOURCE",
    "ParamSurface",
    "PrimitiveSurface",
    "RegistrySurface",
    "coerce_param",
    "load_surface",
    "overview_help",
    "param_usage",
    "primitive_help",
    "render_surface_json",
]
