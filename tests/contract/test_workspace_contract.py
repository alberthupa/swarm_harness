"""WorkspacePort conformance: the fake first, then the git adapter (repo + shadow) — M7-T1/T2."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from swarm_harness.adapters.workspace_fake import FakeWorkspaceAdapter
from swarm_harness.adapters.workspace_git import GitWorkspaceAdapter
from swarm_harness.core.domain import RunId, WorkspacePort
from tests.contract.workspace_conformance import (
    ALL_WORKSPACE_ASSERTIONS,
    WorkspaceConformanceContext,
)


def _plain_source(dest: Path, files: Mapping[str, str]) -> str:
    for rel, text in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return str(dest)


def _fake_write(port: WorkspacePort, run_id: RunId, tree_id: str, path: str, text: str) -> None:
    assert isinstance(port, FakeWorkspaceAdapter)
    port.write_file(run_id, tree_id, path, text)


FAKE = WorkspaceConformanceContext(
    make_port=FakeWorkspaceAdapter,
    make_source=_plain_source,
    write=_fake_write,
    expected_backend="fake",
)


def _ids(fn: Callable[..., None]) -> str:
    return fn.__name__.removeprefix("assert_")


@pytest.mark.parametrize("assertion", ALL_WORKSPACE_ASSERTIONS, ids=_ids)
def test_fake_workspace_conformance(
    assertion: Callable[[WorkspaceConformanceContext, Path], None], tmp_path: Path
) -> None:
    assertion(FAKE, tmp_path)


# --------------------------------------------------------------------------- git adapter (M7-T2)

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
    _plain_source(dest, files)
    env = {**os.environ, **GIT_ENV}
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "-A"],
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"],
    ):
        subprocess.run(argv, cwd=dest, env=env, check=True, capture_output=True)
    (dest / "README.md").write_text("uncommitted user edit\n", encoding="utf-8")
    return str(dest)


def _fs_write(port: WorkspacePort, run_id: RunId, tree_id: str, path: str, text: str) -> None:
    tree = {t.tree_id: t for t in port.list_trees(run_id)}[tree_id]
    target = Path(tree.path) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


GIT_REPO = WorkspaceConformanceContext(
    make_port=GitWorkspaceAdapter,
    make_source=make_fixture_repo,
    write=_fs_write,
    expected_backend="git",
)
GIT_SHADOW = WorkspaceConformanceContext(
    make_port=GitWorkspaceAdapter,
    make_source=_plain_source,
    write=_fs_write,
    expected_backend="shadow",
)


@pytest.mark.parametrize("assertion", ALL_WORKSPACE_ASSERTIONS, ids=_ids)
def test_git_workspace_conformance_on_fixture_repo(
    assertion: Callable[[WorkspaceConformanceContext, Path], None], tmp_path: Path
) -> None:
    assertion(GIT_REPO, tmp_path)


@pytest.mark.parametrize("assertion", ALL_WORKSPACE_ASSERTIONS, ids=_ids)
def test_git_workspace_conformance_on_shadow_repo(
    assertion: Callable[[WorkspaceConformanceContext, Path], None], tmp_path: Path
) -> None:
    assertion(GIT_SHADOW, tmp_path)


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    proc = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def test_git_run_root_pins_base_sha_and_never_touches_the_user_repo(tmp_path: Path) -> None:
    project = Path(make_fixture_repo(tmp_path / "project", {"README.md": "v1\n"}))
    first = _git(project, "rev-parse", "HEAD")
    (project / "README.md").write_text("v2\n", encoding="utf-8")
    _git(project, "-c", "commit.gpgsign=false", "commit", "-q", "-am", "v2")
    (project / "README.md").write_text("uncommitted\n", encoding="utf-8")
    refs_before = _git(project, "for-each-ref")
    status_before = _git(project, "status", "--porcelain")

    port = GitWorkspaceAdapter(tmp_path / "runs")
    run = RunId("run_git_only")
    info = port.init_run(run, source=str(project), base_ref=first)
    assert info.base_sha == first
    assert port.read_file(run, "base", "README.md") == "v1\n"
    port.create(run, "cand-a", base_ref="base")
    _fs_write(port, run, "cand-a", "README.md", "agent edit\n")
    port.commit(run, "cand-a", "edit")
    port.promote(run, "cand-a", "accepted")
    port.bundle(run)

    # The user's repo: same refs, same dirty working copy, no remote pointing back at the run.
    assert _git(project, "for-each-ref") == refs_before
    assert _git(project, "status", "--porcelain") == status_before
    assert (project / "README.md").read_text(encoding="utf-8") == "uncommitted\n"
    assert _git(Path(info.root.path), "remote") == ""


def test_git_shadow_repo_snapshots_a_plain_directory(tmp_path: Path) -> None:
    project = Path(_plain_source(tmp_path / "plain", {"notes.txt": "n\n"}))
    port = GitWorkspaceAdapter(tmp_path / "runs")
    run = RunId("run_shadow_only")
    info = port.init_run(run, source=str(project))
    assert info.backend.value == "shadow"
    assert not (project / ".git").exists(), "the shadow repo lives in the run vault"
    assert port.read_file(run, "base", "notes.txt") == "n\n"
