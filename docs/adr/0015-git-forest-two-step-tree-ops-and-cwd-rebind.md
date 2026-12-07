# ADR 0015 — Git forest: two-step tree operations, `repo.bundle` restore, and cwd rebind

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M7 (arch_summary.md §10.5, §10.5.1, §13.1, §13.2, §13.4)

## Context

M7 makes the run's git forest a first-class coordination mechanism. A run owns a root tree pinned
at `base_sha`, plus per-candidate, per-agent, integration and sub-run trees. Every hand-off needs
a commit id in the event log, and merges must be explicit, recorded primitives. Two constraints
pull against each other:

- A tree operation's result (the new commit id, or the conflicting paths) is known only *after*
  git runs, but the log must carry it.
- Arch §8.5 says external work runs only after the change is committed. Git operations are
  external work: they write worktrees, refs and objects.

Two practical questions also had to be settled. How are agents told about a tree switch when some
harnesses resolve their cwd once at startup (§10.5)? And where does the forest live on disk?

## Decision

1. **Two-step tree operations.** Each `tree.*` / `workspace.*` handler in the new
   `WorkspaceManager` (execution plane) checks the request against the `workspace` projection.
   It checks that the workspace is initialized, that the tree exists, that a new name is valid and
   unused (pending creates included), that the root tree is immutable, that the promote target is
   valid, and that an agent owns the tree. It then commits only `tree.operation.requested
   {op_id, op, params}`. After commit, the manager runs the op on the `WorkspacePort` and records
   the outcome with the new **internal** primitive `tree.recorded`
   (principal `workspace_manager`, idempotency key `tree-recorded-<op_id>`). That handler commits
   the concrete event, always with commit ids:
   - `workspace.initialized`
   - `tree.created` / `tree.branched`
   - `tree.checked_out`
   - `tree.committed`
   - `tree.merged` / `tree.merge_conflicted`
   - `tree.promoted`
   - `workspace.bundled`
   - `tree.operation.failed`

   This follows the `evaluation.requested` → `evaluation.completed` and `health.check` →
   `health.checked` pattern. The op runs from a scheduler subscription rather than a bus pending
   effect. A pending-effect dispatcher calling `bus.dispatch` would deliver subscriber
   notifications out of seq order, and its dispatch lock is not re-entrant.
2. **Durability.** A crash between the two steps leaves the op `requested` in the projection.
   `RunRecovery` calls `WorkspaceManager.resume_pending`, which re-runs it idempotently. A create
   or branch whose worktree already exists reuses it. Promote and bundle simply overwrite.
   **Amended after the M7 checker (B1):** for snapshot and merge, `previous_commit` is the head
   recorded in the log before the op, and `changed` / merge `status` are derived by comparing
   the outcome commit with it. A resumed op therefore records the head move that really
   happened, not a re-observed clean tree.
3. **Merges never lose conflicts.** On a conflict the adapter aborts the merge, so the head is
   unchanged and the tree stays clean. The manager records `tree.merge_conflicted`, the op status
   becomes `conflict`, and `workspace.merges` keeps the conflicting paths. Merges are always
   `--no-ff`, so every successful integration has its own commit.
4. **Hand-off by ref.** The new `tree.commit` primitive snapshots an agent's working changes.
   An agent may only snapshot a tree it owns or is assigned to.
   `candidate.publish{tree_id}` records the tree's *recorded* head as `tree_commit`. Ownership is
   checked, and a mismatching explicit `tree_commit` is rejected. Peers read a commit through
   `tree.diff`, which is read-only.
