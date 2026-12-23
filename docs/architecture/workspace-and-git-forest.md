# Workspace manager and the run git forest (M7)

How the code realizes arch_summary §10.5 / §10.5.1 / §13.2 / §13.4. Decisions: [ADR 0015](../adr/0015-git-forest-two-step-tree-ops-and-cwd-rebind.md).

## Pieces

| Piece | Where | Role |
| --- | --- | --- |
| Vocabulary | `core/domain/workspace.py` | `TreeKind`, `TreeOp`, `TreeInfo`, `RunRootInfo`, `CommitOutcome`, `MergeOutcome`, `PromoteOutcome`, `BundleOutcome`, `WorkspaceError`, `validate_tree_id`, `view_path`, `promoted_ref_name`. |
| Port | `core/domain/ports.py::WorkspacePort` | `init_run`, `create`, `branch`, `checkout`, `snapshot`, `merge`, `diff`, `promote`, `list_trees`, `resolve`, `read_file`, `bind_view`, `bundle`, `restore`. Refs: `base`, a tree id (its head), or a backend ref/commit. |
| Fake adapter | `adapters/workspace_fake` | Content-addressed in-memory commits; real tree dirs, view symlinks and a JSON `repo.bundle`. Test hooks: `write_file`, `delete_file`, `working_file`. |
| Git adapter | `adapters/workspace_git` | Private clone at `base_sha` (shadow repo for plain dirs), one worktree per tree on `swarm/<id>`, `--no-ff` merges with abort on conflict, `refs/heads/promoted/<name>`, `git bundle --all` + restore. |
| Projection | `core/domain/projections.py::WorkspaceProjection` (`workspace`) | `base_sha`, `backend`, `run_dir`, `trees` (with head history), `views`, `ops` (requested/done/conflict/failed), `merges`, `promotions`, `bundles`. Folded by `kernel/projections.py::_fold_workspace`. |
| Manager | `core/planes/execution/workspace_manager.py` | Handlers for every `tree.*`/`workspace.*` primitive and `tree.recorded`; executes ops after commit; tree assignment and cwd rebind; `resume_pending`; `forest_at`; `restore_forest`. |
| Wiring | `core/daemon/runtime.py` (`SwarmDaemon(workspace=...)`), `core/daemon/recovery.py` | Optional workspace port; the `workspace.bind_view` dispatcher goes first in the composite; recovery resumes pending tree ops. |

## Flow of one tree operation

```mermaid
sequenceDiagram
    participant A as Actor
    participant B as CommandBus
    participant W as WorkspaceManager
    participant P as WorkspacePort
    A->>B: tree.merge {target_tree: integration, source_ref: cand-a}
    B->>W: handler: validate against workspace projection
    W-->>B: tree.operation.requested {op_id, op: merge, params}
    B-->>W: (post-commit, via scheduler) requested event
    W->>P: merge(run, integration, cand-a)
    P-->>W: MergeOutcome(commit | conflicts)
    W->>B: tree.recorded {op_id, outcome} (service: workspace_manager)
    B-->>B: tree.merged {commit, source_commit, previous_commit} | tree.merge_conflicted {conflicts}
```

## On-disk layout (`runs_root/<run_id>/`)

```text
trees/root/            private clone (or shadow repo) at base_sha — owns the object store
trees/<tree_id>/       git worktree on branch swarm/<tree_id>
trees/view/<agent>     symlink → the agent's current tree (the agent's cwd)
repo.bundle            git bundle --all (written by workspace.bundle)
forest.json            adapter-private metadata cache
```

## Primitives

