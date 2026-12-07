"""M7-T3 module: WorkspaceManager on the fake port — two-step recording and idempotency."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from swarm_harness.adapters.workspace_fake import FakeWorkspaceAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus
from swarm_harness.core.planes.execution import WORKSPACE_MANAGER_PRINCIPAL, WorkspaceManager

RUN = RunId("run_ws_module")
USER = Actor(kind=ActorKind.USER, id="albert")
SERVICE = Actor(kind=ActorKind.SERVICE, id=WORKSPACE_MANAGER_PRINCIPAL)


class _Client:
    def __init__(self, bus: CommandBus) -> None:
        self.bus = bus
        self.seq = 0

    def __call__(self, actor: Actor, primitive: str, params: dict[str, Any]) -> CommandReply:
        self.seq += 1
        return self.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_m_{self.seq:04d}"),
                command_id=CommandId(f"cmd_m_{self.seq:04d}"),
                run_id=RUN,
                actor=actor,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params,
            )
        )


def _setup(tmp_path: Path) -> tuple[_Client, WorkspaceManager, FakeWorkspaceAdapter]:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "f.txt").write_text("v0\n", encoding="utf-8")
    bus = CommandBus()
    port = FakeWorkspaceAdapter(tmp_path / "runs")
    manager = WorkspaceManager(bus, port, auto_execute=False)
    client = _Client(bus)
    client(USER, "run.create", {"aim": "x", "approval_mode": "autonomous"})
    return client, manager, port


def test_requested_ops_touch_nothing_until_executed(tmp_path: Path) -> None:
    client, manager, port = _setup(tmp_path)
    reply = client(USER, "workspace.init", {"source": str(tmp_path / "src")})
    assert reply.status is CommandStatus.ACCEPTED
    op_id = str(reply.result["op_id"])
    assert [e.type for e in reply.events] == ["tree.operation.requested"]
    assert manager.forest(RUN).pending_ops() == [op_id]
    assert not (tmp_path / "runs").exists(), "no side effect before the op is executed"

    manager.execute(RUN, op_id)
    forest = manager.forest(RUN)
    assert forest.pending_ops() == []
    assert forest.base_sha == port.resolve(RUN, "base")
    manager.execute(RUN, op_id)  # already recorded: no-op
    assert len(manager.forest(RUN).ops) == 1


def test_an_outcome_is_recorded_once_and_only_by_the_service(tmp_path: Path) -> None:
    client, manager, _port = _setup(tmp_path)
    manager.execute(
        RUN, str(client(USER, "workspace.init", {"source": str(tmp_path / "src")}).result["op_id"])
    )
    op_id = str(client(USER, "tree.create", {"name": "c", "base_ref": "base"}).result["op_id"])
    manager.execute(RUN, op_id)
    head = manager.forest(RUN).trees["c"]["head"]

    replay = client(
        SERVICE,
        "tree.recorded",
        {"op_id": op_id, "op": "create", "outcome": {"tree_id": "c", "head": "f" * 40}},
    )
    assert replay.status is CommandStatus.REJECTED
    assert replay.error_code == "tree_op_not_pending"
    assert manager.forest(RUN).trees["c"]["head"] == head

    impostor = Actor(kind=ActorKind.SERVICE, id="evaluator_service")
    forged = client(impostor, "tree.recorded", {"op_id": op_id, "op": "create", "outcome": {}})
    assert forged.status is CommandStatus.REJECTED
    assert forged.error_code == "service_principal_not_allowed"


def test_resume_pending_runs_every_requested_op(tmp_path: Path) -> None:
    client, manager, port = _setup(tmp_path)
    manager.execute(
        RUN, str(client(USER, "workspace.init", {"source": str(tmp_path / "src")}).result["op_id"])
    )
    client(USER, "tree.create", {"name": "a", "base_ref": "base"})
    client(USER, "tree.create", {"name": "b", "base_ref": "base"})
    resumed = manager.resume_pending(RUN)
    assert resumed == ["treeop_0002", "treeop_0003"]
    assert sorted(manager.forest(RUN).trees) == ["a", "b", "root"]
    assert sorted(t.tree_id for t in port.list_trees(RUN)) == ["a", "b", "root"]
