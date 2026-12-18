"""Git multi-tree WorkspacePort adapter (M7-T2, arch §10.5, §10.5.1, §13.2, ADR 0015).

Layout under `runs_root/<run_id>/` (arch §13.2):

    trees/root/          private clone (or shadow repo) pinned at base_sha; owns the object store
    trees/<tree_id>/     one `git worktree` per candidate / agent / integration / sub-run tree,
                         on branch `swarm/<tree_id>`
    trees/view/<agent>   stable per-agent cwd: a symlink to the agent's current tree
    repo.bundle          `git bundle --all`: every tree branch, promoted ref and commit
    forest.json          adapter-private metadata cache (kind/owner/parent per tree)

The user's project is only *read* (cloned at `base_sha`); it is never modified. A plain,
non-git directory gets an ephemeral shadow repo whose first commit is the base. Git runs with
an isolated config (no global/system config, hooks or signing) and a fixed identity, so runs
behave the same on every machine.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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

_GIT_CONFIG = (
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "advice.detachedHead=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "gc.auto=0",
)


class GitWorkspaceAdapter:
    """`WorkspacePort` over real git worktrees, with a shadow-repo fallback for plain dirs."""

    def __init__(
        self,
        runs_root: str | os.PathLike[str],
        *,
        git: str = "git",
        author_name: str = "swarmh",
        author_email: str = "swarmh@localhost",
        timeout_s: float = 120.0,
    ) -> None:
        self._runs_root = Path(runs_root)
        self._git = git
        self._timeout_s = timeout_s
        self._lock = threading.RLock()
        self._env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
            "LC_ALL": "C",
        }

    # ------------------------------------------------------------------ plumbing

    def _run_git(
        self, cwd: Path, *args: str, check: bool = True, code: str = "git_failed"
    ) -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(
                [self._git, *_GIT_CONFIG, *args],
                cwd=str(cwd),
                env=self._env,
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            msg = f"git {' '.join(args[:2])} failed: {exc}"
            raise WorkspaceError(msg, code=code) from exc
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            msg = f"git {' '.join(args[:2])} failed: {detail[-1] if detail else proc.returncode}"
            raise WorkspaceError(msg, code=code)
        return proc

    def _out(self, cwd: Path, *args: str, code: str = "git_failed") -> str:
        return self._run_git(cwd, *args, code=code).stdout.strip()

    def _run_dir(self, run_id: RunId) -> Path:
        return self._runs_root / str(run_id)

    def _repo(self, run_id: RunId) -> Path:
        return self._run_dir(run_id) / "trees" / ROOT_TREE_ID

    def _meta_path(self, run_id: RunId) -> Path:
        return self._run_dir(run_id) / "forest.json"

    def _load_meta(self, run_id: RunId) -> dict[str, Any]:
        path = self._meta_path(run_id)
        if not path.is_file():
            msg = f"Run '{run_id}' has no workspace; call init_run first"
            raise WorkspaceError(msg, code="workspace_not_initialized")
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return data

    def _save_meta(self, run_id: RunId, meta: Mapping[str, Any]) -> None:
        path = self._meta_path(run_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, sort_keys=True, indent=1), encoding="utf-8")
        tmp.replace(path)

    def _tree_meta(self, meta: Mapping[str, Any], tree_id: str) -> Mapping[str, Any]:
        tree = meta["trees"].get(tree_id)
        if tree is None:
            msg = f"Unknown tree '{tree_id}'"
            raise WorkspaceError(msg, code="unknown_tree")
        result: Mapping[str, Any] = tree
        return result

    def _tree_path(self, run_id: RunId, tree_id: str) -> Path:
        return self._run_dir(run_id) / "trees" / tree_id

    def _head_of(self, run_id: RunId, tree_id: str) -> str:
        return self._out(
            self._repo(run_id), "rev-parse", "--verify", f"refs/heads/{tree_branch_name(tree_id)}"
        )

    def _info(self, run_id: RunId, meta: Mapping[str, Any], tree_id: str) -> TreeInfo:
        tm = self._tree_meta(meta, tree_id)
        return TreeInfo(
            tree_id=tree_id,
            kind=TreeKind(str(tm["kind"])),
            branch=tree_branch_name(tree_id),
            head=self._head_of(run_id, tree_id),
            path=str(self._tree_path(run_id, tree_id)),
            base_ref=tm.get("base_ref"),
            owner_agent_id=tm.get("owner_agent_id"),
            parent_tree=tm.get("parent_tree"),
        )

    def _resolve(self, run_id: RunId, meta: Mapping[str, Any], ref: str) -> str:
        if ref == BASE_REF:
            return str(meta["base_sha"])
        if ref in meta["trees"]:
            return self._head_of(run_id, ref)
        if ref.startswith("-"):
            msg = f"Unknown ref '{ref}'"
            raise WorkspaceError(msg, code="unknown_ref")
        proc = self._run_git(
            self._repo(run_id), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            msg = f"Unknown ref '{ref}'"
            raise WorkspaceError(msg, code="unknown_ref")
        return proc.stdout.strip()

    def _require_clean(self, path: Path, tree_id: str) -> None:
        if self._out(path, "status", "--porcelain", "--untracked-files=all"):
            msg = f"Tree '{tree_id}' has uncommitted changes"
            raise WorkspaceError(msg, code="dirty_tree")

    def _is_ancestor(self, repo: Path, ancestor: str, descendant: str) -> bool:
        proc = self._run_git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
        return proc.returncode == 0

    def _is_git_repo(self, source: Path) -> bool:
        proc = self._run_git(source, "rev-parse", "--is-inside-work-tree", check=False)
        return proc.returncode == 0 and proc.stdout.strip() == "true"

    def _add_worktree(self, run_id: RunId, tree_id: str, sha: str) -> Path:
        path = self._tree_path(run_id, tree_id)
        if path.exists():
            msg = f"Tree path '{path}' already exists"
            raise WorkspaceError(msg, code="tree_exists")
        self._run_git(
            self._repo(run_id),
            "worktree",
            "add",
            "-q",
            "-b",
            tree_branch_name(tree_id),
            str(path),
            sha,
        )
        return path

    def _new_tree(
        self,
        run_id: RunId,
        tree_id: str,
        sha: str,
        *,
        kind: TreeKind,
        base_ref: str | None,
        owner_agent_id: str | None,
        parent_tree: str | None,
    ) -> TreeInfo:
        validate_tree_id(tree_id)
        meta = self._load_meta(run_id)
        if tree_id in meta["trees"]:
            msg = f"Tree '{tree_id}' already exists"
            raise WorkspaceError(msg, code="tree_exists")
        self._add_worktree(run_id, tree_id, sha)
        meta["trees"][tree_id] = {
            "kind": kind.value,
            "base_ref": base_ref,
            "owner_agent_id": owner_agent_id,
            "parent_tree": parent_tree,
        }
        self._save_meta(run_id, meta)
        return self._info(run_id, meta, tree_id)

    # ------------------------------------------------------------------ WorkspacePort

    def init_run(self, run_id: RunId, *, source: str, base_ref: str = "HEAD") -> RunRootInfo:
        with self._lock:
            src = Path(source).resolve()
            if not src.is_dir():
                msg = f"Workspace source '{source}' is not a directory"
                raise WorkspaceError(msg, code="invalid_source")
            run_dir = self._run_dir(run_id)
            repo = self._repo(run_id)
            if self._meta_path(run_id).exists() or repo.exists():
                msg = f"Run '{run_id}' workspace already initialized"
                raise WorkspaceError(msg, code="workspace_exists")
            (run_dir / "trees" / VIEW_DIR_NAME).mkdir(parents=True, exist_ok=True)

            if self._is_git_repo(src):
                backend = WorkspaceBackend.GIT
                base_sha = self._resolve_in_source(src, base_ref)
                top = Path(self._out(src, "rev-parse", "--show-toplevel"))
                self._run_git(
                    run_dir, "clone", "-q", "--no-checkout", "--no-hardlinks", str(top), str(repo)
                )
                self._run_git(repo, "remote", "remove", "origin")
                self._run_git(
                    repo, "checkout", "-q", "-B", tree_branch_name(ROOT_TREE_ID), base_sha
                )
            else:
                backend = WorkspaceBackend.SHADOW
                if base_ref not in {"HEAD", BASE_REF}:
                    msg = f"A non-git source has no ref '{base_ref}'"
                    raise WorkspaceError(msg, code="unknown_ref")
                self._run_git(
                    run_dir, "init", "-q", "-b", tree_branch_name(ROOT_TREE_ID), str(repo)
                )
                shutil.copytree(
                    src,
                    repo,
                    dirs_exist_ok=True,
                    symlinks=True,
                    ignore=shutil.ignore_patterns(".git"),
                )
                self._run_git(repo, "add", "-A")
                self._run_git(
                    repo, "commit", "-q", "--allow-empty", "-m", f"shadow base of {src.name}"
                )
                base_sha = self._out(repo, "rev-parse", "HEAD")

            meta = {
                "base_sha": base_sha,
                "backend": backend.value,
                "source": str(src),
                "trees": {
                    ROOT_TREE_ID: {
                        "kind": TreeKind.ROOT.value,
                        "base_ref": BASE_REF,
                        "owner_agent_id": None,
                        "parent_tree": None,
                    }
                },
            }
            self._save_meta(run_id, meta)
            return RunRootInfo(
                base_sha=base_sha,
                backend=backend,
                run_dir=str(run_dir),
                root=self._info(run_id, meta, ROOT_TREE_ID),
            )

    def _resolve_in_source(self, src: Path, base_ref: str) -> str:
        ref = "HEAD" if base_ref == BASE_REF else base_ref
        proc = self._run_git(
            src, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            msg = f"Source has no commit for ref '{base_ref}'"
            raise WorkspaceError(msg, code="unknown_ref")
        return proc.stdout.strip()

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
            meta = self._load_meta(run_id)
            sha = self._resolve(run_id, meta, base_ref)
            return self._new_tree(
                run_id,
                tree_id,
                sha,
                kind=kind,
                base_ref=base_ref,
                owner_agent_id=owner_agent_id,
                parent_tree=base_ref if base_ref in meta["trees"] else None,
            )

    def checkout(self, run_id: RunId, tree_id: str, ref: str) -> TreeInfo:
        with self._lock:
            meta = self._load_meta(run_id)
            self._tree_meta(meta, tree_id)
            path = self._tree_path(run_id, tree_id)
            self._require_clean(path, tree_id)
            sha = self._resolve(run_id, meta, ref)
            self._run_git(path, "reset", "-q", "--hard", sha)
            return self._info(run_id, meta, tree_id)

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
            meta = self._load_meta(run_id)
            self._tree_meta(meta, source_tree)
            sha = self._head_of(run_id, source_tree)
            return self._new_tree(
                run_id,
                new_tree_id,
                sha,
                kind=kind,
                base_ref=source_tree,
                owner_agent_id=owner_agent_id,
                parent_tree=source_tree,
            )

    def snapshot(self, run_id: RunId, tree_id: str, message: str) -> CommitOutcome:
        with self._lock:
            meta = self._load_meta(run_id)
            self._tree_meta(meta, tree_id)
            path = self._tree_path(run_id, tree_id)
            previous = self._head_of(run_id, tree_id)
            self._run_git(path, "add", "-A")
            staged = self._run_git(path, "diff", "--cached", "--quiet", check=False)
            if staged.returncode == 0:
                return CommitOutcome(tree_id, previous, previous, changed=False)
            self._run_git(path, "commit", "-q", "-m", message or "snapshot")
            return CommitOutcome(tree_id, previous, self._head_of(run_id, tree_id), changed=True)

    def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> MergeOutcome:
        with self._lock:
            meta = self._load_meta(run_id)
            self._tree_meta(meta, target_tree)
            path = self._tree_path(run_id, target_tree)
            self._require_clean(path, target_tree)
            source = self._resolve(run_id, meta, source_ref)
            previous = self._head_of(run_id, target_tree)
            if self._is_ancestor(self._repo(run_id), source, previous):
                return MergeOutcome(
                    target_tree, MergeStatus.UP_TO_DATE, source_ref, source, previous, previous
                )
            proc = self._run_git(
                path,
                "merge",
                "--no-ff",
                "--no-edit",
                "-m",
                f"merge {source_ref} into {target_tree}",
                source,
                check=False,
            )
            if proc.returncode == 0:
                return MergeOutcome(
                    target_tree,
                    MergeStatus.MERGED,
                    source_ref,
                    source,
                    previous,
                    self._head_of(run_id, target_tree),
                )
            conflicts = tuple(
                sorted(
                    line
                    for line in self._out(
                        path, "diff", "--name-only", "--diff-filter=U"
                    ).splitlines()
                    if line
                )
            )
            self._run_git(path, "merge", "--abort", check=False)
            self._run_git(path, "reset", "-q", "--hard", previous)
            if not conflicts:
                detail = (proc.stderr or proc.stdout).strip()
                msg = f"Merge of '{source_ref}' into '{target_tree}' failed: {detail}"
                raise WorkspaceError(msg, code="merge_failed")
            return MergeOutcome(
                target_tree,
                MergeStatus.CONFLICT,
                source_ref,
                source,
                previous,
                previous,
                conflicts,
            )

    def diff(self, run_id: RunId, base_ref: str, head_ref: str) -> str:
        with self._lock:
            meta = self._load_meta(run_id)
            a = self._resolve(run_id, meta, base_ref)
            b = self._resolve(run_id, meta, head_ref)
            return self._run_git(
                self._repo(run_id), "diff", "--no-color", "--no-ext-diff", a, b
            ).stdout

    def promote(self, run_id: RunId, tree_id: str, target_ref: str) -> PromoteOutcome:
        with self._lock:
            meta = self._load_meta(run_id)
            self._tree_meta(meta, tree_id)
            ref = promoted_ref_name(target_ref)
            head = self._head_of(run_id, tree_id)
            self._run_git(self._repo(run_id), "update-ref", ref, head, code="invalid_target_ref")
            return PromoteOutcome(tree_id, target_ref, ref, head)

    def list_trees(self, run_id: RunId) -> Sequence[TreeInfo]:
        with self._lock:
            meta = self._load_meta(run_id)
            return tuple(self._info(run_id, meta, tid) for tid in sorted(meta["trees"]))

    def resolve(self, run_id: RunId, ref: str) -> str:
        with self._lock:
            return self._resolve(run_id, self._load_meta(run_id), ref)

    def read_file(self, run_id: RunId, ref: str, path: str) -> str | None:
        with self._lock:
            sha = self._resolve(run_id, self._load_meta(run_id), ref)
            proc = self._run_git(
                self._repo(run_id), "cat-file", "blob", f"{sha}:{path}", check=False
            )
            return proc.stdout if proc.returncode == 0 else None

    # ------------------------------------------------------------------ SnapshotReader

    def _run_git_bytes(
        self, cwd: Path, *args: str, check: bool = True, code: str = "git_failed"
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            proc = subprocess.run(
                [self._git, *_GIT_CONFIG, *args],
                cwd=str(cwd),
                env=self._env,
                capture_output=True,
                timeout=self._timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            msg = f"git {' '.join(args[:2])} failed: {exc}"
            raise WorkspaceError(msg, code=code) from exc
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
            last = detail.splitlines()[-1] if detail else str(proc.returncode)
            msg = f"git {' '.join(args[:2])} failed: {last}"
            raise WorkspaceError(msg, code=code)
        return proc

    def _hash_git_blob(self, repo: Path, oid: str) -> str:
        """Stream a git blob into SHA-256 without loading arbitrary huge blobs into memory."""
        digest = hashlib.sha256()
        try:
            with subprocess.Popen(
                [self._git, *_GIT_CONFIG, "cat-file", "blob", oid],
                cwd=str(repo),
                env=self._env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as proc:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
                proc.wait(timeout=self._timeout_s)
                if proc.returncode != 0:
                    err = (
                        proc.stderr.read().decode("utf-8", errors="replace").strip()
                        if proc.stderr is not None
                        else str(proc.returncode)
                    )
                    msg = f"git cat-file blob {oid} failed: {err}"
                    raise WorkspaceError(msg, code="git_failed")
        except (OSError, subprocess.TimeoutExpired) as exc:
            msg = f"git cat-file blob {oid} failed: {exc}"
            raise WorkspaceError(msg, code="git_failed") from exc
        return digest.hexdigest()

    def manifest(self, run_id: RunId, ref: str) -> tuple[SnapshotEntry, ...]:
        with self._lock:
            repo = self._repo(run_id)
            sha = self._resolve(run_id, self._load_meta(run_id), ref)
            proc = self._run_git_bytes(repo, "ls-tree", "-r", "-l", "-z", sha)
            entries: list[SnapshotEntry] = []
            for raw_rec in proc.stdout.split(b"\x00"):
                if not raw_rec:
                    continue
                header_b, sep, path_b = raw_rec.partition(b"\t")
                if not sep:
                    continue
                header_parts = header_b.decode("ascii", errors="replace").split()
                if len(header_parts) < 4:
                    continue
                mode, obj_type, oid, size_str = header_parts[:4]
                rel_path = path_b.decode("utf-8", errors="surrogateescape")
                if obj_type == "blob":
                    size = int(size_str) if size_str.isdigit() else 0
                    sha256_hex = self._hash_git_blob(repo, oid)
                else:
                    size = 0
                    sha256_hex = oid
                entries.append(
                    SnapshotEntry(
                        path=rel_path,
                        mode=mode,
                        size=size,
                        sha256=sha256_hex,
                    )
                )
            entries.sort(key=lambda e: e.path)
            return tuple(entries)

    def read_bytes(self, run_id: RunId, ref: str, path: str, *, max_bytes: int) -> bytes | None:
        with self._lock:
            repo = self._repo(run_id)
            sha = self._resolve(run_id, self._load_meta(run_id), ref)
            size_proc = self._run_git(repo, "cat-file", "-s", f"{sha}:{path}", check=False)
            if size_proc.returncode != 0:
                return None
            size_text = size_proc.stdout.strip()
            size = int(size_text) if size_text.isdigit() else 0
            if size > max_bytes:
                msg = f"File '{path}' exceeds max_bytes ({size} > {max_bytes})"
                raise WorkspaceError(msg, code="file_too_large")
            blob_proc = self._run_git_bytes(repo, "cat-file", "blob", f"{sha}:{path}", check=False)
            if blob_proc.returncode != 0:
                return None
            if len(blob_proc.stdout) > max_bytes:
                msg = f"File '{path}' exceeds max_bytes ({len(blob_proc.stdout)} > {max_bytes})"
                raise WorkspaceError(msg, code="file_too_large")
            return blob_proc.stdout

    def bind_view(self, run_id: RunId, agent_id: str, tree_id: str) -> str:
        with self._lock:
            self._tree_meta(self._load_meta(run_id), tree_id)
            views = self._run_dir(run_id) / "trees" / VIEW_DIR_NAME
            views.mkdir(parents=True, exist_ok=True)
            view = views / validate_tree_id(agent_id)
            tmp = views / f".{agent_id}.tmp"
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            tmp.symlink_to(self._tree_path(run_id, tree_id), target_is_directory=True)
            tmp.replace(view)  # atomic swap: a reader never sees a missing view
            return str(view)

    def bundle(self, run_id: RunId) -> BundleOutcome:
        with self._lock:
            meta = self._load_meta(run_id)
            repo = self._repo(run_id)
            path = self._run_dir(run_id) / "repo.bundle"
            tmp = path.with_suffix(".bundle.tmp")
            self._run_git(repo, "bundle", "create", "-q", str(tmp), "--all")
            tmp.replace(path)
            refs: dict[str, str] = {}
            for line in self._out(
                repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads"
            ).splitlines():
                sha, _, name = line.partition(" ")
                refs[name] = sha
            heads = {tid: self._head_of(run_id, tid) for tid in meta["trees"]}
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
            run_dir = self._run_dir(run_id)
            repo = self._repo(run_id)
            if repo.exists() or self._meta_path(run_id).exists():
                msg = f"Run '{run_id}' workspace already exists; restore needs a clean run dir"
                raise WorkspaceError(msg, code="workspace_exists")
            (run_dir / "trees" / VIEW_DIR_NAME).mkdir(parents=True, exist_ok=True)
            bundle = str(Path(bundle_path).resolve())
            self._run_git(run_dir, "init", "-q", "-b", tree_branch_name(ROOT_TREE_ID), str(repo))
            self._run_git(repo, "bundle", "verify", "-q", bundle, code="invalid_bundle")
            self._run_git(
                repo, "fetch", "-q", "--update-head-ok", bundle, "refs/heads/*:refs/heads/*"
            )

            by_id = {t.tree_id: t for t in trees}
            root_head = by_id[ROOT_TREE_ID].head if ROOT_TREE_ID in by_id else base_sha
            for sha in {base_sha, root_head, *(t.head for t in trees)}:
                proc = self._run_git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False)
                if proc.returncode != 0:
                    msg = f"Bundle is missing commit {sha}"
                    raise WorkspaceError(msg, code="missing_commit")

            self._run_git(
                repo, "update-ref", f"refs/heads/{tree_branch_name(ROOT_TREE_ID)}", root_head
            )
            self._run_git(repo, "reset", "-q", "--hard", root_head)
            meta: dict[str, Any] = {
                "base_sha": base_sha,
                "backend": "restored",
                "source": bundle,
                "trees": {
                    ROOT_TREE_ID: {
                        "kind": TreeKind.ROOT.value,
                        "base_ref": BASE_REF,
                        "owner_agent_id": None,
                        "parent_tree": None,
                    }
                },
            }
            for info in sorted(trees, key=lambda t: t.tree_id):
                if info.tree_id == ROOT_TREE_ID:
                    continue
                validate_tree_id(info.tree_id)
                # Branches fetched from the bundle may be at a later head than the recorded
                # one; the event log is authoritative, so the worktree starts at `info.head`.
                self._run_git(
                    repo,
                    "worktree",
                    "add",
                    "-q",
                    "-B",
                    tree_branch_name(info.tree_id),
                    str(self._tree_path(run_id, info.tree_id)),
                    info.head,
                )
                meta["trees"][info.tree_id] = {
                    "kind": info.kind.value,
                    "base_ref": info.base_ref,
                    "owner_agent_id": info.owner_agent_id,
                    "parent_tree": info.parent_tree,
                }
            self._save_meta(run_id, meta)
            return tuple(self._info(run_id, meta, tid) for tid in sorted(meta["trees"]))


__all__ = ["GitWorkspaceAdapter"]