| Primitive | Who (default) | Effect |
| --- | --- | --- |
| `workspace.init {source, base_ref?}` | user/operator | Root tree at `base_sha` → `workspace.initialized`. |
| `tree.create {name, base_ref, kind?, owner_agent_id?}` | structural | `tree.created`. |
| `tree.branch {source_tree, new_name, kind?, owner_agent_id?}` | structural | `tree.branched`. |
| `tree.checkout {tree_id, ref}` | structural | `tree.checked_out` (the tree must be clean; root is immutable). |
| `tree.commit {tree_id, message?}` | agents too (owner/assignee only) | `tree.committed {commit, changed}`. |
| `tree.merge` / `workspace.merge` | structural | `tree.merged` or `tree.merge_conflicted`. |
| `tree.promote` / `workspace.promote` | structural | `tree.promoted` → `refs/heads/promoted/<target>`. |
| `workspace.bundle` | user/operator/policy | `workspace.bundled {path, heads, refs}`. |
| `workspace.isolate {agent_id, base_ref?}` | structural | Creates `agent-<id>` on first use, then `workspace.assigned`. |
| `workspace.share {agent_ids, workspace_id}` | structural | `workspace.assigned` per agent. |
| `tree.diff`, `tree.list` | read-only | Diff by ref with resolved commits; forest listing. |
| `candidate.publish {…, tree_id}` | shared state | Records the tree's head as `tree_commit` (hand-off by ref). |

## cwd rebind (M7-T4)

| Agent state at assignment | `rebind` | What happens |
| --- | --- | --- |
| Not spawned yet | `none` | The view is bound; the later spawn gets `cwd = view`. |
| Same tree, already in its view | `none` | Nothing else. |
| `symlink_live` and cwd == view | `symlink_live` | The symlink is swapped; the session follows on its next turn. |
| `respawn_with_handoff`, or cwd != view | `respawn_with_handoff` | Symlink swap → `session.stop` → `session.spawn` (cwd = view) → continuation brief. |

The fake session (`adapters/session_fake`) models both behaviours:

- `effective_cwd` is the realpath cached at spawn for `respawn_with_handoff` harnesses, and the
  live realpath otherwise.
- `cwd_at_delivery` records the effective cwd for each message.

Proof: [`tests/integration/test_cwd_rebind.py`](../../tests/integration/test_cwd_rebind.py).

## Tests

- Contract kit: `tests/contract/workspace_conformance.py`, run by `tests/contract/test_workspace_contract.py` against the fake, the git adapter on a fixture repo, and the git shadow repo.
- Units: `tests/unit/test_workspace_forest_units.py` (pure fold and vocabulary).
- Module: `tests/module/test_workspace_manager.py` (two-step recording, idempotency, principal).
- Integration: `tests/integration/test_git_forest.py` covers:
  - commit ids on every hand-off;
  - conflicts;
  - replay at any seq;
  - bundle restore, including `at_seq`;
  - crash resume.
- Integration: `tests/integration/test_cwd_rebind.py`.
- Architecture guards: `tests/arch/test_architecture_guards.py`, the two M7 guards.

## Landmark Deduplicated Auto-Snapshots & XDG Bundle Cache (M15)

When a run has an initialized git forest, `WorkspaceManager` automatically dispatches
`workspace.bundle` (actor `policy:auto_snapshot`) on landmark events:

- `phase.ended`
- `diagnostic.raised`
- `decision.completed` (`accepted=false`)
- `escalation.raised` / `run.escalated`
- `run.terminated`

Before bundling, `forest_heads_digest` hashes `(base_sha, sorted((tree_id, head)))`. If forest
HEADs have not moved since the previous covering bundle, the snapshot is skipped in 0 ms (no
duplicate `.bundle` rewrites).

Whenever a run terminates unaccepted, diagnosed, or escalated, `adapters/workspace_git/archive.py`
copies the covering `repo.bundle` along with `events.jsonl` and `manifest.json` into
`$SWARMH_LEARNING_HOME/bundles/<run_id>/`. Both live `ForkService` (via `SwarmDaemon` bundle
resolution) and Tier-1 Meta-Verifier forks (`run_fork_bench`) transparently fall back to the XDG
archive even if project-local `.swarmh/workspaces/` has been deleted. Covered by
`tests/integration/test_auto_snapshot_dedup_and_xdg_fork.py`.
