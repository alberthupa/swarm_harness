"""M7-T3 units: forest vocabulary and the pure `workspace` projection fold (no I/O)."""

from __future__ import annotations

from typing import Any

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    RunId,
    WorkspaceError,
    WorkspaceProjection,
    promoted_ref_name,
    validate_tree_id,
    view_path,
)
from swarm_harness.core.kernel import fold_events

RUN = RunId("run_units")
SVC = Actor(kind=ActorKind.SERVICE, id="workspace_manager")
BASE, A1, M1 = "b" * 40, "a" * 40, "c" * 40


def _events(*items: tuple[str, dict[str, Any]]) -> list[Event]:
    return [
        Event(
            event_id=EventId(f"ev_{i:03d}"),
            run_id=RUN,
            seq=i,
            type=etype,
            schema_version=1,
            timestamp="2026-12-07T00:00:00Z",
            actor=SVC,
            payload=payload,
        )
        for i, (etype, payload) in enumerate(items, start=1)
    ]


def _tree(tree_id: str, head: str, kind: str = "candidate") -> dict[str, Any]:
    return {
        "tree_id": tree_id,
        "kind": kind,
        "branch": f"swarm/{tree_id}",
        "head": head,
        "path": f"/v/trees/{tree_id}",
        "base_ref": "base",
        "owner_agent_id": None,
        "parent_tree": None,
    }


def _req(op_id: str, op: str) -> tuple[str, dict[str, Any]]:
    return ("tree.operation.requested", {"op_id": op_id, "op": op, "params": {}})


LOG = _events(
    _req("treeop_0001", "init"),
    (
        "workspace.initialized",
        {
            "op_id": "treeop_0001",
            "base_sha": BASE,
            "backend": "git",
            "source": "/p",
            "base_ref": "HEAD",
            "run_dir": "/v",
            "root": _tree("root", BASE, "root"),
        },
    ),
    _req("treeop_0002", "create"),
    ("tree.created", {"op_id": "treeop_0002", "tree": _tree("cand-a", BASE)}),
    _req("treeop_0003", "create"),
    ("tree.created", {"op_id": "treeop_0003", "tree": _tree("integration", BASE, "integration")}),
    _req("treeop_0004", "commit"),
    (
        "tree.committed",
        {
            "op_id": "treeop_0004",
            "tree_id": "cand-a",
            "previous_commit": BASE,
            "commit": A1,
            "changed": True,
        },
    ),
    _req("treeop_0005", "merge"),
    (
        "tree.merged",
        {
            "op_id": "treeop_0005",
            "tree_id": "integration",
            "status": "merged",
            "source_ref": "cand-a",
            "source_commit": A1,
            "previous_commit": BASE,
            "commit": M1,
        },
    ),
    _req("treeop_0006", "merge"),
    (
        "tree.merge_conflicted",
        {
            "op_id": "treeop_0006",
            "tree_id": "integration",
            "source_ref": "cand-b",
            "source_commit": "d" * 40,
            "previous_commit": M1,
            "commit": M1,
            "conflicts": ["README.md"],
        },
    ),
    _req("treeop_0007", "promote"),
    (
        "tree.promoted",
        {
            "op_id": "treeop_0007",
            "tree_id": "integration",
            "target_ref": "accepted",
            "ref": "refs/heads/promoted/accepted",
            "commit": M1,
        },
    ),
    (
        "workspace.assigned",
        {
            "agent_id": "ada",
            "tree_id": "cand-a",
            "view_path": "/v/trees/view/ada",
            "commit": A1,
            "rebind": "none",
        },
    ),
    _req("treeop_0008", "checkout"),
    ("tree.operation.failed", {"op_id": "treeop_0008", "op": "checkout", "error": "dirty"}),
    _req("treeop_0009", "bundle"),
)


def test_fold_tracks_heads_history_merges_conflicts_and_op_status() -> None:
    ws = fold_events(RUN, LOG).workspace
    assert ws.initialized and ws.base_sha == BASE
    assert ws.heads() == {"root": BASE, "cand-a": A1, "integration": M1}
    assert [h["commit"] for h in ws.trees["integration"]["history"]] == [BASE, M1]
    assert [h["op"] for h in ws.trees["cand-a"]["history"]] == ["create", "commit"]
    assert [m.get("status") for m in ws.merges] == ["merged", "conflict"]
    assert ws.promotions["accepted"]["commit"] == M1
    assert ws.views["ada"] == {
        "tree_id": "cand-a",
        "path": "/v/trees/view/ada",
        "commit": A1,
        "rebind": "none",
        "assigned_at_seq": 15,
    }
    statuses = {k: v["status"] for k, v in ws.ops.items()}
    assert statuses["treeop_0006"] == "conflict"
    assert statuses["treeop_0008"] == "failed"
    assert ws.pending_ops() == ["treeop_0009"]


def test_fold_is_deterministic_and_round_trips() -> None:
    first = fold_events(RUN, LOG).workspace
    assert fold_events(RUN, LOG).workspace.to_dict() == first.to_dict()
    assert WorkspaceProjection.from_dict(first.to_dict()).to_dict() == first.to_dict()
    # Prefix fold = forest as of that seq.
    assert fold_events(RUN, LOG[:9]).workspace.heads()["integration"] == BASE


@pytest.mark.parametrize("bad", ["", "root", "view", "base", "a/b", "../x", "-x", "x.lock", "a b"])
def test_validate_tree_id_rejects_unsafe_names(bad: str) -> None:
    with pytest.raises(WorkspaceError):
        validate_tree_id(bad)


def test_ref_and_view_helpers() -> None:
    assert validate_tree_id("cand-a.v2") == "cand-a.v2"
    assert promoted_ref_name("release/v1") == "refs/heads/promoted/release/v1"
    for bad in ("refs/heads/main", "a/../b", "x.lock", ""):
        with pytest.raises(WorkspaceError):
            promoted_ref_name(bad)
    assert view_path("/v", "ada") == "/v/trees/view/ada"
