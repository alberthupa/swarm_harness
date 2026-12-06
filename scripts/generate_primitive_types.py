"""Generate typed Python primitive definitions from primitives.yaml (M1-T1)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from swarm_harness.core.domain.registry import ParamSchema, ParamType, PrimitiveSpec
from swarm_harness.core.kernel.registry import PrimitiveRegistry, load_primitive_registry

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_YAML = REPO_ROOT / "primitives.yaml"
DEFAULT_OUTPUT = REPO_ROOT / "src" / "swarm_harness" / "core" / "domain" / "generated_primitives.py"


def _to_pascal_case(primitive_name: str) -> str:
    parts = [p for p in re.split(r"[._-]+", primitive_name) if p]
    return "".join(part.capitalize() for part in parts)


def _to_enum_member(primitive_name: str) -> str:
    return re.sub(r"[.-]+", "_", primitive_name).upper()


def _python_type_for_param(param: ParamSchema) -> str:
    base = _base_type(param.type, param.items_type)
    if param.nullable:
        return f"{base} | None"
    return base


def _base_type(param_type: ParamType, items_type: ParamType | None) -> str:
    if param_type is ParamType.STRING:
        return "str"
    if param_type is ParamType.INTEGER:
        return "int"
    if param_type is ParamType.NUMBER:
        return "int | float"
    if param_type is ParamType.BOOLEAN:
        return "bool"
    if param_type is ParamType.OBJECT:
        return "dict[str, Any]"
    if param_type is ParamType.ARRAY:
        item_t = _base_type(items_type, None) if items_type is not None else "Any"
        return f"list[{item_t}]"
    return "Any"


def _render_params_typeddict(spec: PrimitiveSpec) -> tuple[str, str]:
    cls_name = f"{_to_pascal_case(spec.name)}Params"
    required_params = [p for p in spec.params if p.required]
    optional_params = [p for p in spec.params if not p.required]

    lines: list[str] = [f"class {cls_name}(TypedDict, total=False):"]
    if not required_params and not optional_params:
        lines.append("    pass")
    else:
        for param in required_params:
            py_type = _python_type_for_param(param)
            lines.append(f"    {param.name}: Required[{py_type}]")
        for param in optional_params:
            py_type = _python_type_for_param(param)
            lines.append(f"    {param.name}: NotRequired[{py_type}]")
    return cls_name, "\n".join(lines)


def render_generated_primitives(registry: PrimitiveRegistry) -> str:
    """Render deterministic, ruff-clean Python source from a PrimitiveRegistry."""
    specs = registry.all_specs()
    enum_lines: list[str] = [
        "class PrimitiveName(StrEnum):",
        '    """Canonical primitive identifiers generated from primitives.yaml."""',
        "",
    ]
    for spec in specs:
        member = _to_enum_member(spec.name)
        enum_lines.append(f'    {member} = "{spec.name}"')

    td_blocks: list[str] = []
    param_map_entries: list[str] = []
    exports: list[str] = [
        "ALL_PRIMITIVE_NAMES",
        "INTERNAL_PRIMITIVE_NAMES",
        "PRIMITIVE_PARAM_TYPES",
        "PRIMITIVE_REGISTRY_VERSION",
        "PrimitiveName",
    ]
    for spec in specs:
        cls_name, block = _render_params_typeddict(spec)
        td_blocks.append(block)
        param_map_entries.append(f'        "{spec.name}": {cls_name},')
        exports.append(cls_name)

    internal_names = sorted(registry.internal_primitives())
    internal_lines = [f'        "{name}",' for name in internal_names]
    all_name_lines = [f'        "{spec.name}",' for spec in specs]
    const_exports = sorted(sym for sym in exports if sym.isupper())
    other_exports = sorted(sym for sym in exports if not sym.isupper())
    export_lines = [f'    "{sym}",' for sym in (*const_exports, *other_exports)]

    header = "\n".join(
        [
            '"""AUTO-GENERATED from primitives.yaml by scripts/generate_primitive_types.py.',
            "",
            "Do not edit manually; run `task primitives:gen` after updating primitives.yaml.",
            '"""',
            "",
            "from __future__ import annotations",
            "",
            "from collections.abc import Mapping",
            "from enum import StrEnum",
            "from types import MappingProxyType",
            "from typing import Any, NotRequired, Required, TypedDict",
            "",
            f"PRIMITIVE_REGISTRY_VERSION = {registry.version}",
        ]
    )

    body_parts: list[str] = [header, "\n".join(enum_lines), *td_blocks]

    all_names_block = "\n".join(
        [
            "ALL_PRIMITIVE_NAMES: frozenset[str] = frozenset(",
            "    {",
            *all_name_lines,
            "    }",
            ")",
        ]
    )
    internal_block = "\n".join(
        [
            "INTERNAL_PRIMITIVE_NAMES: frozenset[str] = frozenset(",
            "    {",
            *internal_lines,
            "    }",
            ")",
        ]
    )
    param_map_block = "\n".join(
        [
            "PRIMITIVE_PARAM_TYPES: Mapping[str, type[Any]] = MappingProxyType(",
            "    {",
            *param_map_entries,
            "    }",
            ")",
        ]
    )
    all_block = "\n".join(
        [
            "__all__ = [",
            *export_lines,
            "]",
        ]
    )

    body_parts.extend([all_names_block, internal_block, param_map_block, all_block])
    return "\n\n\n".join(body_parts) + "\n"


def generate_file(yaml_path: Path = DEFAULT_YAML, output_path: Path = DEFAULT_OUTPUT) -> str:
    """Load primitives.yaml, generate Python types, and write them to output_path."""
    registry = load_primitive_registry(yaml_path)
    rendered = render_generated_primitives(registry)
    output_path.write_text(rendered, encoding="utf-8")
    return rendered


def main(argv: list[str]) -> int:
    check_only = "--check" in argv[1:]
    registry = load_primitive_registry(DEFAULT_YAML)
    rendered = render_generated_primitives(registry)
    if check_only:
        existing = DEFAULT_OUTPUT.read_text(encoding="utf-8") if DEFAULT_OUTPUT.is_file() else ""
        if existing != rendered:
            print(
                f"{DEFAULT_OUTPUT} is out of date with {DEFAULT_YAML}. Run `task primitives:gen`.",
                file=sys.stderr,
            )
            return 1
        print(f"{DEFAULT_OUTPUT} is up to date ({len(registry)} primitives).")
        return 0

    DEFAULT_OUTPUT.write_text(rendered, encoding="utf-8")
    print(f"Generated {DEFAULT_OUTPUT} ({len(registry)} primitives).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
