# Prototype parity: `swarm-debate.sh` as a run config (M6-T1)

The original bash prototype (`old_docs/swarm-debate.sh`) is reproduced as the committed preset
`src/swarm_harness/presets/swarm_debate.json`. The preset is pure data: an aim, an objective, and a
full `config.propose` payload. The core materializes it only through primitives on the command
bus. Acceptance test: `tests/integration/test_prototype_parity.py`. Decisions: ADR 0009.

| `swarm-debate.sh` | Swarm Harness |
| --- | --- |
| `AGENTS=(ada bo di ev)` on claude / codex / agy / opencode | `config.agents` (4 pairings) → `agent.spawn` via harness drivers |
| `runs/<id>/` folders | run registry + event log + artifact store |
| `board.md` + `bb finding/question/read` | `blackboard` topology; `blackboard.post` / `blackboard.read` |
| `bb publish BASE` (rejects stale base) | `candidate.publish` with explicit `revision = base + 1` (`invalid_candidate_revision` when stale) |
| `bb signoff N` / `bb objection N` (current draft only) | `candidate.approve` / `candidate.object`; only stances on the current revision count, **latest stance per reviewer wins** |
| "Revisions require fresh approval from every peer" | approvals of older revisions never count for the current one |
| CLOCK every `NUDGE_MIN` to non-working/non-blocked agents | `interaction_config.clock_interval_seconds` → kernel timer → `peer_review` CLOCK directives to idle agents |
| CLOCK on every new draft | `peer_review` directive to peers on `candidate.published` |
| "All four approve the same current revision" | `peer_review{count_author_approval}` exit → `static` policy `decision.request` → `unanimity{voters: [ada,bo,di,ev]}` |
| publish output, then exit | `run.terminate(accepted, selected_candidate_id)` + `FinalRunReport` |
| `trap cleanup` (`hc kill`, untrust agy) | lifecycle stop of all sessions + trust-lease teardown; CLOCK timer disarmed |
| agy pre-trust hack | harness driver `setup_trust` / `teardown_trust` / startup `reconcile_trust` |

## Not modeled in the core

- **Content checks** done by `bb publish` (a `## Open questions` heading is required; an unchanged
  draft is rejected) are task-specific. They belong to an evaluator or the agent-side tool.
- **"An agent exited before approving → abort"** is the runtime health path (M6-T3: staleness
  detectors and the recovery ladder, ending in escalation).
