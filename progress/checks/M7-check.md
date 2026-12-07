# Checker verdict — M7 Git multi-tree model + workspace manager

- Commit/tag checked: `1489579` (`m7-done`, local, on `m07-git-multitree-workspace`)
- `task check`: **PASS** (215 files format/lint/mypy-strict clean; 435 core + 32 arch + 59 integration + 4 event-contract; 14/14 import-linter contracts kept)
- `task arch`: **PASS**
- Overall: **FAIL** (one blocking correctness defect in crash-resume provenance; two nits)

## Summary

The design is sound and the bulk of the milestone is real, not shallow. I re-ran the gate
myself (green), read the manager/adapter/projection code end to end, and probed the git adapter
directly. The hard parts are genuinely done and tested against **real git** (not just the fake):

- The workspace conformance kit is deep (conflict keeps head unchanged and leaves the tree
  clean; dirty-tree refusal; path-traversal tree ids rejected; bundle → restore → keep working;
  view path stability across switches) and runs on the fake, a fixture git repo, **and** the
  shadow repo. The "user repo is never touched" test is strong (refs, dirty worktree and remote
  all asserted unchanged).
- `tree.*` flow through the bus in two steps; `tree.recorded` is locked to the
  `workspace_manager` principal (forged call from another service is rejected — tested).
- Every hand-off/assignment event I inspected carries a 40-char commit id; conflicts become
  `tree.merge_conflicted` with the head unchanged (verified against real git, including the
  mergetool-free abort path).
- `repo.bundle` captures `--all`; restore rebuilds worktrees at the **recorded** heads
  (not bundle tips) and promotes refs survive; I confirmed this by hand.
- T4 cwd rebind is the most thorough part: the tests assert session identity change for cached
  realpath, the continuation brief content, `cwd_at_delivery` in the new tree, roster `cwd`
  update, restart count, the live-symlink no-restart case, and the "running outside its view"
  case. DoD is met.

So this is not a shallow milestone. It fails on **one specific, reproducible bug** in the
durability story that the DoD and the ADR both claim.

## Blocking findings

### B1 — Crash-resume of a `commit` or `merge` writes false provenance into the log
`src/swarm_harness/core/planes/execution/workspace_manager.py:569` and `:582`

`tree.commit` and `tree.merge` take `previous_commit` (and, for merge, the `status`) from the
**port outcome**. On a crash between the git op and `tree.recorded`, `resume_pending`
(`:713`) re-runs the op against a tree that *already* carries the new commit, so the adapter
re-observes the side effect:

- snapshot resume → `snapshot()` returns `changed=False, previous_commit == commit == C`, so the
  recorded `tree.committed` event says the tree went **C → C**. The head move (base → C) is
  invisible in the log; the per-tree `history` gets a `commit` step that moved nothing.
- merge resume → the merge is not idempotent, so `_existing`/re-merge yields `up_to_date` with
  `previous_commit == commit == the merge commit`; `tree.merged` is lost (the op is recorded as
  `up_to_date` even though a merge commit was created).

