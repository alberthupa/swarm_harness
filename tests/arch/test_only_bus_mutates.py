"""Architecture guard enforcing the single-write-path rule: only CommandBus mutates state."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    BusOnlyMutationError,
    CommandId,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, InMemoryEventLog, KernelStateStore
from swarm_harness.core.kernel.eventlog import _BusWriteToken

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "swarm_harness"

# Only core/kernel/bus.py is permitted to mint write tokens or invoke token-gated writes.
ALLOWED_MUTATION_FILES: frozenset[str] = frozenset(
    {
        "core/kernel/bus.py",
        "core/kernel/eventlog.py",
        "core/kernel/state.py",
    }
)

FORBIDDEN_WRITE_SYMBOLS: frozenset[str] = frozenset(
    {
        "_BusWriteToken",
        "_append_with_token",
        "_apply_event_with_token",
        "_set_projections_with_token",
        "_hydrate_events_with_token",
    }
)

ALLOWED_STORAGE_COMMIT_PREFIXES: tuple[str, ...] = (
    "core/kernel/bus.py",
    "adapters/storage_memory/",
    "adapters/storage_sqlite/",
)

FORBIDDEN_STORAGE_WRITE_METHODS: frozenset[str] = frozenset(
    {
        "append_events",
        "commit",
    }
)


def _scan_direct_storage_event_writes(src_root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if any(rel == p or rel.startswith(p) for p in ALLOWED_STORAGE_COMMIT_PREFIXES):
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in FORBIDDEN_STORAGE_WRITE_METHODS
            ):
                violations.append(f"{rel}:{node.lineno} calls '.{node.func.attr}()'")
    return violations


def _scan_direct_mutation_calls(src_root: Path) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root).as_posix()
        if rel in ALLOWED_MUTATION_FILES:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in FORBIDDEN_WRITE_SYMBOLS:
                violations.append(f"{rel}:{node.lineno} references '{node.id}'")
            elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_WRITE_SYMBOLS:
                violations.append(f"{rel}:{node.lineno} accesses '.{node.attr}'")
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in FORBIDDEN_WRITE_SYMBOLS:
                        violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
    return violations


@pytest.mark.arch
def test_only_bus_module_holds_or_invokes_write_tokens() -> None:
    violations = _scan_direct_mutation_calls(SRC_ROOT)
    assert violations == [], f"Direct state/log mutation outside CommandBus: {violations}"


@pytest.mark.arch
def test_only_bus_and_storage_adapters_write_events_to_storage() -> None:
    violations = _scan_direct_storage_event_writes(SRC_ROOT)
    assert violations == [], f"Direct StoragePort event write outside CommandBus: {violations}"


@pytest.mark.arch
def test_ast_storage_write_guard_catches_rogue_plane_commit(tmp_path: Path) -> None:
    rogue = tmp_path / "core" / "planes" / "control" / "rogue_writer.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(
        "def sneak(storage, batch, run_id, events):\n"
        "    storage.commit(batch)\n"
        "    storage.append_events(run_id, events)\n",
        encoding="utf-8",
    )
    violations = _scan_direct_storage_event_writes(tmp_path)
    assert len(violations) == 2
    joined = "\n".join(violations)
    assert ".commit()" in joined
    assert ".append_events()" in joined


@pytest.mark.arch
def test_ast_bus_guard_catches_direct_mutation_attempt(tmp_path: Path) -> None:
    rogue = tmp_path / "core" / "planes" / "execution" / "rogue.py"
    rogue.parent.mkdir(parents=True)
    rogue.write_text(
        "from swarm_harness.core.kernel.eventlog import _BusWriteToken\n"
        "def bypass(log):\n"
        "    log._append_with_token(_BusWriteToken())\n",
        encoding="utf-8",
    )
    violations = _scan_direct_mutation_calls(tmp_path)
    assert len(violations) >= 2
    joined = "\n".join(violations)
    assert "_BusWriteToken" in joined
    assert "_append_with_token" in joined


@pytest.mark.arch
def test_runtime_blocks_event_log_and_state_mutations_outside_bus() -> None:
    bus = CommandBus()
    run_id = RunId("run_guard_1")

    # 1. Constructing stores without a valid _BusWriteToken is rejected.
    bad_token: Any = object()
    with pytest.raises(BusOnlyMutationError):
        InMemoryEventLog(owner_token=bad_token)
    with pytest.raises(BusOnlyMutationError):
        KernelStateStore(owner_token=bad_token)

    # 2. Forging a separate _BusWriteToken instance cannot mutate the bus's log or state.
    forged_token = _BusWriteToken()
    with pytest.raises(BusOnlyMutationError):
        bus.event_log._append_with_token(
            forged_token,
            run_id=run_id,
            event_type="topology.reconfigured",
            actor=Actor(kind=ActorKind.USER, id="bypass"),
            payload={"graph": "mesh"},
            timestamp="2026-12-06T15:00:00Z",
        )

    fake_event = Event(
        event_id=EventId("ev_forged"),
        run_id=run_id,
        seq=1,
        type="topology.reconfigured",
        timestamp="2026-12-06T15:00:00Z",
        actor=Actor(kind=ActorKind.USER, id="bypass"),
        payload={"graph": "mesh"},
    )
    with pytest.raises(BusOnlyMutationError):
        bus.state_store._apply_event_with_token(forged_token, fake_event)

    # 3. Read-only views returned by state_store cannot be mutated in place.
    revisions: Any = bus.state_store.revisions(run_id)
    with pytest.raises(TypeError):
        revisions["topology"] = 99

    snapshot: Any = bus.state_store.snapshot(run_id)
    with pytest.raises(TypeError):
        snapshot["topology_graph"] = "hacked"

    # 4. State only changes when dispatched through CommandBus.
    assert bus.event_log.count(run_id) == 0
    assert bus.state_store.snapshot(run_id)["topology_graph"] is None

    bus.dispatch(
        Envelope(
            envelope_id=EnvelopeId("env_ok"),
            command_id=CommandId("cmd_ok"),
            run_id=run_id,
            actor=Actor(kind=ActorKind.USER, id="albert"),
            mode=PrimitiveMode.COMMAND,
            primitive="topology.reconfigure",
            params={"graph": "mesh"},
        )
    )
    assert bus.event_log.count(run_id) == 1
    assert bus.state_store.snapshot(run_id)["topology_graph"] == "mesh"
