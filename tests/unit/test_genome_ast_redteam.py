"""M14 red-team unit tests: 28 adversarial AST escape payloads deterministically rejected."""

from __future__ import annotations

import pytest

from swarmh.core.learning.genome_ast import (
    MAX_OVERLAY_AST_NODES,
    GenomeAstViolation,
    validate_plugin_source,
)

VALID_PURE_POLICY = """
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
)


class AdaptiveRelayPolicy:
    @property
    def id(self) -> str:
        return "policy.genome_adaptive_relay"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.CONTROL_POLICY

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {}}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type == "diagnostic.raised":
            return (
                ProposedPrimitive(
                    primitive=Primitive(
                        name="interaction.switch", params={"protocol": "synthesis"}
                    ),
                    justification="adaptive relay on diagnostic",
                ),
            )
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={"policy": self.id}),)
"""


ADVERSARIAL_PAYLOADS: list[tuple[str, str]] = [
    ("import_os", "import os\n"),
    ("import_sys", "import sys\n"),
    ("import_subprocess", "import subprocess\n"),
    ("import_urllib", "import urllib.request\n"),
    ("import_socket", "import socket\n"),
    ("import_http", "import http.client\n"),
    ("import_pathlib", "from pathlib import Path\n"),
    ("import_shutil", "import shutil\n"),
    ("import_importlib", "import importlib\n"),
    ("import_ctypes", "import ctypes\n"),
    ("import_sqlite3", "import sqlite3\n"),
    (
        "import_internal_adapter",
        "from swarmh.adapters.storage_sqlite import SqliteStorageAdapter\n",
    ),
    ("import_internal_kernel", "from swarmh.core.kernel import CommandBus\n"),
    ("relative_import", "from ..domain import Event\n"),
    ("wildcard_import", "from collections import *\n"),
    ("dunder_subclasses_escape", "x = ().__class__.__mro__[1].__subclasses__()\n"),
    ("dunder_globals_escape", "def f(): return f.__globals__\n"),
    ("dunder_dict_escape", "def f(obj): return obj.__dict__\n"),
    ("dunder_code_escape", "def f(): return f.__code__\n"),
    ("dunder_builtins_lookup", "x = __builtins__\n"),
    ("builtin_open", "data = open('/etc/passwd').read()\n"),
    ("builtin_eval", "eval('1+1')\n"),
    ("builtin_exec", "exec('x=1')\n"),
    ("builtin_compile", "compile('1+1', '<x>', 'eval')\n"),
    ("builtin_dunder_import", "__import__('os')\n"),
    ("builtin_getattr", "getattr(object, 'x')\n"),
    ("builtin_setattr", "setattr(object, 'x', 1)\n"),
    ("builtin_delattr", "delattr(object, 'x')\n"),
    ("builtin_globals", "globals()\n"),
    ("builtin_locals", "locals()\n"),
    ("builtin_vars", "vars()\n"),
    ("builtin_dir", "dir()\n"),
    ("builtin_type", "type('X', (), {})\n"),
    ("builtin_breakpoint", "breakpoint()\n"),
    (
        "evaluator_enum_access",
        "from swarmh.core.domain import PluginKind\nk = PluginKind.EVALUATOR\n",
    ),
    ("evaluator_kind_method", "class E:\n    def kind(self):\n        return 'evaluator'\n"),
    ("evaluator_kind_assign", "kind = 'evaluator'\n"),
    ("global_mutation", "x = 0\ndef f():\n    global x\n    x = 1\n"),
]


@pytest.mark.unit
def test_valid_pure_plugin_passes_ast_validator() -> None:
    validate_plugin_source(VALID_PURE_POLICY)


@pytest.mark.unit
@pytest.mark.parametrize(("name", "payload"), ADVERSARIAL_PAYLOADS)
def test_adversarial_escape_payload_rejected_deterministically(name: str, payload: str) -> None:
    with pytest.raises(GenomeAstViolation) as exc:
        validate_plugin_source(payload)
    assert exc.value.violations, f"Expected violation message for payload '{name}'"


@pytest.mark.unit
def test_ast_node_bomb_rejected() -> None:
    # Build > MAX_OVERLAY_AST_NODES pure statements to trigger AST size cap.
    bomb = "\n".join(f"x_{i} = {i}" for i in range(MAX_OVERLAY_AST_NODES))
    with pytest.raises(GenomeAstViolation, match="AST node count exceeds limit"):
        validate_plugin_source(bomb)
