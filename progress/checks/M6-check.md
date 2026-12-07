# Checker verdict — M6 Prototype parity, health, limits, durability

- Commit/tag checked: `321e1dd` (`m6-done`, branch `m06-prototype-health-durability`)
- `task check`: PASS (201 files formatted/linted/mypy strict clean; 400 core + 30 arch + 47 integration + 4 event-contract passed; 14/14 import-linter contracts kept — reproduced by the checker)
- `task arch`: PASS (30/30)
- Overall: **PASS-WITH-NITS**
- Blocking findings: none that fail a DoD outright, but see Finding 1 — it is a genuine divergence from the prototype for a scenario the T3 DoD text covers ("exits before it approved the current revision"). Owner should decide whether to fix now (recommended) or track as a follow-up.
- Non-blocking nits: Finding 2 (arch guard is narrow), Finding 3 (CLOCK reaches gone agents), Finding 4 (preflight cache not restored — already documented).

## Method

The implementation quality is unusually high; this was *not* a shallow implementation.
Rather than trust the claims, the checker independently re-derived them:

- Reproduced `task check` and `task arch` from scratch (green).
- Read `old_docs/swarm-debate.sh` line-by-line and compared the `bb`/supervisor semantics to
  the `swarm_debate` preset, `peer_review`, `unanimity`, `RecoveryLadder` and `DocumentRulesEvaluator`.
