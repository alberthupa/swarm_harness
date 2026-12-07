"""Registry/surface parity guard (M1 stub; enforced across CLI/MCP/help/docs/palette in M8-T2)."""

from __future__ import annotations

import argparse
import ast
from pathlib import Path

import pytest

from scripts.generate_primitive_types import render_generated_primitives
from scripts.generate_surfaces import render_reference_doc, render_surface
from swarm_harness.clients.cli.main import CONVENIENCE_COMMANDS, build_parser
from swarm_harness.clients.command_line import SHORTCUTS, complete
from swarm_harness.core.api import McpMapping, tool_name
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
from swarm_harness.sdk.surface import RegistrySurface, load_surface, overview_help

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


# ---------------------------------------------------------------------------------------------
# M8-T2: full registry/surface parity across CLI, MCP, help text, docs, and the cockpit palette.
# ---------------------------------------------------------------------------------------------

SURFACE_JSON_PATH = REPO_ROOT / "src" / "swarm_harness" / "sdk" / "registry_surface.json"
REFERENCE_DOC_PATH = REPO_ROOT / "docs" / "reference" / "primitives.md"


def _cli_subcommands(surface: RegistrySurface) -> frozenset[str]:
    parser = build_parser(surface)
    actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert len(actions) == 1
    return frozenset(actions[0].choices)


def surface_parity_errors(registry: PrimitiveRegistry) -> list[str]:
    """Every surface a client or MCP host sees must list exactly the registry's primitives."""
    errors: list[str] = []
    if render_surface(registry) != SURFACE_JSON_PATH.read_text(encoding="utf-8"):
        errors.append("sdk/registry_surface.json is stale; run `task primitives:gen`")
    if render_reference_doc(registry) != REFERENCE_DOC_PATH.read_text(encoding="utf-8"):
        errors.append("docs/reference/primitives.md is stale; run `task primitives:gen`")

    shipped = load_surface()
    errors += _check_surface_parity(registry, shipped.names(), surface_label="SDK surface")
    cli = _cli_subcommands(shipped) - frozenset(CONVENIENCE_COMMANDS)
    errors += _check_surface_parity(registry, cli, surface_label="CLI subcommands")
    help_text = overview_help(shipped)
    in_help = frozenset(name for name in registry.names() if f" {name} " in help_text)
    errors += _check_surface_parity(registry, in_help, surface_label="CLI help")
    doc = REFERENCE_DOC_PATH.read_text(encoding="utf-8")
    in_doc = frozenset(name for name in registry.names() if f"### `{name}`" in doc)
    errors += _check_surface_parity(registry, in_doc, surface_label="reference doc")

    public = registry.names() - registry.internal_primitives()
    mcp = McpMapping(load_primitive_registry())
    mcp_prims = frozenset(t["title"] for t in mcp.tools())
    for label, names in (
        ("MCP tools", mcp_prims),
        ("cockpit palette", frozenset(complete("", shipped)) - frozenset(SHORTCUTS)),
    ):
        missing = sorted(public - names)
        extra = sorted(names - public)
        if missing:
            errors.append(f"{label} missing primitives: {missing}")
        if extra:
            errors.append(f"{label} has unregistered primitives: {extra}")
    return errors


@pytest.mark.arch
def test_every_registry_primitive_is_on_every_client_surface() -> None:
    assert surface_parity_errors(load_primitive_registry()) == []


@pytest.mark.arch
def test_mcp_tool_names_round_trip_to_primitives() -> None:
    registry = load_primitive_registry()
    mcp = McpMapping(registry)
    for tool in mcp.tools():
        assert mcp.primitive_for_tool(tool["name"]) == tool["title"]
        assert tool["name"] == tool_name(tool["title"])
        spec = registry.require(tool["title"])
        params = tool["inputSchema"]["properties"]["params"]
        assert set(params["properties"]) == {p.name for p in spec.params}
        assert set(params.get("required", ())) == {p.name for p in spec.params if p.required}


@pytest.mark.arch
def test_adding_a_primitive_without_regenerating_surfaces_fails() -> None:
    registry = load_primitive_registry()
    specs = {spec.name: spec for spec in registry.all_specs()}
    specs["custom.unwired"] = PrimitiveSpec(
        name="custom.unwired",
        category=PrimitiveCategory.RUN,
        description="Unwired test primitive",
        default_permissions={kind: PermissionRule.DENY for kind in ActorKind},
    )
    errors = surface_parity_errors(PrimitiveRegistry(specs, version=registry.version))
    joined = "\n".join(errors)
    assert "registry_surface.json is stale" in joined
    assert "primitives.md is stale" in joined
    for label in ("SDK surface", "CLI subcommands", "CLI help", "reference doc"):
        assert f"{label} missing primitives: ['custom.unwired']" in joined


@pytest.mark.arch
def test_clients_hard_code_no_primitive_list() -> None:
    """Rule 5 (arch §15): a client module may name a primitive only as data it passes on."""
    clients = REPO_ROOT / "src" / "swarm_harness" / "clients"
    names = load_primitive_registry().names()
    offenders: list[str] = []
    for py in sorted(clients.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                literal = {
                    e.value
                    for e in node.elts
                    if isinstance(e, ast.Constant) and isinstance(e.value, str)
                }
                if len(literal & names) >= 3:
                    offenders.append(f"{py.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == [], f"hard-coded primitive lists in clients: {offenders}"
