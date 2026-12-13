"""Pure domain value types for the primitive registry (arch_summary.md §8.3, §8.4)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.actor import ActorKind


class ParamType(StrEnum):
    """Supported parameter value types in primitives.yaml schemas."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    OBJECT = "object"
    ARRAY = "array"
    ANY = "any"


class PermissionRule(StrEnum):
    """Default permission disposition for an actor class on a primitive."""

    ALLOW = "allow"
    DENY = "deny"
    BY_MODE = "by_mode"


class PrimitiveCategory(StrEnum):
    """Catalogue groups matching arch_summary.md §8.3."""

    RUN = "run"
    OBJECTIVE = "objective"
    CONFIG = "config"
    AGENTS = "agents"
    HEALTH = "health"
    TOPOLOGY = "topology"
    INTERACTION = "interaction"
    DECISION = "decision"
    EVALUATION = "evaluation"
    SHARED_STATE = "shared_state"
    WORKSPACE = "workspace"
    GIT_TREES = "git_trees"
    HUMAN = "human"
    BUDGET = "budget"
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class ParamSchema:
    """Typed parameter specification inside a PrimitiveSpec."""

    name: str
    type: ParamType
    required: bool = False
    description: str = ""
    enum: tuple[Any, ...] = ()
    items_type: ParamType | None = None
    nullable: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "type": self.type.value,
            "required": self.required,
        }
        if self.description:
            data["description"] = self.description
        if self.enum:
            data["enum"] = list(self.enum)
        if self.items_type is not None:
            data["items_type"] = self.items_type.value
        if self.nullable:
            data["nullable"] = True
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParamSchema:
        raw_enum = data.get("enum", ())
        raw_items = data.get("items_type")
        return cls(
            name=str(data["name"]),
            type=ParamType(str(data["type"])),
            required=bool(data.get("required", False)),
            description=str(data.get("description", "")),
            enum=tuple(raw_enum) if raw_enum else (),
            items_type=ParamType(str(raw_items)) if raw_items is not None else None,
            nullable=bool(data.get("nullable", False)),
        )


def _freeze_permissions(
    perms: Mapping[ActorKind, PermissionRule],
) -> Mapping[ActorKind, PermissionRule]:
    return MappingProxyType(dict(perms))


@dataclass(frozen=True, slots=True)
class PrimitiveSpec:
    """Canonical typed definition of one swarm primitive loaded from primitives.yaml."""

    name: str
    category: PrimitiveCategory
    description: str
    params: tuple[ParamSchema, ...] = ()
    default_permissions: Mapping[ActorKind, PermissionRule] = field(
        default_factory=lambda: MappingProxyType({})
    )
    structural: bool = False
    internal_only: bool = False
    allowed_service_principals: tuple[str, ...] = ()
    lock_dimension: str | None = None
    policy_action: str | None = None
    read_only: bool = False
    allow_additional_params: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.default_permissions, MappingProxyType):
            object.__setattr__(
                self,
                "default_permissions",
                _freeze_permissions(self.default_permissions),
            )

    def param_map(self) -> Mapping[str, ParamSchema]:
        return MappingProxyType({p.name: p for p in self.params})

    def to_schema_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "category": self.category.value,
            "description": self.description,
            "params": [p.to_dict() for p in self.params],
            "default_permissions": {
                actor_kind.value: rule.value
                for actor_kind, rule in self.default_permissions.items()
            },
            "structural": self.structural,
            "internal_only": self.internal_only,
            "read_only": self.read_only,
            "allow_additional_params": self.allow_additional_params,
        }
        if self.allowed_service_principals:
            data["allowed_service_principals"] = list(self.allowed_service_principals)
        if self.lock_dimension is not None:
            data["lock_dimension"] = self.lock_dimension
        if self.policy_action is not None:
            data["policy_action"] = self.policy_action
        return data

    @classmethod
    def from_schema_dict(cls, data: Mapping[str, Any]) -> PrimitiveSpec:
        raw_params = data.get("params", ())
        params = tuple(ParamSchema.from_dict(p) for p in raw_params)
        raw_perms = data.get("default_permissions", {})
        perms = {ActorKind(str(k)): PermissionRule(str(v)) for k, v in raw_perms.items()}
        raw_principals = data.get("allowed_service_principals", ())
        lock_dim = data.get("lock_dimension")
        policy_act = data.get("policy_action")
        return cls(
            name=str(data["name"]),
            category=PrimitiveCategory(str(data["category"])),
            description=str(data.get("description", "")),
            params=params,
            default_permissions=perms,
            structural=bool(data.get("structural", False)),
            internal_only=bool(data.get("internal_only", False)),
            allowed_service_principals=tuple(str(p) for p in raw_principals),
            lock_dimension=str(lock_dim) if lock_dim is not None else None,
            policy_action=str(policy_act) if policy_act is not None else None,
            read_only=bool(data.get("read_only", False)),
            allow_additional_params=bool(data.get("allow_additional_params", False)),
        )


def tool_name(primitive: str) -> str:
    """Canonical MCP tool name for a dotted primitive name (`.` -> `_`)."""
    return primitive.replace(".", "_")


__all__ = [
    "ParamSchema",
    "ParamType",
    "PermissionRule",
    "PrimitiveCategory",
    "PrimitiveSpec",
    "tool_name",
]
