# ADR 0009 — Prototype as config: plugin configs in ConfigRevision, latest-stance review semantics, interaction CLOCK

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T1 (prototype parity, `arch_summary.md` §17.3)

## Context

M6-T1 must reproduce `old_docs/swarm-debate.sh` as a run config. Mapping the script onto the
M4/M5 spine exposed five gaps:

1. `config.propose` could not carry plugin configs. A `static` policy activated from config got
   `{}` (no phases) and did nothing; peer-review/unanimity options could not be set at all.
2. `peer_review` excluded the candidate's *original creator* from the approver pool, and its
   default quorum ignored the author. The prototype requires **all four** peers — the author
   included — to approve the same current revision.
3. Objections were permanent: an objection on revision N blocked unanimity/peer-review forever,
   and the objector's earlier approval of N still counted. In the prototype `bb objection`
   retracts the reviewer's own sign-off and a later `bb signoff` restores it.
4. `peer_review` fired its exit at most once per run, and the `static` policy never re-requested
   a decision after a rejection on its final step: a rejected decision stalled the run.
5. The prototype's supervisor sends periodic CLOCK reminders to idle agents; the spine had no
   path from scheduler ticks to interaction directives (arch §17.3: "CLOCK messages → scheduler
   ticks → interaction-protocol directives").

## Decision

1. **Plugin configs are part of a config revision.** `config.propose` / `config.amend` (and the
   `config.proposed` / `config.amended` events, as optional v1-compatible fields) accept
   `interaction_config`, `decision_config`, `control_policy_config` objects. `ConfigRevision`
   stores them; `apply_approved_config` passes them as `config` on `interaction.switch` /
   `decision.switch`; the policy engine already activates from `control_policy_config`. Amend
   inherits unchanged configs.
2. **Review stances resolve latest-wins per reviewer per revision**
   (`core/domain/review.py::resolve_revision_stances`): an approval counts only if it is later
   than that reviewer's last objection on the same revision, and vice versa. Shared by
   `peer_review` and every approval-counting decision plugin (`unanimity`, `majority`). Approvals
   or objections of older revisions never count for the current one.
3. **`peer_review` author = publisher of the current revision.** New option
   `count_author_approval` (default `false`) counts the author's sign-off too and makes the
   default quorum every active agent. The exit fires once per `(candidate, revision)` and a
   rejected `decision.completed` re-arms it.
4. **`static` policy re-arms its final step** after a non-accepted decision, so a later exit
   requests a decision again.
5. **Interaction CLOCK.** If an interaction config sets `clock_interval_seconds`, the
   `InteractionProtocolEngine` arms a periodic kernel timer (kind
   `INTERACTION_CLOCK_TIMER_KIND = "interaction_clock"`), re-arms it on each switch, and disarms
   it on switch-away / termination. `peer_review` turns each `deadline.reached` of that kind into a
   CLOCK `AgentDirective` for every active agent not `working`/`blocked` (text configurable via
   `clock_text`).
6. **Presets are pure data.** `swarm_harness.presets` ships `swarm_debate.json` (aim, objective,
   full `config.propose` payload) with a stdlib-only loader; a new import-linter contract forbids
   it from importing any internal package. `adapters/harness_fake` adds a deterministic
   `FakeHarnessDriver` for any harness id (added to the adapter-independence contract).

## Consequences

- The architecture acceptance test (`tests/integration/test_prototype_parity.py`) runs the
  prototype workflow end to end on fakes, deterministically and replayably.
- Behavior change for existing runs: an objection followed by the same reviewer's approval on the
  same revision now counts as approval (previously blocked forever). No existing test relied on
  the old behavior.
- Interaction-clock timers are in-memory scheduler state, not events. Crash recovery (M6-T5) must
  re-arm them from the active `interaction.switched` config on restart.
- Prototype rules that are task-specific content checks (`## Open questions` heading required,
  unchanged-draft rejected) are not modeled in the core; they belong to an evaluator or the
  agent-side tool. "An agent exited before approving → abort" is covered by M6-T3 (staleness /
  recovery ladder → escalate).
