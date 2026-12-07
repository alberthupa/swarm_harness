"""Run git forest vocabulary for the workspace port (arch_summary.md §10.5, §10.5.1, §13.2; M7).

A run owns a *forest* of trees rooted at a recorded `base_sha` of the user's project:

- a **root** tree pinned at `base_sha` (a private clone, or a shadow repo for non-git dirs);
- **candidate**, **agent**, **integration** and **subrun** trees, each a branch + worktree
  under the run root.

Every tree operation returns the resulting commit id so the event log can reference it for
replay and audit. Pure value types only: no I/O, no git.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePath
from typing import Any

from swarm_harness.core.domain.errors import SwarmDomainError

# Reserved ref spelled by clients for the run's pinned base commit.
BASE_REF = "base"
# Fixed id of the run root tree.
ROOT_TREE_ID = "root"
# Directory (under `trees/`) holding the stable per-agent view symlinks.
VIEW_DIR_NAME = "view"
# Tree ids that can never name a created tree.
RESERVED_TREE_IDS: frozenset[str] = frozenset({ROOT_TREE_ID, VIEW_DIR_NAME, BASE_REF})

_TREE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class TreeKind(StrEnum):
    """Role of a tree in the run forest (arch §10.5.1)."""

    ROOT = "root"
    CANDIDATE = "candidate"
    AGENT = "agent"
    INTEGRATION = "integration"
    SUBRUN = "subrun"


class TreeOp(StrEnum):
    """Tree operations executed by the workspace port and recorded by `tree.recorded`."""

    INIT = "init"
    CREATE = "create"
    CHECKOUT = "checkout"
    BRANCH = "branch"
    COMMIT = "commit"
    MERGE = "merge"
    PROMOTE = "promote"
    BUNDLE = "bundle"


class MergeStatus(StrEnum):
    """Result of merging a source ref into a target tree."""

    MERGED = "merged"
    UP_TO_DATE = "up_to_date"
    CONFLICT = "conflict"


class WorkspaceBackend(StrEnum):
    """How the run root was materialized."""

    GIT = "git"  # private clone of a git project
    SHADOW = "shadow"  # ephemeral shadow repo for a plain directory (arch §10.5)
    FAKE = "fake"  # in-memory test double


class WorkspaceError(SwarmDomainError):
    """Raised by a workspace adapter when a tree operation cannot be performed."""

    def __init__(self, message: str, *, code: str = "workspace_error") -> None:
        super().__init__(message)
        self.code = code


def validate_tree_id(tree_id: str) -> str:
    """Return `tree_id` if it is a legal, non-reserved tree name; raise WorkspaceError if not."""
    if not _TREE_ID_RE.match(tree_id):
        msg = (
            f"Invalid tree id '{tree_id}': use 1-64 chars of [A-Za-z0-9._-], "
            "starting with a letter or digit"
        )
        raise WorkspaceError(msg, code="invalid_tree_id")
    if tree_id in RESERVED_TREE_IDS or tree_id.endswith(".lock") or ".." in tree_id:
        msg = f"Tree id '{tree_id}' is reserved or not a valid ref component"
        raise WorkspaceError(msg, code="invalid_tree_id")
    return tree_id


def tree_branch_name(tree_id: str) -> str:
    """Branch backing a managed tree inside the run's private repository."""
    return f"swarm/{tree_id}"


def view_path(run_dir: str, agent_id: str) -> str:
    """Stable per-agent cwd inside the run vault (`trees/view/<agent>`, arch §13.2)."""
    return str(PurePath(run_dir) / "trees" / VIEW_DIR_NAME / agent_id)


def promoted_ref_name(target_ref: str) -> str:
    """Fully qualified ref a `promote` writes; namespaced so it never moves a tree branch."""
    if target_ref.startswith("refs/"):
        msg = f"Promote target '{target_ref}' must be a short name, not a full ref"
        raise WorkspaceError(msg, code="invalid_target_ref")
    parts = target_ref.split("/")
    if not all(_TREE_ID_RE.match(p) and ".." not in p and not p.endswith(".lock") for p in parts):
        msg = f"Invalid promote target '{target_ref}'"
        raise WorkspaceError(msg, code="invalid_target_ref")
    return f"refs/heads/promoted/{target_ref}"


@dataclass(frozen=True, slots=True)
class TreeInfo:
    """One tree of the run forest with its current head commit."""

    tree_id: str
    kind: TreeKind
    branch: str
    head: str
    path: str
    base_ref: str | None = None
    owner_agent_id: str | None = None
    parent_tree: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree_id": self.tree_id,
            "kind": self.kind.value,
            "branch": self.branch,
            "head": self.head,
            "path": self.path,
            "base_ref": self.base_ref,
            "owner_agent_id": self.owner_agent_id,
            "parent_tree": self.parent_tree,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TreeInfo:
        def _opt(key: str) -> str | None:
            value = data.get(key)
            return str(value) if value is not None else None

        return cls(
            tree_id=str(data["tree_id"]),
            kind=TreeKind(str(data["kind"])),
            branch=str(data["branch"]),
            head=str(data["head"]),
            path=str(data["path"]),
            base_ref=_opt("base_ref"),
            owner_agent_id=_opt("owner_agent_id"),
            parent_tree=_opt("parent_tree"),
        )


@dataclass(frozen=True, slots=True)
class RunRootInfo:
    """Result of materializing a run root at `base_sha`."""

    base_sha: str
    backend: WorkspaceBackend
    run_dir: str
    root: TreeInfo

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_sha": self.base_sha,
            "backend": self.backend.value,
            "run_dir": self.run_dir,
            "root": self.root.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class CommitOutcome:
    """Result of snapshotting a tree's working changes."""

    tree_id: str
    previous_commit: str
    commit: str
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree_id": self.tree_id,
            "previous_commit": self.previous_commit,
            "commit": self.commit,
            "changed": self.changed,
        }


@dataclass(frozen=True, slots=True)
class MergeOutcome:
    """Result of merging `source_ref` into a tree: a commit id, or the conflicting paths."""

    tree_id: str
    status: MergeStatus
    source_ref: str
    source_commit: str
    previous_commit: str
    commit: str
    conflicts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree_id": self.tree_id,
            "status": self.status.value,
            "source_ref": self.source_ref,
            "source_commit": self.source_commit,
            "previous_commit": self.previous_commit,
            "commit": self.commit,
            "conflicts": list(self.conflicts),
        }


@dataclass(frozen=True, slots=True)
class PromoteOutcome:
    """Result of promoting a tree's head to a (namespaced) target ref."""

    tree_id: str
    target_ref: str
    ref: str
    commit: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tree_id": self.tree_id,
            "target_ref": self.target_ref,
            "ref": self.ref,
            "commit": self.commit,
        }


@dataclass(frozen=True, slots=True)
class BundleOutcome:
    """Result of capturing the forest into `repo.bundle`."""

    path: str
    heads: Mapping[str, str]
    refs: Mapping[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "heads": dict(sorted(self.heads.items())),
            "refs": dict(sorted(self.refs.items())),
        }


__all__ = [
    "BASE_REF",
    "RESERVED_TREE_IDS",
    "ROOT_TREE_ID",
    "VIEW_DIR_NAME",
    "BundleOutcome",
    "CommitOutcome",
    "MergeOutcome",
    "MergeStatus",
    "PromoteOutcome",
    "RunRootInfo",
    "TreeInfo",
    "TreeKind",
    "TreeOp",
    "WorkspaceBackend",
    "WorkspaceError",
    "promoted_ref_name",
    "tree_branch_name",
    "validate_tree_id",
    "view_path",
]
