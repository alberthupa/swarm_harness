"""Pure AST sandbox validator for Option-B SwarmGenome Python plugin overlays (M14, ADR 0026).

Enforces static safety before any generated plugin file is ever executed in the networkless
RLIMIT subprocess conformance harness:
- Imports restricted strictly to `swarmh.core.domain` (and submodules) plus pure stdlib whitelist
  `{collections, dataclasses, enum, functools, itertools, math, operator, re, statistics, typing,
  types}` (plus `from __future__ import annotations`).
- `PluginKind.EVALUATOR` is strictly forbidden (evaluators are frozen outside RSI).
- Forbidden builtins (`open`, `eval`, `exec`, `compile`, `__import__`, `getattr`, `setattr`,
  `delattr`, `globals`, `locals`, `vars`, `dir`, `type`, `breakpoint`) are rejected on any name
  or call reference.
- Any attribute access whose attribute name starts OR ends with `__` is rejected (closing
  `__class__`, `__mro__`, `__subclasses__`, `__globals__`, `__builtins__`, `__dict__` escapes).
- Total AST node count is strictly bounded (`<= 2500` by default) to reject AST bombs.

Pure stdlib only (`ast`); zero I/O, zero side effects.
"""

from __future__ import annotations

import ast

MAX_OVERLAY_AST_NODES = 2500

ALLOWED_STDLIB_IMPORTS: frozenset[str] = frozenset(
    {
        "collections",
        "dataclasses",
        "enum",
        "functools",
        "itertools",
        "math",
        "operator",
        "re",
        "statistics",
        "typing",
        "types",
    }
)

FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "eval",
        "exec",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "breakpoint",
        "input",
        "memoryview",
    }
)

_ALLOWED_DUNDER_NAMES: frozenset[str] = frozenset({"__all__"})


class GenomeAstViolation(ValueError):  # noqa: N818
    """Raised when an Option-B Python plugin overlay fails static AST validation."""

    def __init__(self, violations: tuple[str, ...] | list[str]) -> None:
        self.violations: tuple[str, ...] = tuple(str(v) for v in violations)
        super().__init__("; ".join(self.violations))


def _is_allowed_module(module_name: str) -> bool:
    if module_name == "swarmh.core.domain" or module_name.startswith("swarmh.core.domain."):
        return True
    top = module_name.split(".", 1)[0]
    return top in ALLOWED_STDLIB_IMPORTS


def inspect_plugin_source(
    source: str,
    *,
    max_nodes: int = MAX_OVERLAY_AST_NODES,
) -> tuple[str, ...]:
    """Return all AST safety violations found in `source` (empty tuple when clean)."""
    if not isinstance(source, str) or not source.strip():
        return ("overlay source must be a non-empty Python string",)
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        return (f"syntax error at line {exc.lineno}: {exc.msg}",)

    violations: list[str] = []
    node_count = 0

    for node in ast.walk(tree):
        node_count += 1
        if node_count > max_nodes:
            violations.append(f"AST node count exceeds limit of {max_nodes}")
            return tuple(violations)

        # 1. Imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_module(alias.name):
                    violations.append(f"line {node.lineno}: forbidden import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0:
                violations.append(f"line {node.lineno}: relative imports are forbidden")
                continue
            mod = node.module or ""
            if mod == "__future__":
                for alias in node.names:
                    if alias.name != "annotations":
                        violations.append(
                            f"line {node.lineno}: forbidden __future__ import '{alias.name}'"
                        )
            elif not _is_allowed_module(mod):
                violations.append(f"line {node.lineno}: forbidden import from '{mod}'")
            for alias in node.names:
                if alias.name == "*":
                    violations.append(f"line {node.lineno}: wildcard import '*' is forbidden")
                elif alias.name.startswith("__") or alias.name.endswith("__"):
                    violations.append(
                        f"line {node.lineno}: dunder import '{alias.name}' is forbidden"
                    )

        # 2. Forbidden builtins & dunder name lookups
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                violations.append(f"line {node.lineno}: forbidden builtin/name '{node.id}'")
            elif (
                node.id.startswith("__") or node.id.endswith("__")
            ) and node.id not in _ALLOWED_DUNDER_NAMES:
                violations.append(f"line {node.lineno}: forbidden dunder name '{node.id}'")

        # 3. Attribute accesses (blocks __class__, __mro__, __subclasses__, __globals__, etc.
        #    AND PluginKind.EVALUATOR)
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr.endswith("__"):
                violations.append(f"line {node.lineno}: forbidden dunder attribute '.{node.attr}'")
            if node.attr == "EVALUATOR":
                violations.append(
                    f"line {node.lineno}: PluginKind.EVALUATOR is forbidden in RSI overlays"
                )

        # 4. Global statement (forbid mutating module globals)
        elif isinstance(node, ast.Global):
            violations.append(f"line {node.lineno}: 'global' statement is forbidden")

        # 5. Direct check against returning/declaring evaluator kind via string literal
        elif isinstance(node, ast.FunctionDef) and node.name == "kind":
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Constant)
                    and isinstance(child.value, str)
                    and child.value.strip().lower() == "evaluator"
                ):
                    violations.append(
                        f"line {child.lineno}: evaluator plugin kind is forbidden in RSI overlays"
                    )
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "kind"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and node.value.value.strip().lower() == "evaluator"
                ):
                    violations.append(
                        f"line {node.lineno}: evaluator plugin kind is forbidden in RSI overlays"
                    )

    return tuple(violations)


def validate_plugin_source(
    source: str,
    *,
    max_nodes: int = MAX_OVERLAY_AST_NODES,
) -> None:
    """Validate `source` against the Option-B AST whitelist or raise `GenomeAstViolation`."""
    violations = inspect_plugin_source(source, max_nodes=max_nodes)
    if violations:
        raise GenomeAstViolation(violations)


__all__ = [
    "ALLOWED_STDLIB_IMPORTS",
    "FORBIDDEN_NAMES",
    "MAX_OVERLAY_AST_NODES",
    "GenomeAstViolation",
    "inspect_plugin_source",
    "validate_plugin_source",
]
