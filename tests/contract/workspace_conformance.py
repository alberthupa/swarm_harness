"""Shared WorkspacePort adapter conformance kit (M7-T1, arch §10.5.1, §16.1).

Every WorkspacePort adapter (the in-memory fake, the git adapter on a real repo, and the git
adapter's shadow-repo fallback) must pass these behavioural contracts unchanged.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

from swarm_harness.core.domain import (
    BASE_REF,
    ROOT_TREE_ID,
    MergeStatus,
    RunId,
    TreeKind,
    WorkspaceError,
    WorkspacePort,
)


@dataclass(frozen=True, slots=True)
class WorkspaceConformanceContext:
    """Adapter-specific factories supplied to the shared kit."""

    # Build a fresh adapter rooted at `runs_root` (a second instance simulates a daemon restart).
    make_port: Callable[[Path], WorkspacePort]
    # Create a project directory with `files`; return its path (git repo or plain dir).
    make_source: Callable[[Path, Mapping[str, str]], str]
    # Edit a tree's working copy the way an agent would.
    write: Callable[[WorkspacePort, RunId, str, str, str], None]
    expected_backend: str


def plain_source(dest: Path, files: Mapping[str, str]) -> str:
    """A plain (non-git) project directory with `files`."""
    for rel, text in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return str(dest)


GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


def make_fixture_repo(dest: Path, files: Mapping[str, str]) -> str:
    """A user project repo: one commit with `files`, plus an uncommitted edit that must not leak."""
    plain_source(dest, files)
    env = {**os.environ, **GIT_ENV}
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"],
    ):
        subprocess.run(argv, cwd=dest, env=env, check=True, capture_output=True)
    (dest / "README.md").write_text("uncommitted user edit\n", encoding="utf-8")
    return str(dest)


RUN = RunId("run_ws_conf")
SEED = {"README.md": "hello\n", "src/app.py": "x = 1\n"}


def _init(ctx: WorkspaceConformanceContext, tmp_path: Path) -> WorkspacePort:
    port = ctx.make_port(tmp_path / "runs")
    port.init_run(RUN, source=ctx.make_source(tmp_path / "project", SEED))
    return port


def assert_init_pins_base_and_lists_root(ctx: WorkspaceConformanceContext, tmp_path: Path) -> None:
    port = ctx.make_port(tmp_path / "runs")
    source = ctx.make_source(tmp_path / "project", SEED)
    info = port.init_run(RUN, source=source)
    assert info.backend.value == ctx.expected_backend
    assert info.root.tree_id == ROOT_TREE_ID
    assert info.root.kind is TreeKind.ROOT
    assert info.root.head == info.base_sha
    assert port.resolve(RUN, BASE_REF) == info.base_sha
    assert port.read_file(RUN, BASE_REF, "README.md") == "hello\n"
    assert port.read_file(RUN, BASE_REF, "missing.txt") is None
    assert [t.tree_id for t in port.list_trees(RUN)] == [ROOT_TREE_ID]
    # The run vault lives outside the user's checkout.
    assert not Path(info.root.path).resolve().is_relative_to(Path(source).resolve())
    with pytest.raises(WorkspaceError):
        port.init_run(RUN, source=source)


def assert_create_commit_and_handoff_by_ref(
    ctx: WorkspaceConformanceContext, tmp_path: Path
) -> None:
    port = _init(ctx, tmp_path)
    base = port.resolve(RUN, BASE_REF)
    tree = port.create(RUN, "cand-a", base_ref=BASE_REF, owner_agent_id="ada")
    assert tree.head == base
    assert tree.kind is TreeKind.CANDIDATE
    assert tree.owner_agent_id == "ada"
    assert tree.branch.endswith("cand-a")
    assert Path(tree.path).is_dir()

    # A clean snapshot is a no-op that still reports the commit id.
    clean = port.snapshot(RUN, "cand-a", "noop")
    assert (clean.changed, clean.commit) == (False, base)

    ctx.write(port, RUN, "cand-a", "src/app.py", "x = 2\n")
    done = port.snapshot(RUN, "cand-a", "bump x")
    assert done.changed
    assert done.previous_commit == base
    assert done.commit != base
    assert port.resolve(RUN, "cand-a") == done.commit
    assert port.read_file(RUN, done.commit, "src/app.py") == "x = 2\n"
    # Base is untouched (hand-off is by ref; the user's tree and base never move).
    assert port.read_file(RUN, BASE_REF, "src/app.py") == "x = 1\n"

    with pytest.raises(WorkspaceError):
        port.create(RUN, "cand-a", base_ref=BASE_REF)
    for bad in ("root", "view", "../x", "a b", ""):
        with pytest.raises(WorkspaceError):
            port.create(RUN, bad, base_ref=BASE_REF)
    with pytest.raises(WorkspaceError):
        port.create(RUN, "cand-z", base_ref="no-such-ref")
    with pytest.raises(WorkspaceError):
        port.snapshot(RUN, "ghost", "x")


def assert_branch_checkout_and_diff(ctx: WorkspaceConformanceContext, tmp_path: Path) -> None:
    port = _init(ctx, tmp_path)
    port.create(RUN, "cand-a", base_ref=BASE_REF)
    ctx.write(port, RUN, "cand-a", "README.md", "hello from a\n")
    a1 = port.snapshot(RUN, "cand-a", "a1").commit

    synth = port.branch(RUN, "cand-a", "synth", kind=TreeKind.CANDIDATE, owner_agent_id="bo")
    assert synth.head == a1
    assert synth.parent_tree == "cand-a"
    assert synth.owner_agent_id == "bo"

    diff = port.diff(RUN, BASE_REF, "cand-a")
    assert "README.md" in diff
    assert "hello from a" in diff
    assert port.diff(RUN, "cand-a", "synth") == ""

    moved = port.checkout(RUN, "synth", BASE_REF)
    assert moved.head == port.resolve(RUN, BASE_REF)
    assert port.resolve(RUN, "cand-a") == a1, "checkout moves only its own tree"

    ctx.write(port, RUN, "synth", "README.md", "dirty\n")
    with pytest.raises(WorkspaceError) as excinfo:
        port.checkout(RUN, "synth", "cand-a")
    assert excinfo.value.code == "dirty_tree"


def assert_merge_clean_up_to_date_and_conflict(
    ctx: WorkspaceConformanceContext, tmp_path: Path
) -> None:
    port = _init(ctx, tmp_path)
    port.create(RUN, "cand-a", base_ref=BASE_REF)
    port.create(RUN, "cand-b", base_ref=BASE_REF)
    port.create(RUN, "integration", base_ref=BASE_REF, kind=TreeKind.INTEGRATION)
    ctx.write(port, RUN, "cand-a", "a.txt", "from a\n")
    a1 = port.snapshot(RUN, "cand-a", "a").commit
    ctx.write(port, RUN, "cand-b", "b.txt", "from b\n")
    b1 = port.snapshot(RUN, "cand-b", "b").commit

    first = port.merge(RUN, "integration", "cand-a")
    assert first.status is MergeStatus.MERGED
    assert first.source_commit == a1
    assert first.commit != first.previous_commit
    second = port.merge(RUN, "integration", "cand-b")
    assert second.status is MergeStatus.MERGED
    assert second.previous_commit == first.commit
    assert port.read_file(RUN, "integration", "a.txt") == "from a\n"
    assert port.read_file(RUN, "integration", "b.txt") == "from b\n"
    assert port.resolve(RUN, "integration") == second.commit

    again = port.merge(RUN, "integration", b1)
    assert again.status is MergeStatus.UP_TO_DATE
    assert again.commit == second.commit

    # Conflict: both sides edit the same file differently. Recorded, never silently lost.
    ctx.write(port, RUN, "cand-a", "README.md", "A wins\n")
    port.snapshot(RUN, "cand-a", "a2")
    ctx.write(port, RUN, "cand-b", "README.md", "B wins\n")
    port.snapshot(RUN, "cand-b", "b2")
    port.merge(RUN, "integration", "cand-a")
    before = port.resolve(RUN, "integration")
    clash = port.merge(RUN, "integration", "cand-b")
    assert clash.status is MergeStatus.CONFLICT
    assert clash.conflicts == ("README.md",)
    assert clash.commit == before
    assert port.resolve(RUN, "integration") == before, "a conflict leaves the head unchanged"
    assert port.read_file(RUN, "integration", "README.md") == "A wins\n"
    # The tree is left clean (merge aborted), so later operations still work.
    assert port.snapshot(RUN, "integration", "after conflict").changed is False


def assert_promote_and_views(ctx: WorkspaceConformanceContext, tmp_path: Path) -> None:
    port = _init(ctx, tmp_path)
    port.create(RUN, "cand-a", base_ref=BASE_REF)
    port.create(RUN, "cand-b", base_ref=BASE_REF)
    ctx.write(port, RUN, "cand-a", "a.txt", "a\n")
    a1 = port.snapshot(RUN, "cand-a", "a").commit

    promoted = port.promote(RUN, "cand-a", "accepted")
    assert promoted.commit == a1
    assert promoted.ref == "refs/heads/promoted/accepted"
    assert port.resolve(RUN, promoted.ref) == a1
    with pytest.raises(WorkspaceError):
        port.promote(RUN, "cand-a", "refs/heads/main")

    view = port.bind_view(RUN, "ada", "cand-a")
    trees = {t.tree_id: t for t in port.list_trees(RUN)}
    assert os.path.realpath(view) == os.path.realpath(trees["cand-a"].path)
    again = port.bind_view(RUN, "ada", "cand-b")
    assert again == view, "the view path is stable across switches"
    assert os.path.realpath(view) == os.path.realpath(trees["cand-b"].path)


def assert_bundle_restores_the_forest(ctx: WorkspaceConformanceContext, tmp_path: Path) -> None:
    port = _init(ctx, tmp_path)
    port.create(RUN, "cand-a", base_ref=BASE_REF)
    port.create(RUN, "integration", base_ref=BASE_REF, kind=TreeKind.INTEGRATION)
    ctx.write(port, RUN, "cand-a", "a.txt", "a\n")
    port.snapshot(RUN, "cand-a", "a")
    port.merge(RUN, "integration", "cand-a")
    port.promote(RUN, "integration", "accepted")
    trees = tuple(port.list_trees(RUN))
    base = port.resolve(RUN, BASE_REF)

    bundle = port.bundle(RUN)
    assert Path(bundle.path).is_file()
    assert bundle.heads == {t.tree_id: t.head for t in trees}

    # A brand-new adapter (daemon restart, worktrees cleaned up) rebuilds the forest.
    fresh = ctx.make_port(tmp_path / "restored")
    restored = {t.tree_id: t for t in fresh.restore(RUN, bundle.path, trees, base_sha=base)}
    assert {k: v.head for k, v in restored.items()} == {t.tree_id: t.head for t in trees}
    assert {k: v.kind for k, v in restored.items()} == {t.tree_id: t.kind for t in trees}
    assert fresh.resolve(RUN, BASE_REF) == base
    assert fresh.read_file(RUN, "integration", "a.txt") == "a\n"
    assert fresh.resolve(RUN, "refs/heads/promoted/accepted") == port.resolve(RUN, "integration")
    # The restored forest is live: work continues on it.
    ctx.write(fresh, RUN, "cand-a", "a.txt", "a2\n")
    assert fresh.snapshot(RUN, "cand-a", "a2").changed


ALL_WORKSPACE_ASSERTIONS: tuple[Callable[[WorkspaceConformanceContext, Path], None], ...] = (
    assert_init_pins_base_and_lists_root,
    assert_create_commit_and_handoff_by_ref,
    assert_branch_checkout_and_diff,
    assert_merge_clean_up_to_date_and_conflict,
    assert_promote_and_views,
    assert_bundle_restores_the_forest,
)

__all__ = [
    "ALL_WORKSPACE_ASSERTIONS",
    "GIT_ENV",
    "WorkspaceConformanceContext",
    "make_fixture_repo",
    "plain_source",
]
