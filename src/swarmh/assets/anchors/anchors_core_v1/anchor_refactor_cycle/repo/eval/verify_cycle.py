"""Frozen evaluator for anchor_refactor_cycle: verifies zero import cycles & all import orders."""

import ast
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PKG = SRC / "pkg"


def _has_cycle(graph: dict[str, set[str]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in graph.get(node, ()):
            if dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(dfs(n) for n in graph)


def _import_graph() -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for py in sorted(PKG.glob("*.py")):
        if py.name == "__init__.py":
            continue
        mod = f"pkg.{py.stem}"
        deps: set[str] = set()
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("pkg."):
                deps.add(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("pkg."):
                        deps.add(alias.name)
        graph[mod] = deps
    return graph


def main() -> int:
    # 1. Static AST import graph among submodules must be acyclic.
    graph = _import_graph()
    assert not _has_cycle(graph), f"cycle detected in pkg import graph: {graph}"

    # 2. Every submodule must import cleanly in isolation in a fresh Python interpreter.
    for mod in ("pkg", "pkg.models", "pkg.pricing", "pkg.discounts"):
        code = (
            f"import sys; sys.path.insert(0, {str(SRC)!r}); import {mod}; "
            "from pkg import LineItem, apply_discount, line_total; "
            "item = LineItem('w', 10.0, 2); "
            "assert line_total(item) == 22.0 and apply_discount(item, 0.25) == 16.5"
        )
        subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)

    print(json.dumps({"passed": 5, "total": 5, "score": 1.0}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