This directly contradicts the M7 DoD ("the log is a faithful reconstruction of the forest;
every hand-off has a commit id") and the whole point of the event-sourced forest that
`restore_forest(at_seq=…)` / `swarm fork --at-seq` will build on. A fork at the seq before the
resume would believe the tree never moved while git already had the commit.

The correct pre-op head is available at record time in the projection
(`proj.workspace.trees[tree_id]["head"]`; `tree.operation.requested` does not move the head —
only `tree.committed`/`merged`/`checked_out` do). `tree.checkout` already does the right thing
(`:561` uses the projection head). The fix is to do the same for commit and merge:
`previous_commit` from the projection, and `changed`/merge `status` derived by comparing the
outcome `commit` to that recorded head.

Reproduction: `tests/checker/m7/test_m7_resume_commit.py` (both tests fail on `m7-done`).
It drives the real `GitWorkspaceAdapter` through the bus, kills the daemon mid-op, reboots, and
asserts the recorded provenance.

ADR 0015 §2 ("A repeated snapshot or merge reports `changed=false` or `up_to_date`") encodes
this as *intended*. It is not acceptable for an optimistic event log: resume must record the
effect that actually occurred, not re-observe a clean tree. The ADR needs amending alongside the
fix.

Test gap that let this through: the only resume test (`tests/module/test_workspace_manager.py:100`)
covers `create`/`branch` reuse; the unit forest test hand-feeds already-correct
`previous_commit` values, so commit/merge resume provenance is never exercised.

## Non-blocking nits

- **N1 — `workspace.share` / `workspace.isolate` have no per-agent ownership check.** Any
  agent in `autonomous` mode can point itself at another agent's tree
  (`workspace.share {workspace_id: agent-ada, agent_ids: [bo]}`), after which `tree.commit` and
  `candidate.publish` accept it, because both authorise on "*owner **or** assigned*"
  (`workspace_manager.py:321-332`, `shared_state.py:430-440`). I reproduced the takeover.
  This is *consistent* with arch §8.4 (autonomous agents get structural rights) and arch §10.5
  ("honest-agent isolation"), so it is **not** a DoD violation — but it means "owner-checked"
  in ADR 0015 is only half true: assignment, not just snapshotting, should be gated if the
  intent is real per-agent isolation. Worth an explicit note in the ADR or a follow-up task.
- **N2 — the filesystem-boundary arch guard is leaky.** `test_only_adapters_create_symlinks_or_touch_worktrees`
  bans attribute calls (`.symlink`, `.symlink_to`, `.rmtree`, `.copytree`, `.readlink`) but not
  `os.symlink`, `os.rename`, `Path.write_text`, `os.mkdir`, `os.remove`, or `subprocess`. It is a
  reasonable smoke check, not a guarantee that tree mutation is adapter-only. Consider widening
  it (or documenting its scope) before later milestones lean on it.

## Per-task

- **T1 (Workspace port + fake)** — PASS. Kit deep, fake first, value types in domain, no I/O.
- **T2 (Git adapter)** — PASS. Real-git conformance (repo + shadow), user repo untouched,
  conflicts abort+record, namespaced promote, bundle/restore verified by hand.
- **T3 (`tree.*` via bus, recorded commit ids)** — FAIL on B1 (crash-resume provenance for
  `commit`/`merge`). Event wiring, `tree.recorded` locking, projection fold and `forest_at`
  are otherwise correct.
- **T4 (cwd rebind)** — PASS. The strongest part of the milestone; cached vs live realpath,
  continuation handoff, no-op re-assign, "outside its view" all asserted.

## Recommendation to owner

Hold the merge. Route one fresh implementer to B1 (small, contained fix in
`_outcome_events`/`_run_op` + amend ADR 0015 §2 + add commit/merge resume tests), and consider
recording N1/N2. Everything else in M7 is solid and worth keeping as-is.

## Re-check (2026-12-07 — checker agent)

- Commit checked: `f01e02e` on `m07-git-multitree-workspace` (fixes `cfdf152`, `f01e02e`)
- `task check`: **PASS** (435 core + 33 arch + 60 integration + 4 event-contract; 14/14 contracts; mypy-strict clean)
- `task arch`: **PASS**
- **Overall: PASS-WITH-NITS** (B1 and N1/N2 resolved; one process nit below)

### B1 — RESOLVED
`_outcome_events` now derives `previous_commit` for `tree.committed`/`tree.merged` from the
recorded projection head, and `changed`/merge `status` from comparing the outcome commit with it.
My repro `tests/checker/m7/test_m7_resume_commit.py` now passes 2/2. I additionally probed:
- genuine `up_to_date` still records `up_to_date` with `previous == commit` (no false merge);
- a real merged resume records `merged` with the correct pre-op head;
- conflict resume records `tree.merge_conflicted`, `previous == commit`, head unchanged,
  conflicts listed.
All correct against real git. ADR 0015 §2 amended; the stale "merge resumes as up_to_date"
limitation was removed.

### N1 — RESOLVED
Agents may only assign themselves (`assignment_not_own`) and never onto a tree owned by another
agent (`tree_not_owned`); users/operators/policies stay unrestricted. My original takeover is now
rejected; joining an owner-less integration tree and committing to it still works (correct
blackboard behaviour). Permanent regression test added (`test_an_agent_cannot_adopt_a_peers_tree`).

### N2 — RESOLVED
The filesystem guard now covers `os`/`shutil` remove/replace/rename/link, symlink/copy/move/mkdir/
write method calls, and write-mode `open`, with a self-test proving 8 banned shapes fire and
str/list look-alikes do not.

### Remaining nit (process, non-blocking)
- The B1 regression lives only in `tests/checker/m7/`, which is **not** in any `task check` path —
  the exact gap that let B1 through originally. Recommend copying the snapshot/merge resume
  assertions into `tests/integration/test_git_forest.py` (next to the existing crash-resume test)
  so the default gate protects the fix. Everything else is acceptable.

Per-task after re-check: T1 PASS · T2 PASS · T3 PASS · T4 PASS.

### Final — nit resolved (checker agent)
The B1 regression is now in the wired suite: `tests/integration/test_git_forest.py::
test_a_commit_interrupted_by_a_crash_records_the_real_head_move` (run by `task check`).
**Verdict: PASS.** M7 is accepted.
