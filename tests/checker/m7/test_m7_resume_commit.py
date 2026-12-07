"""Checker repro (M7): a snapshot op interrupted by a crash resumes with WRONG provenance.

After the crash the snapshot has already created commit C. Resume re-runs snapshot; the tree is
clean so the adapter returns changed=False, previous_commit == C (the new commit), so the recorded
`tree.committed` event claims previous_commit == commit and changed=False. The log never shows the
head move and the per-tree history records a bogus step ("commit" that moved nothing).

The same defect hits an interrupted `merge`: resume reports `up_to_date` (so `tree.merged` is never
emitted) with previous_commit == commit, even though a merge commit was in fact created.

Milestone DoD (project.md §6 M7): every hand-off has a commit id in the log, conflicts are recorded,
and the log is a faithful reconstruction of the forest. This test fails on `m7-done` (@1489579).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.contract.workspace_conformance import make_fixture_repo

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.adapters.workspace_git import GitWorkspaceAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)

RUN = RunId("run_m7_resume")
USER = Actor(kind=ActorKind.USER, id="albert")
SEED = {"README.md": "# x\n"}


class _CrashError(Exception):
    """Stands in for the daemon dying after the git op ran but before it was recorded."""


class _CrashingWorkspace(GitWorkspaceAdapter):
    crash_on_snapshot: str | None = None
    crash_on_merge: bool = False

    def snapshot(self, run_id: RunId, tree_id: str, message: str) -> Any:
        out = super().snapshot(run_id, tree_id, message)
        if tree_id == self.crash_on_snapshot:
            self.crash_on_snapshot = None
            raise _CrashError(tree_id)
        return out

    def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> Any:
        out = super().merge(run_id, target_tree, source_ref)
        if self.crash_on_merge:
            self.crash_on_merge = False
            raise _CrashError(target_tree)
        return out


def _boot(
    tmp_path: Path, workspace: GitWorkspaceAdapter
) -> tuple[SwarmDaemon, SqliteStorageAdapter]:
    storage = SqliteStorageAdapter(tmp_path / "store")
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"codex": FakeHarnessDriver("codex")},
        workspace=workspace,
        monitor_staleness=False,
    )
    return daemon, storage


def _caller(daemon: SwarmDaemon) -> Any:
    seq = [0]

    def call(
        actor: Actor | str, primitive: str, params: dict[str, Any] | None = None
    ) -> CommandReply:
        seq[0] += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{seq[0]:04d}"),
                command_id=CommandId(f"cmd_{seq[0]:04d}"),
                run_id=RUN,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    return call


def _isolated_run(
    tmp_path: Path, workspace: GitWorkspaceAdapter
) -> tuple[SwarmDaemon, SqliteStorageAdapter, Any]:
    project = make_fixture_repo(tmp_path / "project", SEED)
    daemon, storage = _boot(tmp_path, workspace)
    call = _caller(daemon)
    call(USER, "run.create", {"aim": "x", "approval_mode": "autonomous"})
    call(USER, "workspace.init", {"source": project})
    call(USER, "workspace.isolate", {"agent_id": "ada"})
    call(
        USER,
        "agents.expand",
        {"agents": [{"agent_id": "ada", "harness": "codex", "model": "default"}]},
    )
    return daemon, storage, call


def _forest(daemon: SwarmDaemon) -> Any:
    manager = daemon.workspace_manager
    assert manager is not None
    return manager.forest(RUN)


def test_interrupted_snapshot_resume_records_the_real_previous_commit(tmp_path: Path) -> None:
    workspace = _CrashingWorkspace(tmp_path / "runs")
    daemon, storage, call = _isolated_run(tmp_path, workspace)
    forest = _forest(daemon)
    view = Path(forest.views["ada"]["path"])
    (view / "a.txt").write_text("a\n", encoding="utf-8")
    base_head = forest.trees["agent-ada"]["head"]

    workspace.crash_on_snapshot = "agent-ada"
    with pytest.raises(_CrashError):
        call("ada", "tree.commit", {"tree_id": "agent-ada", "message": "a"})
    storage.close()  # the daemon is gone (no graceful close: a crash)

    daemon_b, storage_b = _boot(tmp_path, GitWorkspaceAdapter(tmp_path / "runs"))
    try:
        committed = [e for e in storage_b.load_events(RUN) if e.type == "tree.committed"]
        assert len(committed) == 1, committed
        payload = committed[0].payload
        assert payload["previous_commit"] == base_head, "previous_commit must be the pre-crash head"
        assert payload["commit"] != payload["previous_commit"], "the head move must be in the log"
        assert payload["changed"] is True
    finally:
        daemon_b.close()
        storage_b.close()


def test_interrupted_merge_resume_still_records_the_merge(tmp_path: Path) -> None:
    workspace = _CrashingWorkspace(tmp_path / "runs")
    daemon, storage, call = _isolated_run(tmp_path, workspace)
    # Build a source tree with a commit to merge.
    call(USER, "tree.create", {"name": "src", "base_ref": "base"})
    forest = _forest(daemon)
    src_view = Path(forest.trees["src"]["path"])
    (src_view / "new.txt").write_text("n\n", encoding="utf-8")
    call(USER, "tree.commit", {"tree_id": "src", "message": "src"})
    integration_head = _forest(daemon).trees["agent-ada"]["head"]

    workspace.crash_on_merge = True
    with pytest.raises(_CrashError):
        call("ada", "tree.merge", {"target_tree": "agent-ada", "source_ref": "src"})
    storage.close()

    daemon_b, storage_b = _boot(tmp_path, GitWorkspaceAdapter(tmp_path / "runs"))
    try:
        merged = [
            e
            for e in storage_b.load_events(RUN)
            if e.type in {"tree.merged", "tree.merge_conflicted"}
        ]
        assert len(merged) == 1, f"a real merge must be recorded, got {merged}"
        payload = merged[0].payload
        assert merged[0].type == "tree.merged"
        assert payload["previous_commit"] == integration_head
        assert payload["commit"] != payload["previous_commit"]
    finally:
        daemon_b.close()
        storage_b.close()
