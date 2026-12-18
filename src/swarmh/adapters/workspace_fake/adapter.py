"""In-memory WorkspacePort double with content-addressed commits (M7-T1, arch §10.5.1, §16.1).

File contents and commits live in memory, so tests are fast and deterministic. The directories
under `root/<run_id>/trees/`, the per-agent view symlinks, and `repo.bundle` (JSON) are real files,
so cwd and realpath behaviour (M7-T4) and bundle replay work just like the git adapter.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from swarmh.core.domain import (
    BASE_REF,
    ROOT_TREE_ID,
    VIEW_DIR_NAME,
    BundleOutcome,
    CommitOutcome,
    MergeOutcome,
    MergeStatus,
    PromoteOutcome,
    RunId,
    RunRootInfo,
    SnapshotEntry,
    TreeInfo,
    TreeKind,
    WorkspaceBackend,
    WorkspaceError,
    promoted_ref_name,
    tree_branch_name,
    validate_tree_id,
)

Files = dict[str, str]


@dataclass(frozen=True, slots=True)
class _Commit:
    parents: tuple[str, ...]
    files: Mapping[str, str]
    message: str
    modes: Mapping[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _Tree:
    tree_id: str
    kind: TreeKind
    head: str
    working: Files
    path: str
    base_ref: str | None = None
    owner_agent_id: str | None = None
    parent_tree: str | None = None
    working_modes: dict[str, str] = field(default_factory=dict)

    def info(self) -> TreeInfo:
        return TreeInfo(
            tree_id=self.tree_id,
            kind=self.kind,
            branch=tree_branch_name(self.tree_id),
            head=self.head,
            path=self.path,
            base_ref=self.base_ref,
            owner_agent_id=self.owner_agent_id,
            parent_tree=self.parent_tree,
        )


@dataclass(slots=True)
class _Run:
    run_dir: Path
    base_sha: str
    commits: dict[str, _Commit] = field(default_factory=dict)
    trees: dict[str, _Tree] = field(default_factory=dict)
    refs: dict[str, str] = field(default_factory=dict)


def _commit_id(parents: Sequence[str], files: Mapping[str, str], message: str) -> str:
    encoded = json.dumps(
        {"parents": list(parents), "files": dict(sorted(files.items())), "message": message},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha1(encoded, usedforsecurity=False).hexdigest()


def _read_source(source: str) -> Files:
    root = Path(source)
    if not root.is_dir():
        msg = f"Workspace source '{source}' is not a directory"
        raise WorkspaceError(msg, code="invalid_source")
    files: Files = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts or not path.is_file():
            continue
        with contextlib.suppress(UnicodeDecodeError):
            files[rel.as_posix()] = path.read_text(encoding="utf-8")
    return files


class FakeWorkspaceAdapter:
    """Deterministic in-memory forest implementing `WorkspacePort` (plus test edit hooks)."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)
        self._runs: dict[RunId, _Run] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ helpers

    def _run(self, run_id: RunId) -> _Run:
        run = self._runs.get(run_id)
        if run is None:
            msg = f"Run '{run_id}' has no workspace; call init_run first"
            raise WorkspaceError(msg, code="workspace_not_initialized")
        return run

    def _tree(self, run: _Run, tree_id: str) -> _Tree:
        tree = run.trees.get(tree_id)
        if tree is None:
            msg = f"Unknown tree '{tree_id}'"
            raise WorkspaceError(msg, code="unknown_tree")
        return tree

    def _store(
        self,
        run: _Run,
        parents: Sequence[str],
        files: Mapping[str, str],
        msg: str,
        *,
        modes: Mapping[str, str] | None = None,
    ) -> str:
        sha = _commit_id(parents, files, msg)
        run.commits.setdefault(
            sha, _Commit(tuple(parents), dict(files), msg, dict(modes) if modes else {})
        )
        return sha

    def _resolve(self, run: _Run, ref: str) -> str:
        if ref == BASE_REF:
            return run.base_sha
        if ref in run.trees:
            return run.trees[ref].head
        for candidate in (ref, f"refs/heads/{ref}"):
            if candidate in run.refs:
                return run.refs[candidate]
        if ref in run.commits:
            return ref
        matches = [sha for sha in run.commits if len(ref) >= 7 and sha.startswith(ref)]
        if len(matches) == 1:
            return matches[0]
        msg = f"Unknown ref '{ref}'"
        raise WorkspaceError(msg, code="unknown_ref")

    def _ancestors(self, run: _Run, sha: str) -> set[str]:
        seen: set[str] = set()
        queue: deque[str] = deque([sha])
        while queue:
            cur = queue.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            queue.extend(run.commits[cur].parents)
        return seen

    def _merge_base(self, run: _Run, a: str, b: str) -> str | None:
        common = self._ancestors(run, a) & self._ancestors(run, b)
        if not common:
            return None
        # The best common ancestor is the one no other common ancestor descends from.
        for sha in sorted(common):
            if not any(sha != other and sha in self._ancestors(run, other) for other in common):
                return sha
        return sorted(common)[0]

    def _require_clean(self, tree: _Tree, run: _Run) -> None:
        if tree.working != dict(run.commits[tree.head].files):
            msg = f"Tree '{tree.tree_id}' has uncommitted changes"
            raise WorkspaceError(msg, code="dirty_tree")

    def _new_tree(
        self,
        run: _Run,
        tree_id: str,
        head: str,
        *,
        kind: TreeKind,
        base_ref: str | None,
        owner_agent_id: str | None,
        parent_tree: str | None,
    ) -> _Tree:
        validate_tree_id(tree_id)
        if tree_id in run.trees:
            msg = f"Tree '{tree_id}' already exists"
            raise WorkspaceError(msg, code="tree_exists")
        path = run.run_dir / "trees" / tree_id
        path.mkdir(parents=True, exist_ok=True)
        tree = _Tree(
            tree_id=tree_id,
            kind=kind,
            head=head,
            working=dict(run.commits[head].files),
            path=str(path),
            base_ref=base_ref,
            owner_agent_id=owner_agent_id,
            parent_tree=parent_tree,
        )
        run.trees[tree_id] = tree
        return tree

    # ------------------------------------------------------------------ test hooks

    def write_file(
        self, run_id: RunId, tree_id: str, path: str, content: str, *, mode: str = "100644"
    ) -> None:
        """Edit a tree's working copy (what an agent would do in its cwd)."""
        with self._lock:
            tree = self._tree(self._run(run_id), tree_id)
            tree.working[path] = content
            if mode != "100644":
                tree.working_modes[path] = mode
            else:
                tree.working_modes.pop(path, None)

    def delete_file(self, run_id: RunId, tree_id: str, path: str) -> None:
        with self._lock:
            tree = self._tree(self._run(run_id), tree_id)
            tree.working.pop(path, None)
            tree.working_modes.pop(path, None)

    def working_file(self, run_id: RunId, tree_id: str, path: str) -> str | None:
        with self._lock:
            return self._tree(self._run(run_id), tree_id).working.get(path)

    # ------------------------------------------------------------------ WorkspacePort

    def init_run(self, run_id: RunId, *, source: str, base_ref: str = "HEAD") -> RunRootInfo:
        with self._lock:
            if run_id in self._runs:
                msg = f"Run '{run_id}' workspace already initialized"
                raise WorkspaceError(msg, code="workspace_exists")
            files = _read_source(source)
            run_dir = self._root / str(run_id)
            (run_dir / "trees" / VIEW_DIR_NAME).mkdir(parents=True, exist_ok=True)
            run = _Run(run_dir=run_dir, base_sha="")
            run.base_sha = self._store(run, (), files, f"base {base_ref} of {Path(source).name}")
            self._runs[run_id] = run
            root_path = run_dir / "trees" / ROOT_TREE_ID
            root_path.mkdir(parents=True, exist_ok=True)
            root = _Tree(
                tree_id=ROOT_TREE_ID,
                kind=TreeKind.ROOT,
                head=run.base_sha,
                working=dict(files),
                path=str(root_path),
                base_ref=BASE_REF,
            )
            run.trees[ROOT_TREE_ID] = root
            return RunRootInfo(
                base_sha=run.base_sha,
                backend=WorkspaceBackend.FAKE,
                run_dir=str(run_dir),
                root=root.info(),
            )

    def create(
        self,
        run_id: RunId,
        tree_id: str,
        *,
        base_ref: str,
        kind: TreeKind = TreeKind.CANDIDATE,
        owner_agent_id: str | None = None,
    ) -> TreeInfo:
        with self._lock:
            run = self._run(run_id)
            head = self._resolve(run, base_ref)
            return self._new_tree(
                run,
                tree_id,
                head,
                kind=kind,
                base_ref=base_ref,
                owner_agent_id=owner_agent_id,
                parent_tree=base_ref if base_ref in run.trees else None,
            ).info()

    def checkout(self, run_id: RunId, tree_id: str, ref: str) -> TreeInfo:
        with self._lock:
            run = self._run(run_id)
            tree = self._tree(run, tree_id)
            self._require_clean(tree, run)
            tree.head = self._resolve(run, ref)
            tree.working = dict(run.commits[tree.head].files)
            return tree.info()

    def branch(
        self,
        run_id: RunId,
        source_tree: str,
        new_tree_id: str,
        *,
        kind: TreeKind = TreeKind.CANDIDATE,
        owner_agent_id: str | None = None,
    ) -> TreeInfo:
        with self._lock:
            run = self._run(run_id)
            source = self._tree(run, source_tree)
            return self._new_tree(
                run,
                new_tree_id,
                source.head,
                kind=kind,
                base_ref=source_tree,
                owner_agent_id=owner_agent_id,
                parent_tree=source_tree,
            ).info()

    def snapshot(self, run_id: RunId, tree_id: str, message: str) -> CommitOutcome:
        with self._lock:
            run = self._run(run_id)
            tree = self._tree(run, tree_id)
            previous = tree.head
            if tree.working == dict(run.commits[previous].files) and tree.working_modes == dict(
                run.commits[previous].modes
            ):
                return CommitOutcome(tree_id, previous, previous, changed=False)
            tree.head = self._store(
                run, (previous,), tree.working, message or "snapshot", modes=tree.working_modes
            )
            return CommitOutcome(tree_id, previous, tree.head, changed=True)

    def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> MergeOutcome:
        with self._lock:
            run = self._run(run_id)
            tree = self._tree(run, target_tree)
            self._require_clean(tree, run)
            source = self._resolve(run, source_ref)
            previous = tree.head
            if source in self._ancestors(run, previous):
                return MergeOutcome(
                    target_tree, MergeStatus.UP_TO_DATE, source_ref, source, previous, previous
                )
            base_sha = self._merge_base(run, previous, source)
            base = dict(run.commits[base_sha].files) if base_sha is not None else {}
            ours = dict(run.commits[previous].files)
            theirs = dict(run.commits[source].files)
            merged: Files = {}
            conflicts: list[str] = []
            for path in sorted(set(base) | set(ours) | set(theirs)):
                b, o, t = base.get(path), ours.get(path), theirs.get(path)
                if o == t or t == b:
                    result = o
                elif o == b:
                    result = t
                else:
                    conflicts.append(path)
                    continue
                if result is not None:
                    merged[path] = result
            if conflicts:
                return MergeOutcome(
                    target_tree,
                    MergeStatus.CONFLICT,
                    source_ref,
                    source,
                    previous,
                    previous,
                    tuple(conflicts),
                )
            tree.head = self._store(
                run, (previous, source), merged, f"merge {source_ref} into {target_tree}"
            )
            tree.working = dict(merged)
            return MergeOutcome(
                target_tree, MergeStatus.MERGED, source_ref, source, previous, tree.head
            )

    def diff(self, run_id: RunId, base_ref: str, head_ref: str) -> str:
        with self._lock:
            run = self._run(run_id)
            a = run.commits[self._resolve(run, base_ref)].files
            b = run.commits[self._resolve(run, head_ref)].files
            chunks: list[str] = []
            for path in sorted(set(a) | set(b)):
                if a.get(path) == b.get(path):
                    continue
                chunks.extend(
                    difflib.unified_diff(
                        (a.get(path) or "").splitlines(keepends=True),
                        (b.get(path) or "").splitlines(keepends=True),
                        fromfile=f"a/{path}" if path in a else "/dev/null",
                        tofile=f"b/{path}" if path in b else "/dev/null",
                    )
                )
            return "".join(line if line.endswith("\n") else line + "\n" for line in chunks)

    def promote(self, run_id: RunId, tree_id: str, target_ref: str) -> PromoteOutcome:
        with self._lock:
            run = self._run(run_id)
            tree = self._tree(run, tree_id)
            ref = promoted_ref_name(target_ref)
            run.refs[ref] = tree.head
            return PromoteOutcome(tree_id, target_ref, ref, tree.head)

    def list_trees(self, run_id: RunId) -> Sequence[TreeInfo]:
        with self._lock:
            run = self._run(run_id)
            return tuple(run.trees[k].info() for k in sorted(run.trees))

    def resolve(self, run_id: RunId, ref: str) -> str:
        with self._lock:
            return self._resolve(self._run(run_id), ref)

    def read_file(self, run_id: RunId, ref: str, path: str) -> str | None:
        with self._lock:
            run = self._run(run_id)
            return run.commits[self._resolve(run, ref)].files.get(path)

    # ------------------------------------------------------------------ SnapshotReader

    def manifest(self, run_id: RunId, ref: str) -> tuple[SnapshotEntry, ...]:
        with self._lock:
            run = self._run(run_id)
            commit = run.commits[self._resolve(run, ref)]
            entries: list[SnapshotEntry] = []
            for rel_path, text in sorted(commit.files.items()):
                raw = text.encode("utf-8")
                mode = commit.modes.get(rel_path, "100644")
                entries.append(
                    SnapshotEntry(
                        path=rel_path,
                        mode=mode,
                        size=len(raw),
                        sha256=hashlib.sha256(raw).hexdigest(),
                    )
                )
            return tuple(entries)

    def read_bytes(self, run_id: RunId, ref: str, path: str, *, max_bytes: int) -> bytes | None:
        with self._lock:
            run = self._run(run_id)
            text = run.commits[self._resolve(run, ref)].files.get(path)
            if text is None:
                return None
            raw = text.encode("utf-8")
            if len(raw) > max_bytes:
                msg = f"File '{path}' exceeds max_bytes ({len(raw)} > {max_bytes})"
                raise WorkspaceError(msg, code="file_too_large")
            return raw

    def bind_view(self, run_id: RunId, agent_id: str, tree_id: str) -> str:
        with self._lock:
            run = self._run(run_id)
            tree = self._tree(run, tree_id)
            view = run.run_dir / "trees" / VIEW_DIR_NAME / validate_tree_id(agent_id)
            tmp = view.with_name(f".{agent_id}.tmp")
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            tmp.symlink_to(tree.path, target_is_directory=True)
            tmp.replace(view)  # atomic swap: a reader never sees a missing view
            return str(view)

    def bundle(self, run_id: RunId) -> BundleOutcome:
        with self._lock:
            run = self._run(run_id)
            heads = {tid: t.head for tid, t in run.trees.items()}
            refs = {tree_branch_name(tid): sha for tid, sha in heads.items()} | dict(run.refs)
            data = {
                "base_sha": run.base_sha,
                "commits": {
                    sha: {"parents": list(c.parents), "files": dict(c.files), "message": c.message}
                    for sha, c in sorted(run.commits.items())
                },
                "refs": dict(sorted(refs.items())),
            }
            path = run.run_dir / "repo.bundle"
            path.write_text(json.dumps(data, sort_keys=True, indent=1), encoding="utf-8")
            return BundleOutcome(path=str(path), heads=heads, refs=refs)

    def restore(
        self,
        run_id: RunId,
        bundle_path: str,
        trees: Sequence[TreeInfo],
        *,
        base_sha: str,
    ) -> Sequence[TreeInfo]:
        with self._lock:
            data = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
            run_dir = self._root / str(run_id)
            (run_dir / "trees" / VIEW_DIR_NAME).mkdir(parents=True, exist_ok=True)
            run = _Run(run_dir=run_dir, base_sha=base_sha)
            for sha, raw in data["commits"].items():
                run.commits[sha] = _Commit(
                    tuple(raw["parents"]), dict(raw["files"]), str(raw["message"])
                )
            if base_sha not in run.commits:
                msg = f"Bundle is missing base commit {base_sha}"
                raise WorkspaceError(msg, code="missing_commit")
            run.refs = {k: v for k, v in data["refs"].items() if k.startswith("refs/")}
            for info in trees:
                if info.head not in run.commits:
                    msg = f"Bundle is missing commit {info.head} of tree '{info.tree_id}'"
                    raise WorkspaceError(msg, code="missing_commit")
                path = run_dir / "trees" / info.tree_id
                path.mkdir(parents=True, exist_ok=True)
                run.trees[info.tree_id] = _Tree(
                    tree_id=info.tree_id,
                    kind=info.kind,
                    head=info.head,
                    working=dict(run.commits[info.head].files),
                    path=str(path),
                    base_ref=info.base_ref,
                    owner_agent_id=info.owner_agent_id,
                    parent_tree=info.parent_tree,
                )
            if ROOT_TREE_ID not in run.trees:
                root_path = run_dir / "trees" / ROOT_TREE_ID
                root_path.mkdir(parents=True, exist_ok=True)
                run.trees[ROOT_TREE_ID] = _Tree(
                    tree_id=ROOT_TREE_ID,
                    kind=TreeKind.ROOT,
                    head=base_sha,
                    working=dict(run.commits[base_sha].files),
                    path=str(root_path),
                    base_ref=BASE_REF,
                )
            self._runs[run_id] = run
            return tuple(run.trees[k].info() for k in sorted(run.trees))


__all__ = ["FakeWorkspaceAdapter"]
