"""Primitive registry loader backed by primitives.yaml (arch_summary.md §8.3, M1-T1)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from swarm_harness.core.domain.actor import ActorKind
from swarm_harness.core.domain.errors import UnknownPrimitiveError
from swarm_harness.core.domain.registry import (
    ParamSchema,
    ParamType,
    PermissionRule,
    PrimitiveCategory,
    PrimitiveSpec,
)


def default_primitives_yaml_path() -> Path:
    """Locate primitives.yaml at the repository root or bundled inside the package."""
    package_copy = Path(__file__).resolve().parents[2] / "primitives.yaml"
    if package_copy.is_file():
        return package_copy
    repo_root = Path(__file__).resolve().parents[4] / "primitives.yaml"
    if repo_root.is_file():
        return repo_root
    msg = f"primitives.yaml not found at {repo_root} or {package_copy}"
    raise FileNotFoundError(msg)


class PrimitiveRegistry:
    """Immutable in-memory index of registered primitives loaded from primitives.yaml."""

    def __init__(self, specs: Mapping[str, PrimitiveSpec], *, version: int = 1) -> None:
        self._version = version
        self._specs: Mapping[str, PrimitiveSpec] = MappingProxyType(dict(specs))

    @property
    def version(self) -> int:
        return self._version

    def __len__(self) -> int:
        return len(self._specs)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._specs

    def get(self, name: str) -> PrimitiveSpec | None:
        return self._specs.get(name)

    def require(self, name: str) -> PrimitiveSpec:
        spec = self._specs.get(name)
        if spec is None:
            raise UnknownPrimitiveError(name)
        return spec

    def names(self) -> frozenset[str]:
        return frozenset(self._specs.keys())

    def all_specs(self) -> tuple[PrimitiveSpec, ...]:
        return tuple(self._specs.values())

    def by_category(self, category: PrimitiveCategory) -> tuple[PrimitiveSpec, ...]:
        return tuple(spec for spec in self._specs.values() if spec.category is category)

    def internal_primitives(self) -> frozenset[str]:
        return frozenset(name for name, spec in self._specs.items() if spec.internal_only)

    def export_schema(self) -> dict[str, Any]:
        return {
            "version": self._version,
            "primitives": [spec.to_schema_dict() for spec in self._specs.values()],
        }

    @classmethod
    def from_schema_dict(cls, data: Mapping[str, Any]) -> PrimitiveRegistry:
        version = int(data.get("version", 1))
        raw_primitives = data.get("primitives")
        if not isinstance(raw_primitives, list):
            msg = "Registry schema must contain a 'primitives' list"
            raise ValueError(msg)

        specs: dict[str, PrimitiveSpec] = {}
        for item in raw_primitives:
            if not isinstance(item, Mapping):
                msg = "Each primitive definition must be a mapping"
                raise ValueError(msg)
            spec = _parse_primitive_spec(item)
            if spec.name in specs:
                msg = f"Duplicate primitive definition: '{spec.name}'"
                raise ValueError(msg)
            specs[spec.name] = spec

        return cls(specs, version=version)


def _parse_primitive_spec(raw: Mapping[str, Any]) -> PrimitiveSpec:
    name = str(raw["name"]).strip()
    if not name:
        msg = "Primitive name must be a non-empty string"
        raise ValueError(msg)

    category = PrimitiveCategory(str(raw["category"]))
    description = str(raw.get("description", ""))

    raw_params = raw.get("params") or []
    if not isinstance(raw_params, list):
        msg = f"Primitive '{name}' params must be a list"
        raise ValueError(msg)

    seen_params: set[str] = set()
    params: list[ParamSchema] = []
    for p in raw_params:
        if not isinstance(p, Mapping):
            msg = f"Primitive '{name}' param entry must be a mapping"
            raise ValueError(msg)
        pname = str(p["name"]).strip()
        if not pname or pname in seen_params:
            msg = f"Primitive '{name}' has invalid or duplicate param '{pname}'"
            raise ValueError(msg)
        seen_params.add(pname)
        raw_items = p.get("items_type")
        raw_enum = p.get("enum") or ()
        params.append(
            ParamSchema(
                name=pname,
                type=ParamType(str(p["type"])),
                required=bool(p.get("required", False)),
                description=str(p.get("description", "")),
                enum=tuple(raw_enum),
                items_type=ParamType(str(raw_items)) if raw_items is not None else None,
                nullable=bool(p.get("nullable", False)),
            )
        )

    raw_perms = raw.get("default_permissions")
    if not isinstance(raw_perms, Mapping):
        msg = f"Primitive '{name}' must define 'default_permissions'"
        raise ValueError(msg)

    permissions: dict[ActorKind, PermissionRule] = {}
    for actor_key, rule_val in raw_perms.items():
        permissions[ActorKind(str(actor_key))] = PermissionRule(str(rule_val))

    for actor_kind in ActorKind:
        if actor_kind not in permissions:
            msg = f"Primitive '{name}' missing default_permissions entry for '{actor_kind.value}'"
            raise ValueError(msg)

    raw_principals = raw.get("allowed_service_principals") or ()
    allowed_principals = tuple(str(p).strip() for p in raw_principals if str(p).strip())
    internal_only = bool(raw.get("internal_only", False))
    if internal_only and not allowed_principals:
        msg = (
            f"Internal primitive '{name}' must bind at least one corresponding service principal "
            "in 'allowed_service_principals' (arch_summary.md §8.3)"
        )
        raise ValueError(msg)
    lock_dim = raw.get("lock_dimension")
    policy_act = raw.get("policy_action")

    return PrimitiveSpec(
        name=name,
        category=category,
        description=description,
        params=tuple(params),
        default_permissions=permissions,
        structural=bool(raw.get("structural", False)),
        internal_only=internal_only,
        allowed_service_principals=allowed_principals,
        lock_dimension=str(lock_dim) if lock_dim is not None else None,
        policy_action=str(policy_act) if policy_act is not None else None,
        read_only=bool(raw.get("read_only", False)),
        allow_additional_params=bool(raw.get("allow_additional_params", False)),
    )


def load_primitive_registry(path: Path | None = None) -> PrimitiveRegistry:
    """Load and validate the primitive registry from a YAML file (defaults to primitives.yaml)."""
    resolved = path if path is not None else default_primitives_yaml_path()
    raw_text = resolved.read_text(encoding="utf-8")
    loaded: Any = yaml.safe_load(raw_text)
    if not isinstance(loaded, Mapping):
        msg = f"Invalid primitives YAML root in {resolved}: expected mapping"
        raise ValueError(msg)
    return PrimitiveRegistry.from_schema_dict(loaded)


__all__ = [
    "PrimitiveRegistry",
    "default_primitives_yaml_path",
    "load_primitive_registry",
]
