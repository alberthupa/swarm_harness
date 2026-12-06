"""Architecture guard stub for registry/surface parity (M1 stub; CLI/MCP/TUI added in M8)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.generate_primitive_types import render_generated_primitives
from swarm_harness.core.domain import (
    ALL_PRIMITIVE_NAMES,
    INTERNAL_PRIMITIVE_NAMES,
    PRIMITIVE_PARAM_TYPES,
    ActorKind,
    PermissionRule,
    PrimitiveCategory,
    PrimitiveName,
    PrimitiveSpec,
)
from swarm_harness.core.kernel.registry import PrimitiveRegistry, load_primitive_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATED_TYPES_PATH = (
    REPO_ROOT / "src" / "swarm_harness" / "core" / "domain" / "generated_primitives.py"
)


def _check_surface_parity(
    registry: PrimitiveRegistry,
    surface_names: frozenset[str],
    *,
    surface_label: str,
) -> list[str]:
    expected = registry.names()
    missing = sorted(expected - surface_names)
    extra = sorted(surface_names - expected)
    errors: list[str] = []
    if missing:
        errors.append(f"{surface_label} missing primitives: {missing}")
    if extra:
        errors.append(f"{surface_label} has unregistered primitives: {extra}")
    return errors


@pytest.mark.arch
def test_generated_primitive_types_are_in_sync_with_primitives_yaml() -> None:
    registry = load_primitive_registry()
    expected_source = render_generated_primitives(registry)
    actual_source = GENERATED_TYPES_PATH.read_text(encoding="utf-8")
    assert actual_source == expected_source, (
        "core/domain/generated_primitives.py is out of sync with primitives.yaml; "
        "run `task primitives:gen`."
    )

    assert (
        _check_surface_parity(registry, ALL_PRIMITIVE_NAMES, surface_label="ALL_PRIMITIVE_NAMES")
        == []
    )
    assert (
        _check_surface_parity(
            registry,
            frozenset(m.value for m in PrimitiveName),
            surface_label="PrimitiveName",
        )
        == []
    )
    assert (
        _check_surface_parity(
            registry,
            frozenset(PRIMITIVE_PARAM_TYPES.keys()),
            surface_label="PRIMITIVE_PARAM_TYPES",
        )
        == []
    )
    assert registry.internal_primitives() == INTERNAL_PRIMITIVE_NAMES


@pytest.mark.arch
def test_registry_parity_guard_detects_unwired_primitive() -> None:
    registry = load_primitive_registry()
    extended_specs = {spec.name: spec for spec in registry.all_specs()}
    extended_specs["custom.unwired"] = PrimitiveSpec(
        name="custom.unwired",
        category=PrimitiveCategory.RUN,
        description="Unwired test primitive",
        default_permissions={kind: PermissionRule.DENY for kind in ActorKind},
    )
    extended_registry = PrimitiveRegistry(extended_specs, version=registry.version)

    errors = _check_surface_parity(
        extended_registry,
        ALL_PRIMITIVE_NAMES,
        surface_label="generated_primitives",
    )
    assert len(errors) == 1
    assert "custom.unwired" in errors[0]