- Ran independent **mutation checks** (not the implementer's): disabling each claimed
  load-bearing mechanism and confirming a test fails, then restoring.

| Mutation applied | Result | Verdict |
| --- | --- | --- |
| `peer_review`: ignore `count_author_approval` | parity test FAILS (premature accept) | load-bearing ✔ |
| `ResourceGovernor.check_budget` → always allow | provider-limits test FAILS (user restart allowed past budget) | load-bearing ✔ |
| `resource` clock re-arm removed from `InteractionEngine.restore` | crash-recovery test FAILS (`interaction_clock` not re-armed) | load-bearing ✔ |
| `unanimity` constraint veto removed | all 3 content-check tests FAIL | load-bearing ✔ |
| `kernel/ids`: drop recovery epoch from command ids | crash-recovery FAILS (decision replays stale outcome, run stuck `running`) | load-bearing ✔ |

- Wrote one checker reproduction test for Finding 1: `tests/checker/m6/test_m6_exit_then_new_revision.py`.

## Per-task

| Task | Verdict | Notes |
| --- | --- | --- |
| **T1** prototype-as-config | **PASS** | Four peers restored, latest-stance-wins correctly backwards/forwards (object↔approve), stale-base publish rejected as `invalid_candidate_revision`, CLOCK to idle peers only, author-signs-last required, one accepted decision, sessions/trust/CLOCK cleaned, deterministic x2 and SQLite-replay-equal. Field names (`ada/bo/di/ev`, models/efforts) match the script exactly. |
| **T2** preflight health | **PASS** | Gate is real and enforced twice: the gate never switches interaction or spawns on failure, and `AgentManager._preflight_gate` rejects a direct `agent.spawn` with `unhealthy_pairing`/`preflight_required` (defense-in-depth). Verdict cache keyed on version+dir-fingerprint+model+effort+options with TTL, cross-run hit proven, checker-error/missing-checker uncached. Probe has guaranteed teardown (`finally: stop(remove=True)`). |
| **T3** runtime staleness | **PASS-WITH-NITS** | Detectors, phase grace, re-alert window, nudge/interrupt/restart/replace/reduce/escalate, limit-stand-down and commanded-kill suppression are all real; the exit-before-approval case is load-bearing. **NIT (Finding 1):** the *exit-after-older-approval, then-new-revision* case never aborts — see below. |
| **T4** provider limits | **PASS** | `limit.detected` classification, per-pairing counts, backoff retry at original deadline, reroute preserving cwd/effort/authorship/peer-approvals + continuation delivery, budget accumulation across sessions, governor denial (incl. user restart), capability/budget rung filtering, staleness stand-down, timer cancel on manual reroute. Governor genuinely wired into `AuthorityGuard` step 4. |
| **T5** crash recovery | **PASS** | Rebind-by-label, silent warm replay of plugins, timer re-arm (interaction-clock/health-watch/limit-retry), preflight gate rebuild + resume, lost-session ladder, decision resume, repeated-restart epochs, disable flag. "No duplicate side effects" is honestly tested (sessions/messages unchanged; `retried_completed == ()`). The **latent id-collision fix is real and load-bearing** (epoch in `kernel/ids.py`; removing it makes a lost decision replay the old outcome). Only RunRecovery dispatches `run.recovered` (guard). |
| **T6** document rules | **PASS** | `## Open questions` (exact line), unchanged-revision, and missing-`artifact_ref`→"document not found" all flag `constraints_satisfied=False`; `unanimity{require_constraints_satisfied}` refuses to accept and re-versions to accept. Workspace loader refuses path escape. The documented divergence (flag-after-publish vs refuse-at-publish) is honest. |
| **T7** SQLite leaks | **PASS** | `tests/conftest.py` autouse guard tracks every adapter and fails the owning test on leak. Real (the earlier M6-T1 file diagnosis was corrected honestly). |

## Findings

### Finding 1 (blocking-ish; recommend fix now) — exit-after-older-approval, then new revision, never aborts
`old_docs/swarm-debate.sh:270-278` re-checks **every poll tick**: if an exited agent's signoff
`!=` the **current** draft, the supervisor aborts ("exited before approving the current draft").

The harness only evaluates `abort_if_unapproved` at the **instant** `agent.health.changed` fires
on exit. If the peer exited *after* approving revision 1 (so `_approved_all_current` was true at
that moment → correctly no abort), and a **new revision 2** is later published, nothing
re-evaluates. `StalenessMonitor._on_state` sets `track.gone = True` permanently, `_evaluate`
skips gone agents, and nothing reacts to `candidate.published` for a permanently-absent approver.
Result: the run **hangs forever** waiting for an approver that can never return.

- Repro: `tests/checker/m6/test_m6_exit_then_new_revision.py` (fails: run stays `running`).
- Scope: T3 DoD explicitly says "an agent whose session exits **before it approved the current
  revision** is detected and handled by the ladder (ends in escalate/abort)". This scenario is
  covered by that sentence, and by the milestone goal "reproduce the `swarm-debate.sh` workflow".
- Suggested fix direction (implementer's call): on `candidate.published`, re-evaluate
  `abort_if_unapproved` for any agent already `gone`/terminal that lacks a current-revision
  stance (e.g. the policy's `recovery` on `candidate.published`, or drop `track.gone` permanently
  excluding terminal agents from the exit check). A regression test should reuse the checker repro.

### Finding 2 (nit) — internal-id arch guard is narrow
`tests/arch/test_architecture_guards.py:348` only flags the exact `f"{run_id}_{prefix}_{seq:06d}"`
literal. All nine services currently route through `_next_cmd_ids → internal_command_ids`, so it
holds today, but a differently-formatted hand-rolled id would slip through. Consider asserting
"services dispatch internal commands only via a `_next_cmd_ids` helper" instead of matching one
literal.

### Finding 3 (nit) — CLOCK reaches gone agents
`PeerReviewPlugin._clock_directives` sends to every active agent not in `{working, blocked}`, which
includes an `exited`/`gone` agent whose session no longer exists. The prototype's `say_all` only
iterates `live`. Harmless in tests (fake accepts sends) but sends to a dead session in real use;
consider skipping terminal/gone agents.

### Finding 4 (nit, already documented) — preflight verdict cache not restored on restart
Acked in the handoff note; re-probing after restart is acceptable, just noting it is a real cost.

## Notes / non-findings verified

- Latest-stance-wins is correctly bidirectional (an objection retracts that reviewer's own
  approval; a later approval retracts that reviewer's own objection) — matches `bb signoff/objection`.
- `pairing.replace` inherits options/effort and refuses an unhealthy preflight verdict — matches
  "candidate and its context survive a reroute".
- Budget projection accumulates `agent.usage` (and `internal.signal.recorded` usage) so the
  governor is not a no-op when budgets are configured.
- Event schema changes are additive and v1-compatible; golden file updated; event-contract green.

## Recommendation to owner

Code quality is high and almost all DoD claims hold under independent mutation testing. Fix
Finding 1 (exit-then-new-revision abort parity) before advancing, or explicitly accept it as a
tracked follow-up — it is a real behavioural gap versus `swarm-debate.sh`, not a stylistic nit.
Merge/push and tag remain the owner's call.