5. **Layout and isolation** (arch §13.2). Each run gets `runs_root/<run>/trees/root`: a private
   clone (`--no-hardlinks`, `origin` removed) checked out at `base_sha`. A plain directory gets a
   shadow repo instead. The layout also has:
   - one `git worktree` per tree, on branch `swarm/<tree_id>`;
   - `trees/view/<agent>` symlinks;
   - `repo.bundle`;
   - an adapter-private `forest.json`.

   The user's project is only read. Git runs with no global or system config, no hooks, no
   signing, and a fixed identity. Promotion writes `refs/heads/promoted/<name>` and never moves a
   tree branch. Exporting a promoted ref back into the user's repository is left to the
   accept-result flow (M8).
6. **Replay and restore.** The `workspace` projection keeps a per-tree head history
   `(seq, op, op_id, commit)`, so folding the log rebuilds the forest at any seq
   (`WorkspaceManager.forest_at`). `workspace.bundle` captures `git bundle --all`.
   `restore_forest(at_seq=…)` rebuilds the worktrees from the bundle, with every tree at its head
   *as recorded in the log*, not at the bundle's branch tips. This is the basis for
   `swarm fork --at-seq` (M9).
7. **Stable views and cwd rebind.** An agent with an assigned tree is spawned with
   `cwd = trees/view/<agent>`. `workspace.isolate` (which creates `agent-<id>` on first use) and
   `workspace.share` emit `workspace.assigned`, then a `workspace.bind_view` effect that swaps the
   symlink atomically. A live session is then rebound by its resolved `cwd_rebind_strategy`:
   - `symlink_live` with the session running in its view: no restart.
   - `respawn_with_handoff`, or any agent not running in its view:
     `AgentManager.plan_respawn` stops the session, spawns it again in the view, and delivers a
     continuation brief naming the new tree and commit. `agent.restarted` records the new
     `options`, so the roster keeps the cwd the session really uses.
   **Amended after the M7 checker (N1):** assignment is ownership-gated for swarm agents too.
   An agent may only change *its own* assignment (`workspace.isolate` / `workspace.share` naming
   another agent → `assignment_not_own`), and never onto a tree owned by another agent
   (`tree_not_owned`); unowned shared trees (integration) stay joinable. Users, operators and
   policies are unrestricted (arch §8.4). Without this, "owner **or** assignee" checks on
   `tree.commit` / `candidate.publish` could be bypassed by self-assignment.
8. **Registry.** New primitives are `workspace.init` and `workspace.bundle`. `tree.commit` is new
   and allowed for agents (owner-checked). The internal primitive is `tree.recorded`. There are
   optional `kind`/`owner_agent_id` on `tree.create`/`tree.branch`, and
   `candidate.publish.tree_id`. Arch §8.3 lists `tree.*` without a snapshot verb or an init/bundle
   verb; these fill that gap. Event schemas are additive under v1, and the golden file is updated
   with its key order kept.
9. **`WorkspacePort.commit` is named `snapshot`.** The bus-only-write guard flags any
   `.commit()` call outside the bus and storage adapters. Renaming the port method keeps that
   guard strict without an exception.

## Consequences

- Every head move and every hand-off has a 40-char commit id in the log, asserted by
  `tests/integration/test_git_forest.py`.
- The fake (in-memory, real dirs and symlinks), the git adapter on a fixture repo, and the git
  shadow fallback all pass one conformance kit (`tests/contract/workspace_conformance.py`).
- New architecture guards:
  - every `tree.*` / `workspace.*` primitive has a typed handler;
  - filesystem mutation lives only in `adapters/`: symlink/copy/move/remove/mkdir/write calls,
    `os`/`shutil` `remove`/`replace`/`rename`, and `open` in a write mode, with a self-test
    proving each banned shape is caught (widened after checker nit N2).
- Known limits:
  - Uncommitted changes in the user's checkout are not part of `base_sha`.
  - Windows junctions for views are not implemented yet (arch §18.1, M11).
  - The bundle is captured on request (`workspace.bundle`, user/operator/policy), not
    automatically at termination.
  - Worktree isolation is honest-agent isolation (arch §10.5). An agent with unrestricted
    filesystem access can still leave its view.
