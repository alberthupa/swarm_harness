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

## Modeled later in M6

| `swarm-debate.sh` | Swarm Harness |
| --- | --- |
| `bb publish`: draft must contain the line `## Open questions` | `DocumentRulesEvaluator` (`adapters/evaluator_document`, ADR 0014) flags the revision (`constraints_satisfied=False`). `unanimity{require_constraints_satisfied}` will not accept it |
| `bb publish`: "Draft N is unchanged" | Same evaluator: a revision byte-identical (modulo trailing newlines) to its predecessor fails |
| An agent exited before approving → abort | `StalenessMonitor` `session_exited` → `unresponsive` → recovery ladder `abort_if_unapproved` (M6-T3, ADR 0011) |

The preset now runs `evaluate_on_exit` before `decide_on_exit`. Drafts are referenced through
`candidate.publish{artifact_ref}`, and the evaluator resolves refs through a `DocumentLoader`:
`InMemoryDocuments` for fakes, `workspace_loader(root)` for files. A daemon running this preset
must register the `eval:document_rules` evaluator.

One difference from the script: `bb publish` *refused* a bad draft. Here the draft is published,
then flagged by an independent evaluator, and it can never be the accepted result. Peers see the
failed evaluation and must publish a fixed revision.
