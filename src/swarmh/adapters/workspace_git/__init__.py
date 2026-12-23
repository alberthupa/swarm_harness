"""Git multi-tree workspace-port adapter & XDG bundle archiver (M7-T2, M15)."""

from swarmh.adapters.workspace_git.adapter import GitWorkspaceAdapter
from swarmh.adapters.workspace_git.archive import (
    archive_run_bundle,
    copy_overlay_tree,
    list_archived_bundles,
    load_archived_events,
    materialize_anchor_repo,
    resolve_archived_bundle,
)

__all__ = [
    "GitWorkspaceAdapter",
    "archive_run_bundle",
    "copy_overlay_tree",
    "list_archived_bundles",
    "load_archived_events",
    "materialize_anchor_repo",
    "resolve_archived_bundle",
]
