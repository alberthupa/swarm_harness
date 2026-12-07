"""M7-T3 integration: the run's git forest driven through the bus on a real fixture repo.

DoD (project.md): primitives emit tree events; replay reconstructs the forest. Milestone DoD:
every hand-off carries a commit id in the log; `repo.bundle` replays the forest; merge
conflicts are recorded, not lost (arch §10.5.1, §13.1, §13.4, ADR 0015).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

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
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    PrimitiveMode,
    RunId,
    WorkspaceProjection,
)
from swarm_harness.core.kernel import fold_events
from swarm_harness.core.planes.execution import WorkspaceManager
from tests.contract.workspace_conformance import make_fixture_repo

RUN = RunId("run_m7_forest")
USER = Actor(kind=ActorKind.USER, id="albert")
SEED = {"README.md": "# parser\n", "src/parse.py": "def parse(x):\n    return x\n"}
# Every event that moves a tree head or hands work across agents must carry a commit id.
HANDOFF_EVENTS = {
    "workspace.initialized": "base_sha",
    "tree.created": "tree.head",
    "tree.branched": "tree.head",
    "tree.checked_out": "commit",
    "tree.committed": "commit",
    "tree.merged": "commit",
    "tree.merge_conflicted": "commit",
    "tree.promoted": "commit",
    "workspace.assigned": "commit",
    "candidate.published": "tree_commit",
}


@dataclass
class Harness:
    daemon: SwarmDaemon
    storage: SqliteStorageAdapter
    workspace: GitWorkspaceAdapter
    project: Path
    seq: int = 0

    def __call__(
        self, actor: Actor | str, primitive: str, params: dict[str, Any] | None = None
    ) -> CommandReply:
        self.seq += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_t_{self.seq:04d}"),
                command_id=CommandId(f"cmd_t_{self.seq:04d}"),
                run_id=RUN,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    @property
    def manager(self) -> WorkspaceManager:
        manager = self.daemon.workspace_manager
        assert manager is not None
        return manager

    @property
    def forest(self) -> WorkspaceProjection:
        return self.manager.forest(RUN)

    def events(self, *types: str) -> list[Event]:
        return [e for e in self.storage.load_events(RUN) if not types or e.type in types]

    def edit(self, agent_id: str, rel: str, text: str) -> None:
        """An agent edits a file in its cwd: the stable view path."""
        target = Path(self.forest.views[agent_id]["path"]) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def ok(reply: CommandReply) -> CommandReply:
    assert reply.status is CommandStatus.ACCEPTED, (reply.reason, reply.error_code)
    return reply


def rejected(reply: CommandReply, code: str) -> None:
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == code, reply.reason


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    project = Path(make_fixture_repo(tmp_path / "project", SEED))
    storage = SqliteStorageAdapter(tmp_path / "store")
    workspace = GitWorkspaceAdapter(tmp_path / "runs")
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"codex": FakeHarnessDriver("codex")},
        workspace=workspace,
        monitor_staleness=False,
    )
    harness = Harness(daemon, storage, workspace, project)
    ok(harness(USER, "run.create", {"aim": "speed up parse()", "approval_mode": "autonomous"}))
    try:
        yield harness
    finally:
        daemon.close()
        storage.close()


def _two_isolated_agents(h: Harness) -> None:
    ok(h(USER, "workspace.init", {"source": str(h.project)}))
    ok(h(USER, "workspace.isolate", {"agent_id": "ada"}))
    ok(h(USER, "workspace.isolate", {"agent_id": "bo"}))
    agents = [{"agent_id": a, "harness": "codex", "model": "default"} for a in ("ada", "bo")]
    ok(h(USER, "agents.expand", {"agents": agents}))


def _commit_and_publish(h: Harness, agent: str, cand: str, rel: str, text: str) -> str:
    h.edit(agent, rel, text)
    ok(h(agent, "tree.commit", {"tree_id": f"agent-{agent}", "message": f"{agent}: {rel}"}))
    head = str(h.forest.trees[f"agent-{agent}"]["head"])
    ok(
        h(
            agent,
            "candidate.publish",
            {"candidate_id": cand, "summary": f"{agent} edit", "tree_id": f"agent-{agent}"},
        )
    )
    return head


def test_forest_coordination_records_a_commit_id_for_every_handoff(h: Harness) -> None:
    _two_isolated_agents(h)
    ws = h.forest
    assert ws.base_sha == h.workspace.resolve(RUN, "base")
    assert ws.backend == "git"
    # Agents were spawned with the stable view path as cwd, and the view points at their tree.
    roster = h.daemon.bus.state_store.projections(RUN).roster.agents
    for agent in ("ada", "bo"):
        assert roster[agent].options["cwd"] == ws.views[agent]["path"]
        assert (
            Path(ws.views[agent]["path"]).resolve()
            == Path(ws.trees[f"agent-{agent}"]["path"]).resolve()
        )

    a_head = _commit_and_publish(
        h, "ada", "cand-a", "src/parse.py", "def parse(x):\n    return x  # fast\n"
    )
    b_head = _commit_and_publish(h, "bo", "cand-b", "NOTES.md", "chunked reader\n")
    cands = h.daemon.bus.state_store.projections(RUN).candidates.candidates
    assert cands["cand-a"].tree_commit == a_head
    assert cands["cand-b"].tree_commit == b_head
    assert a_head != ws.base_sha

    # Isolation is enforced at the primitive layer: bo cannot snapshot ada's tree.
    rejected(h("bo", "tree.commit", {"tree_id": "agent-ada"}), "tree_not_owned")
    rejected(
        h("bo", "candidate.publish", {"candidate_id": "x", "summary": "s", "tree_id": "agent-ada"}),
        "tree_not_owned",
    )

    # Peer review reads the published commit, read-only, by ref.
    diff = ok(h("bo", "tree.diff", {"base_ref": "base", "head_ref": a_head})).result
    assert "# fast" in str(diff["diff"])
    assert diff["head_commit"] == a_head

    # Integration: merge both candidates into a shared tree.
    ok(h(USER, "tree.create", {"name": "integration", "base_ref": "base", "kind": "integration"}))
    ok(h(USER, "tree.merge", {"target_tree": "integration", "source_ref": "agent-ada"}))
    ok(h(USER, "workspace.merge", {"source": "agent-bo", "target": "integration"}))
    merged = h.events("tree.merged")
    assert [e.payload["source_commit"] for e in merged] == [a_head, b_head]
    assert merged[1].payload["previous_commit"] == merged[0].payload["commit"]
    integ_head = str(h.forest.trees["integration"]["head"])
    assert integ_head == merged[1].payload["commit"]
    assert h.workspace.read_file(RUN, integ_head, "NOTES.md") == "chunked reader\n"

    ok(h(USER, "tree.promote", {"tree_id": "integration", "target_ref": "accepted"}))
    assert h.forest.promotions["accepted"]["commit"] == integ_head

    # The user's checkout is never touched by the run.
    assert (h.project / "README.md").read_text(encoding="utf-8") == "uncommitted user edit\n"

    # Every hand-off in the log carries a commit id.
    for event in h.events(*HANDOFF_EVENTS):
        path = HANDOFF_EVENTS[event.type].split(".")
        value: Any = event.payload
        for key in path:
            value = value[key]
        assert isinstance(value, str) and len(value) == 40, (event.type, event.payload)


def test_merge_conflict_is_recorded_and_head_is_unchanged(h: Harness) -> None:
    _two_isolated_agents(h)
    _commit_and_publish(h, "ada", "cand-a", "README.md", "# parser (ada)\n")
    _commit_and_publish(h, "bo", "cand-b", "README.md", "# parser (bo)\n")
    ok(h(USER, "tree.create", {"name": "integration", "base_ref": "agent-ada"}))
    before = h.forest.trees["integration"]["head"]

    reply = ok(h(USER, "tree.merge", {"target_tree": "integration", "source_ref": "agent-bo"}))
    (conflict,) = h.events("tree.merge_conflicted")
    assert conflict.payload["conflicts"] == ["README.md"]
    assert conflict.payload["source_commit"] == h.forest.trees["agent-bo"]["head"]
    assert conflict.payload["commit"] == before
    op = h.forest.ops[str(reply.result["op_id"])]
    assert (op["status"], op["conflicts"]) == ("conflict", ["README.md"])
    assert h.forest.trees["integration"]["head"] == before
    assert h.forest.merges[-1]["status"] == "conflict"


def test_replay_reconstructs_the_forest_and_the_bundle_restores_it(
    h: Harness, tmp_path: Path
) -> None:
    _two_isolated_agents(h)
    a_head = _commit_and_publish(h, "ada", "cand-a", "a.txt", "a\n")
    ok(h(USER, "tree.create", {"name": "integration", "base_ref": "base", "kind": "integration"}))
    before_merge_seq = h.storage.last_seq(RUN)
    ok(h(USER, "tree.merge", {"target_tree": "integration", "source_ref": "agent-ada"}))
    ok(h(USER, "tree.promote", {"tree_id": "integration", "target_ref": "accepted"}))
    ok(h(USER, "workspace.bundle", {"reason": "checkpoint"}))
    live = h.forest
    assert live.bundles and Path(str(live.bundles[-1]["path"])).is_file()

    # 1. Deterministic replay: folding the durable log alone yields the same forest.
    replayed = fold_events(RUN, h.storage.load_events(RUN)).workspace
    assert replayed.to_dict() == live.to_dict()
    # ... and at an earlier sequence number, before the merge.
    earlier = h.manager.forest_at(RUN, before_merge_seq)
    assert earlier.trees["integration"]["head"] == live.base_sha
    assert live.trees["integration"]["head"] != live.base_sha
    history = [step["op"] for step in live.trees["integration"]["history"]]
    assert history == ["create", "merge"]

    # 2. repo.bundle restores every tree at its recorded head, with worktrees cleaned up.
    fresh = GitWorkspaceAdapter(tmp_path / "restored")
    restored = {t.tree_id: t for t in h.manager.restore_forest(RUN, port=fresh)}
    assert {k: v.head for k, v in restored.items()} == live.heads()
    assert fresh.read_file(RUN, "integration", "a.txt") == "a\n"
    assert fresh.resolve(RUN, "refs/heads/promoted/accepted") == live.heads()["integration"]

    # 3. ... or as of any recorded seq (the basis for counterfactual forks, arch §13.4).
    past = GitWorkspaceAdapter(tmp_path / "past")
    at_seq = {
        t.tree_id: t for t in h.manager.restore_forest(RUN, port=past, at_seq=before_merge_seq)
    }
    assert at_seq["integration"].head == live.base_sha
    assert at_seq["agent-ada"].head == a_head


def test_tree_primitives_validate_against_the_forest(h: Harness) -> None:
    rejected(h(USER, "tree.create", {"name": "c", "base_ref": "base"}), "workspace_not_initialized")
    ok(h(USER, "workspace.init", {"source": str(h.project)}))
    rejected(h(USER, "workspace.init", {"source": str(h.project)}), "workspace_exists")
    rejected(h(USER, "tree.create", {"name": "../evil", "base_ref": "base"}), "invalid_tree_id")
    rejected(h(USER, "tree.create", {"name": "root", "base_ref": "base"}), "invalid_tree_id")
    ok(h(USER, "tree.create", {"name": "c", "base_ref": "base"}))
    rejected(h(USER, "tree.create", {"name": "c", "base_ref": "base"}), "tree_exists")
    rejected(h(USER, "tree.checkout", {"tree_id": "root", "ref": "c"}), "root_tree_immutable")
    rejected(h(USER, "tree.merge", {"target_tree": "ghost", "source_ref": "c"}), "unknown_tree")
    rejected(
        h(USER, "tree.promote", {"tree_id": "c", "target_ref": "refs/heads/main"}),
        "invalid_target_ref",
    )

    # A port failure is recorded as a failed op, never silently dropped.
    reply = ok(h(USER, "tree.create", {"name": "d", "base_ref": "no-such-ref"}))
    (failed,) = h.events("tree.operation.failed")
    assert failed.payload["op_id"] == reply.result["op_id"]
    assert failed.payload["code"] == "unknown_ref"
    assert h.forest.ops[str(reply.result["op_id"])]["status"] == "failed"
    assert "d" not in h.forest.trees

    # Only the workspace manager service principal may record outcomes.
    forged = h(USER, "tree.recorded", {"op_id": "treeop_0001", "op": "init", "outcome": {}})
    assert forged.status is CommandStatus.REJECTED
    listing = ok(h("ada", "tree.list", {})).result
    assert sorted(t["tree_id"] for t in listing["trees"]) == ["c", "root"]


class _CrashError(Exception):
    """Stands in for the daemon dying after the git op ran but before it was recorded."""


class _CrashingWorkspace(GitWorkspaceAdapter):
    crash_on_create: str | None = None
    crash_on_snapshot: str | None = None

    def create(self, run_id: RunId, tree_id: str, **kw: Any) -> Any:
        info = super().create(run_id, tree_id, **kw)
        if tree_id == self.crash_on_create:
            self.crash_on_create = None
            raise _CrashError(tree_id)
        return info

    def snapshot(self, run_id: RunId, tree_id: str, message: str) -> Any:
        out = super().snapshot(run_id, tree_id, message)
        if tree_id == self.crash_on_snapshot:
            self.crash_on_snapshot = None
            raise _CrashError(tree_id)
        return out


def test_a_tree_op_interrupted_by_a_crash_is_resumed_once_on_restart(tmp_path: Path) -> None:
    project = make_fixture_repo(tmp_path / "project", SEED)

    def boot(workspace: GitWorkspaceAdapter) -> tuple[SwarmDaemon, SqliteStorageAdapter]:
        storage = SqliteStorageAdapter(tmp_path / "store")
        daemon = SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            workspace=workspace,
            monitor_staleness=False,
        )
        return daemon, storage

    crashing = _CrashingWorkspace(tmp_path / "runs")
    daemon_a, storage_a = boot(crashing)
    h = Harness(daemon_a, storage_a, crashing, Path(project))
    ok(h(USER, "run.create", {"aim": "x", "approval_mode": "autonomous"}))
    ok(h(USER, "workspace.init", {"source": project}))
    crashing.crash_on_create = "cand-a"
    with pytest.raises(_CrashError):
        h(USER, "tree.create", {"name": "cand-a", "base_ref": "base"})
    # The worktree exists on disk, but the log only says "requested".
    assert [e.type for e in storage_a.load_events(RUN)][-1] == "tree.operation.requested"
    storage_a.close()  # daemon A is gone (no close(): a crash)

    daemon_b, storage_b = boot(GitWorkspaceAdapter(tmp_path / "runs"))
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        assert "tree_op:treeop_0002" in report.recovered_runs[RUN].resumed
        created = [e for e in storage_b.load_events(RUN) if e.type == "tree.created"]
        assert len(created) == 1, "resumed exactly once, reusing the existing worktree"
        manager = daemon_b.workspace_manager
        assert manager is not None
        forest = manager.forest(RUN)
        assert forest.trees["cand-a"]["head"] == forest.base_sha
        assert forest.pending_ops() == []
    finally:
        daemon_b.close()
        storage_b.close()


def test_a_commit_interrupted_by_a_crash_records_the_real_head_move(tmp_path: Path) -> None:
    """M7 checker B1: a resumed snapshot must not re-observe a clean tree as `changed=False`."""
    project = make_fixture_repo(tmp_path / "project", SEED)

    def boot(workspace: GitWorkspaceAdapter) -> tuple[SwarmDaemon, SqliteStorageAdapter]:
        storage = SqliteStorageAdapter(tmp_path / "store")
        daemon = SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            workspace=workspace,
            monitor_staleness=False,
        )
        return daemon, storage

    crashing = _CrashingWorkspace(tmp_path / "runs")
    daemon_a, storage_a = boot(crashing)
    h = Harness(daemon_a, storage_a, crashing, Path(project))
    _two_isolated_agents(h)
    base_head = str(h.forest.trees["agent-ada"]["head"])
    h.edit("ada", "src/parse.py", "def parse(x):\n    return x  # fast\n")
    crashing.crash_on_snapshot = "agent-ada"
    with pytest.raises(_CrashError):
        h("ada", "tree.commit", {"tree_id": "agent-ada", "message": "ada"})
    storage_a.close()  # daemon A is gone (no close(): a crash)

    daemon_b, storage_b = boot(GitWorkspaceAdapter(tmp_path / "runs"))
    try:
        # Resumed exactly once, recording the head move base_head -> new commit.
        (committed,) = [e for e in storage_b.load_events(RUN) if e.type == "tree.committed"]
        payload = committed.payload
        assert payload["previous_commit"] == base_head
        assert payload["commit"] != payload["previous_commit"]
        assert payload["changed"] is True
        manager = daemon_b.workspace_manager
        assert manager is not None
        assert manager.forest(RUN).trees["agent-ada"]["head"] == payload["commit"]
    finally:
        daemon_b.close()
        storage_b.close()


def test_an_agent_cannot_adopt_a_peers_tree(h: Harness) -> None:
    """M7 checker N1: assignment, not just snapshotting, is ownership-gated for agents."""
    _two_isolated_agents(h)
    ok(h(USER, "tree.create", {"name": "integration", "base_ref": "base", "kind": "integration"}))

    # The checker's takeover: bo points itself at ada's tree.
    rejected(
        h("bo", "workspace.share", {"agent_ids": ["bo"], "workspace_id": "agent-ada"}),
        "tree_not_owned",
    )
    # Nor may it move another agent, or isolate on someone else's behalf.
    rejected(
        h("bo", "workspace.share", {"agent_ids": ["ada"], "workspace_id": "integration"}),
        "assignment_not_own",
    )
    rejected(h("bo", "workspace.isolate", {"agent_id": "ada"}), "assignment_not_own")
    assert h.forest.views["bo"]["tree_id"] == "agent-bo"
    rejected(h("bo", "tree.commit", {"tree_id": "agent-ada"}), "tree_not_owned")

    # Joining an unowned shared tree itself is fine, and the user may assign anyone anywhere.
    ok(h("bo", "workspace.share", {"agent_ids": ["bo"], "workspace_id": "integration"}))
    ok(h(USER, "workspace.share", {"agent_ids": ["ada"], "workspace_id": "agent-bo"}))
    assert h.forest.views["ada"]["tree_id"] == "agent-bo"
