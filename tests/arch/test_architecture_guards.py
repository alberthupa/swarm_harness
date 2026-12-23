"""Executable architecture guards and programmatic negative tests (M0-T4)."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DOMAIN_DIR = REPO_ROOT / "src" / "swarmh" / "core" / "domain"

FORBIDDEN_DOMAIN_TOP_LEVEL_IMPORTS: frozenset[str] = frozenset(
    {
        # Session harness / process / socket I/O
        "hc",
        "herdr",
        "herdr_core",
        "subprocess",
        "socket",
        "pty",
        # Database drivers & ORMs
        "sqlite3",
        "aiosqlite",
        "sqlalchemy",
        "psycopg",
        "psycopg2",
        "pymongo",
        "duckdb",
        "mysql",
        "pymysql",
        # HTTP / RPC / network clients
        "urllib",
        "http",
        "httpx",
        "requests",
        "aiohttp",
        "websockets",
        "grpc",
        # UI toolkits
        "textual",
        "rich",
        "curses",
        "tkinter",
        "prompt_toolkit",
        "urwid",
        "pytermgui",
    }
)


def find_forbidden_domain_imports(directory: Path) -> list[str]:
    """Scan Python files under `directory` and return any forbidden external imports."""
    violations: list[str] = []
    for py_file in sorted(directory.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_level = alias.name.split(".")[0]
                    if top_level in FORBIDDEN_DOMAIN_TOP_LEVEL_IMPORTS:
                        violations.append(f"{py_file.name}:{node.lineno} imports '{alias.name}'")
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                top_level = node.module.split(".")[0]
                if top_level in FORBIDDEN_DOMAIN_TOP_LEVEL_IMPORTS:
                    violations.append(f"{py_file.name}:{node.lineno} imports from '{node.module}'")
    return violations


def _run_import_linter_on_copy(
    tmp_path: Path,
    relative_target: str,
    injected_code: str,
) -> subprocess.CompletedProcess[str]:
    """Copy the real package + .importlinter into tmp_path, inject code, and run lint-imports."""
    src_copy = tmp_path / "src" / "swarmh"
    shutil.copytree(REPO_ROOT / "src" / "swarmh", src_copy)
    shutil.copy2(REPO_ROOT / ".importlinter", tmp_path / ".importlinter")

    target_file = src_copy / relative_target
    target_file.write_text(injected_code, encoding="utf-8")

    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    new_src = str(tmp_path / "src")
    env["PYTHONPATH"] = (
        f"{new_src}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else new_src
    )

    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from importlinter.cli import lint_imports_command; lint_imports_command()",
            str(tmp_path / ".importlinter"),
            "--no-cache",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.arch
def test_domain_has_no_forbidden_external_imports() -> None:
    violations = find_forbidden_domain_imports(DOMAIN_DIR)
    assert violations == [], f"Forbidden imports found in core/domain: {violations}"


@pytest.mark.arch
def test_ast_guard_catches_forbidden_domain_imports(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad_domain_module.py"
    bad_file.write_text(
        "import sqlite3\nimport hc\nfrom httpx import Client\nfrom textual.app import App\n",
        encoding="utf-8",
    )
    violations = find_forbidden_domain_imports(tmp_path)
    assert len(violations) == 4
    joined = "\n".join(violations)
    assert "sqlite3" in joined
    assert "hc" in joined
    assert "httpx" in joined
    assert "textual" in joined


@pytest.mark.arch
@pytest.mark.parametrize(
    ("relative_target", "injected_code", "expected_contract"),
    [
        (
            "core/domain/_bad_import.py",
            "import swarmh.adapters.session_hc\n",
            "Domain imports nothing internal",
        ),
        (
            "core/planes/execution/_bad_cross_plane.py",
            "import swarmh.core.planes.control\n",
            "Planes are isolated from each other",
        ),
        (
            "core/kernel/_bad_daemon_import.py",
            "import swarmh.core.daemon\n",
            "Nothing imports the daemon composition root",
        ),
        (
            "clients/cli/_bad_core_import.py",
            "import swarmh.core.kernel\n",
            "Clients communicate via wire protocol only",
        ),
        (
            "core/domain/_bad_db_import.py",
            "import sqlite3\n",
            "Domain never imports tech dependencies",
        ),
        (
            "core/planes/execution/_bad_plugin_import.py",
            "import swarmh.plugins.interaction\n",
            "Planes import only kernel and domain internally",
        ),
        (
            "plugins/interaction/_bad_cross_plugin.py",
            "import swarmh.plugins.topology\n",
            "Dimension plugins are mutually independent",
        ),
        (
            "core/planes/control/_bad_eval_import.py",
            "import swarmh.core.planes.evaluation\n",
            "Planes are isolated from each other",
        ),
        (
            "core/planes/evaluation/_bad_control_import.py",
            "import swarmh.core.planes.control\n",
            "Planes are isolated from each other",
        ),
        (
            "plugins/decision/_bad_policy_import.py",
            "import swarmh.plugins.policy\n",
            "Dimension plugins are mutually independent",
        ),
        (
            "adapters/evaluator_shell/_bad_fake_import.py",
            "import swarmh.adapters.evaluator_fake\n",
            "Concrete adapters are independent leaves",
        ),
        (
            "adapters/evaluator_deterministic/_bad_git_import.py",
            "import swarmh.adapters.workspace_git\n",
            "Concrete adapters are independent leaves",
        ),
        (
            "adapters/telemetry_neon/_bad_sqlite_import.py",
            "import swarmh.adapters.storage_sqlite\n",
            "Concrete adapters are independent leaves",
        ),
        (
            "adapters/user_config/_bad_neon_import.py",
            "import swarmh.adapters.telemetry_neon\n",
            "Concrete adapters are independent leaves",
        ),
        (
            "adapters/genome_store/_bad_sqlite_import.py",
            "import swarmh.adapters.storage_sqlite\n",
            "Concrete adapters are independent leaves",
        ),
        (
            "verifier/_bad_core_import.py",
            "import swarmh.core.domain\n",
            "Verifier engine is standalone, pure, and I/O-free",
        ),
        (
            "verifier/_bad_io_import.py",
            "import os\n",
            "Verifier engine is standalone, pure, and I/O-free",
        ),
    ],
)
def test_import_linter_rejects_forbidden_imports(
    tmp_path: Path,
    relative_target: str,
    injected_code: str,
    expected_contract: str,
) -> None:
    result = _run_import_linter_on_copy(tmp_path, relative_target, injected_code)
    combined_output = result.stdout + "\n" + result.stderr
    assert result.returncode != 0, (
        f"Expected lint-imports to fail for {relative_target}, but it succeeded:\n{combined_output}"
    )
    assert expected_contract in combined_output
    assert "BROKEN" in combined_output


@pytest.mark.arch
def test_only_storage_sqlite_adapter_imports_sqlite3() -> None:
    """Port completeness guard: concrete sqlite3 driver lives only in adapters/storage_sqlite."""
    src_root = REPO_ROOT / "src" / "swarmh"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel.startswith("adapters/storage_sqlite/"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "sqlite3":
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and node.module.split(".")[0] == "sqlite3"
            ):
                violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
    assert violations == [], f"sqlite3 imported outside adapters/storage_sqlite: {violations}"


@pytest.mark.arch
def test_only_adapters_import_subprocess_pty_or_fcntl() -> None:
    """Port completeness guard: process spawning & OS file locks live strictly in adapters/.

    One named exception (ADR 0017): `clients/launcher.py`, where a user-facing client starts
    swarmhd as its own process or hands the terminal to `hc attach` (arch §14).
    """
    src_root = REPO_ROOT / "src" / "swarmh"
    forbidden = frozenset({"subprocess", "pty", "fcntl", "webbrowser"})
    allowed = {"clients/launcher.py"}
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel.startswith(("adapters/", "assets/anchors/")) or rel in allowed:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in forbidden:
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and node.module.split(".")[0] in forbidden
            ):
                violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
    assert violations == [], f"Process/lock modules imported outside adapters/: {violations}"


@pytest.mark.arch
def test_only_session_hc_adapter_references_hc_transport() -> None:
    """Only adapters/session_hc may speak to `hc` directly (arch §1.2 rule 1, §10.6)."""
    src_root = REPO_ROOT / "src" / "swarmh"
    hc_symbols = frozenset({"HcFramedClient", "SubprocessHcTransport", "HcSessionAdapter"})
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel.startswith(("adapters/session_hc/", "core/daemon/")):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                if "session_hc" in node.module:
                    violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
                for alias in node.names:
                    if alias.name in hc_symbols:
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if "session_hc" in alias.name:
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
    assert violations == [], f"session_hc imported outside composition root: {violations}"


@pytest.mark.arch
def test_only_adapters_probe_the_host_for_health() -> None:
    """M6-T2 boundary: host inspection (`shutil`) for preflight lives in adapters (ADR 0010)."""
    src_root = REPO_ROOT / "src" / "swarmh"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel.startswith("adapters/"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                violations += [
                    f"{rel}:{node.lineno}" for a in node.names if a.name.split(".")[0] == "shutil"
                ]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "shutil":
                violations.append(f"{rel}:{node.lineno}")
    assert violations == [], f"shutil imported outside adapters/: {violations}"


@pytest.mark.arch
def test_only_health_monitor_submits_preflight_verdicts() -> None:
    """M6-T2 boundary: `health.checked` is dispatched only by the execution-plane HealthMonitor."""
    src_root = REPO_ROOT / "src" / "swarmh"
    allowed = {"core/planes/execution/health_monitor.py"}
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel in allowed or rel.startswith("core/domain/"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "primitive"
                and isinstance(node.value, ast.Constant)
                and node.value.value == "health.checked"
            ):
                violations.append(f"{rel}:{node.value.lineno}")
    assert violations == [], f"health.checked dispatched outside HealthMonitor: {violations}"


def test_only_run_recovery_records_recovery_epochs() -> None:
    """M6-T5 boundary: only RunRecovery dispatches `run.recovered` (it bumps the id epoch)."""
    src_root = REPO_ROOT / "src" / "swarmh"
    allowed = {"core/daemon/recovery.py"}
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel in allowed or rel.startswith("core/domain/"):
            continue
        text = py_file.read_text(encoding="utf-8")
        if '"run.recovered"' in text and "register_handler" in text:
            violations.append(rel)
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.keyword)
                and node.arg == "primitive"
                and isinstance(node.value, ast.Constant)
                and node.value.value == "run.recovered"
            ):
                violations.append(f"{rel}:{node.value.lineno}")
    assert violations == [], f"run.recovered dispatched outside RunRecovery: {violations}"


def test_internal_command_ids_go_through_the_epoch_helper() -> None:
    """M6-T5 (broadened after the M6 checker's finding 2): services must not build command ids.

    Any `CommandId(...)` / `EnvelopeId(...)` built from an f-string or concatenation in core
    is a hand-rolled id that can collide with a pre-crash id after a restart. Only the epoch
    helper (`kernel/ids.py`) and RunRecovery (which keys its own command on the new epoch) may
    build them; everything else must call `internal_command_ids`.
    """
    src_root = REPO_ROOT / "src" / "swarmh" / "core"
    allowed = {"kernel/ids.py", "daemon/recovery.py"}
    offenders: list[str] = []
    for py in sorted(src_root.rglob("*.py")):
        rel = py.relative_to(src_root).as_posix()
        if rel in allowed or rel.startswith("domain/"):
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"CommandId", "EnvelopeId"}
                and node.args
                and isinstance(node.args[0], (ast.JoinedStr, ast.BinOp))
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert offenders == [], f"hand-rolled internal command ids: {offenders}"


@pytest.mark.arch
def test_every_workspace_and_tree_primitive_has_a_typed_handler(tmp_path: Path) -> None:
    """M7-T3: no `tree.*` / `workspace.*` primitive may fall through to `handler_not_implemented`
    or to the generic read-only snapshot handler; each is validated against the forest."""
    from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
    from swarmh.core.domain import PrimitiveCategory
    from swarmh.core.kernel import CommandBus
    from swarmh.core.planes.execution import WorkspaceManager

    bus = CommandBus()
    WorkspaceManager(bus, FakeWorkspaceAdapter(tmp_path))
    names = {
        spec.name
        for spec in bus.registry.all_specs()
        if spec.category in {PrimitiveCategory.WORKSPACE, PrimitiveCategory.GIT_TREES}
    } | {"tree.recorded"}
    missing = sorted(n for n in names if not bus.has_handler(n))
    assert missing == [], f"workspace/tree primitives without a typed handler: {missing}"


# Filesystem mutation is adapter work (M7, widened after checker nit N2). Method names that only
# mutate the filesystem are banned on any receiver; names that collide with str/list/dict methods
# (`replace`, `remove`, `rename`) are banned only on the `os` / `shutil` modules.
_FS_MUTATING_METHODS: frozenset[str] = frozenset(
    {
        "symlink",
        "symlink_to",
        "hardlink_to",
        "readlink",
        "rmtree",
        "copytree",
        "copyfile",
        "copy2",
        "move",
        "write_text",
        "write_bytes",
        "mkdir",
        "makedirs",
        "mkdtemp",
        "unlink",
        "rmdir",
        "removedirs",
        "touch",
        "chmod",
        "chown",
        "truncate",
    }
)
_FS_MODULE_ONLY: frozenset[str] = frozenset({"remove", "replace", "rename", "renames", "link"})
_WRITE_MODES = ("w", "a", "x", "+")


def find_filesystem_mutations(src_root: Path) -> list[str]:
    """Scan non-adapter source for filesystem-mutating calls; return `rel:line what` entries."""
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel.startswith("adapters/"):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                receiver = func.value.id if isinstance(func.value, ast.Name) else None
                if func.attr in _FS_MUTATING_METHODS or (
                    receiver in {"os", "shutil"} and func.attr in _FS_MODULE_ONLY
                ):
                    violations.append(f"{rel}:{node.lineno} calls '.{func.attr}()'")
                    continue
            name = func.id if isinstance(func, ast.Name) else None
            is_open = name == "open" or (isinstance(func, ast.Attribute) and func.attr == "open")
            if is_open:
                mode_nodes = [kw.value for kw in node.keywords if kw.arg == "mode"]
                if len(node.args) >= 2:
                    mode_nodes.append(node.args[1])
                for mode in mode_nodes:
                    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
                        if any(m in mode.value for m in _WRITE_MODES):
                            violations.append(f"{rel}:{node.lineno} opens for writing")
                    else:
                        violations.append(f"{rel}:{node.lineno} opens with a non-literal mode")
    return violations


@pytest.mark.arch
def test_only_adapters_mutate_the_filesystem() -> None:
    """M7 boundary: worktrees, views and any other file writes are adapter work."""
    violations = find_filesystem_mutations(REPO_ROOT / "src" / "swarmh")
    assert violations == [], f"filesystem mutation outside adapters/: {violations}"


@pytest.mark.arch
def test_filesystem_guard_catches_known_mutations(tmp_path: Path) -> None:
    """The guard is not blind: each banned shape is reported; look-alikes are not."""
    core = tmp_path / "core"
    core.mkdir()
    (core / "bad.py").write_text(
        "import os, shutil\n"
        "from pathlib import Path\n"
        "os.symlink('a', 'b')\n"
        "os.replace('a', 'b')\n"
        "os.remove('a')\n"
        "shutil.rmtree('a')\n"
        "Path('a').write_text('x')\n"
        "Path('a').mkdir()\n"
        "open('a', 'w')\n"
        "Path('a').open(mode='a')\n",
        encoding="utf-8",
    )
    (core / "fine.py").write_text(
        "items = [1]\nitems.remove(1)\n'ab'.replace('a', 'b')\nopen('a')\nopen('a', 'r')\n",
        encoding="utf-8",
    )
    (tmp_path / "adapters").mkdir()
    (tmp_path / "adapters" / "ok.py").write_text("import os\nos.symlink('a', 'b')\n", "utf-8")
    found = find_filesystem_mutations(tmp_path)
    assert all(v.startswith("core/bad.py:") for v in found), found
    assert len(found) == 8, found


# -- M10: learning is read-only on run state ------------------------------------------------------

# Deny by default (M10-check N4): every method of the storage port and the command bus is a
# forbidden call from `core.learning` unless it is listed here as read-only. A write method added
# to either surface later is therefore forbidden without anyone remembering to list it. The ledger
# is derived data (ADR 0020): learning reads events and writes only through `LedgerPort`.
_RUN_STATE_READS = frozenset(
    {
        # StoragePort
        "load_events",
        "last_seq",
        "list_runs",
        "load_projection",
        "load_blob",
        "load_pending_effects",
        "load_command_outcome",
        # CommandBus (read-only accessors)
        "registry",
        "event_log",
        "state_store",
        "storage",
        "clock",
        "effect_dispatcher",
        "has_handler",
        "authorize_spec",
    }
)
# Writes that live outside those two classes (event log, plugin/internal recording helpers).
_EXTRA_RUN_STATE_WRITES = frozenset(
    {"put_blob", "enqueue_effect", "record_command_outcome", "record_internal_signal"}
)


def _class_methods(path: Path, class_name: str) -> frozenset[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return frozenset(
                m.name
                for m in node.body
                if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef)
                and not m.name.startswith("__")
            )
    msg = f"{class_name} not found in {path}"
    raise AssertionError(msg)


_SRC = REPO_ROOT / "src" / "swarmh"
_STORAGE_METHODS = _class_methods(_SRC / "core" / "domain" / "ports.py", "StoragePort")
_BUS_METHODS = _class_methods(_SRC / "core" / "kernel" / "bus.py", "CommandBus")
_RUN_STATE_WRITES = ((_STORAGE_METHODS | _BUS_METHODS) - _RUN_STATE_READS) | _EXTRA_RUN_STATE_WRITES


def find_run_state_writes(root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _RUN_STATE_WRITES
            ):
                rel = py_file.relative_to(root)
                violations.append(f"{rel}:{node.lineno} calls '.{node.func.attr}()'")
    return violations


@pytest.mark.arch
def test_learning_never_writes_run_state() -> None:
    """M10 boundary: the run ledger is derived; learning cannot touch the event store or bus."""
    learning = REPO_ROOT / "src" / "swarmh" / "core" / "learning"
    assert find_run_state_writes(learning) == []


@pytest.mark.arch
def test_run_state_write_guard_catches_violations(tmp_path: Path) -> None:
    (tmp_path / "bad.py").write_text(
        "def f(storage, bus, batch):\n    storage.commit(batch)\n    bus.dispatch(batch)\n",
        encoding="utf-8",
    )
    assert find_run_state_writes(tmp_path) == [
        "bad.py:2 calls '.commit()'",
        "bad.py:3 calls '.dispatch()'",
    ]


@pytest.mark.arch
def test_run_state_write_guard_is_deny_by_default() -> None:
    """Every declared read really exists, and the known writes are derived, not hand-listed."""
    assert _RUN_STATE_READS <= _STORAGE_METHODS | _BUS_METHODS
    derived = (_STORAGE_METHODS | _BUS_METHODS) - _RUN_STATE_READS
    for write in (
        "append_events",
        "commit",
        "save_projection",
        "update_pending_effect",
        "dispatch",
        "record_plugin_event",
        "seed_forked_run",
        "execute_approved",
    ):
        assert write in derived, write


# -- Deterministic verifier engine purity guard ---------------------------------------------------

VERIFIER_DIR = REPO_ROOT / "src" / "swarmh" / "verifier"
FORBIDDEN_VERIFIER_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "sqlite3",
        "urllib",
        "http",
        "fcntl",
        "pty",
        "yaml",
        "random",
        "time",
        "datetime",
        "os",
        "shutil",
        "tempfile",
        "glob",
        "threading",
        "multiprocessing",
        "asyncio",
    }
)


def find_verifier_purity_violations(directory: Path) -> list[str]:
    """Scan `swarmh.verifier` for forbidden imports, `pathlib.Path`, or direct `open()` calls."""
    violations: list[str] = []
    for py_file in sorted(directory.rglob("*.py")):
        rel = py_file.relative_to(directory).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in FORBIDDEN_VERIFIER_IMPORTS:
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
                    if alias.name.startswith("swarmh.") and not alias.name.startswith(
                        "swarmh.verifier"
                    ):
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                top = node.module.split(".")[0]
                if top in FORBIDDEN_VERIFIER_IMPORTS:
                    violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
                if node.module.startswith("swarmh.") and not node.module.startswith(
                    "swarmh.verifier"
                ):
                    violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
                if node.module == "pathlib":
                    for alias in node.names:
                        if alias.name in {"Path", "PosixPath", "WindowsPath"}:
                            violations.append(
                                f"{rel}:{node.lineno} imports concrete '{alias.name}' from pathlib"
                            )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "open"
            ):
                violations.append(f"{rel}:{node.lineno} calls builtin 'open()'")
    return violations


@pytest.mark.arch
def test_verifier_engine_is_pure_and_io_free() -> None:
    violations = find_verifier_purity_violations(VERIFIER_DIR)
    assert violations == [], f"Purity violations in swarmh.verifier: {violations}"


@pytest.mark.arch
def test_verifier_purity_guard_catches_violations(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import time\n"
        "from pathlib import Path\n"
        "from swarmh.core.domain import RunId\n"
        "open('x.txt')\n",
        encoding="utf-8",
    )
    found = find_verifier_purity_violations(tmp_path)
    assert len(found) == 4
    joined = "\n".join(found)
    assert "time" in joined
    assert "Path" in joined
    assert "swarmh.core.domain" in joined
    assert "open()" in joined


@pytest.mark.arch
def test_runtime_dependencies_have_zero_third_party_bloat() -> None:
    """M12 guardrail: runtime dependencies stay strictly pyyaml-only (stdlib Neon HTTPS)."""
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert deps == ["pyyaml==6.0.4"], f"Unexpected runtime dependencies: {deps}"
