"""M13 architecture guards: Front Agent boundaries, operator-only token binding, & pack assets."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from swarmh.adapters.surface import BUILTIN_FRONT_PACK, PackStore
from swarmh.core.daemon.front import (
    FALLBACK_PAIRING,
    PRIMARY_PAIRING,
    FrontAgentService,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "swarmh"


def _internal_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("swarmh."):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("swarmh."):
            found.append(node.module)
    return found


@pytest.mark.arch
def test_front_daemon_service_never_imports_clients() -> None:
    front_py = SRC / "core" / "daemon" / "front.py"
    imports = _internal_imports(front_py)
    offenders = [m for m in imports if m.startswith("swarmh.clients")]
    assert offenders == [], f"core/daemon/front.py must never import clients: {offenders}"


@pytest.mark.arch
def test_operator_front_mcp_imports_only_sdk_and_sibling_modules() -> None:
    op_dir = SRC / "clients" / "operator"
    offenders: list[str] = []
    for py_file in sorted(op_dir.rglob("*.py")):
        for mod in _internal_imports(py_file):
            if not mod.startswith(
                ("swarmh.sdk", "swarmh.clients.operator", "swarmh.clients.command_line")
            ):
                offenders.append(f"{py_file.name} imports {mod}")
    assert offenders == [], offenders


@pytest.mark.arch
def test_front_agent_binds_operator_token_and_ships_front_concierge_pack(tmp_path: Path) -> None:
    from swarmh.adapters.session_fake import FakeSessionAdapter

    assert PRIMARY_PAIRING.harness == "agy"
    assert PRIMARY_PAIRING.model == "neon"
    assert PRIMARY_PAIRING.effort == "medium"
    assert FALLBACK_PAIRING.harness == "opencode"
    assert FALLBACK_PAIRING.model == "openrouter/~deepseek/deepseek-flash-latest"

    store = PackStore(tmp_path / "state")
    listed = {p["id"]: p for p in store.list_packs()}
    assert BUILTIN_FRONT_PACK in listed
    assert listed[BUILTIN_FRONT_PACK]["source"] == "bundled"
    assert "swarmh_front" in listed[BUILTIN_FRONT_PACK]["mcp_servers"]

    svc = FrontAgentService(
        state_dir=tmp_path / "state",
        session_port=FakeSessionAdapter(),
        drivers={},
        pack_store=store,
    )
    env = svc._front_env()
    assert env["SWARMH_AUTH_FILE"] == "operator.token"
    assert env["SWARMH_TOKEN"] == "operator.token"
    assert "user.token" not in str(env)
