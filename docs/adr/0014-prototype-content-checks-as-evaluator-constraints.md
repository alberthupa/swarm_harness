# ADR 0014 — Prototype content checks as an independent evaluator constraint

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M6-T6 (arch_summary.md §12.1–12.2, §17.3)

## Context

`swarm-debate.sh` `bb publish` refused a draft that had no line exactly equal to
`## Open questions`, or that was identical to the draft it revised. ADR 0009 left these rules out
of the core because they are task-specific. M6-T6 requires them as a fake-backed evaluator
constraint in the `swarm_debate` preset: a bad revision must be flagged and must never be the
accepted result.

## Decision

1. **Evaluator.** The new adapter `adapters/evaluator_document` provides `DocumentRulesEvaluator`,
   an `EvaluatorPort` with id `eval:document_rules`.
   - It checks `required_headings` (exact line match) and `reject_unchanged` (comparison with the
     previous revision, ignoring trailing newlines).
   - It reports per-candidate `constraints_satisfied`, a composite score of 0 or 1,
     `unresolved_issues` in the script's wording, and `recommended_action: revise`.
   - Text is resolved from `artifact_ref` through a `DocumentLoader`: `InMemoryDocuments` (the
     fake) or `workspace_loader(root)`, which refuses paths outside `root`.
   - Like every evaluator it enforces the producer–evaluator firewall.
2. **Gateway.** `EvaluationGateway` now passes each candidate's revision history (`revision`,
   `summary`, `artifact_ref`, `published_by`) in `EvaluationRequest.metadata.candidate_history`.
   This change is generic and additive.
3. **Decision.** `unanimity` gains `require_constraints_satisfied`. A unanimously approved
   candidate qualifies only if an independent artifact evaluation of its *current* revision has
   `constraints_satisfied[cid] == True`. This uses the same check as `truth_wins`
   (`find_verified_independent_evaluation`). The rejection rationale names the vetoed candidates.
4. **Preset.** `swarm_debate` configures the evaluator, sets `evaluate_on_exit` before
   `decide_on_exit`, and sets `require_constraints_satisfied: true`. A rejected decision re-arms
   peer review and the static step (ADR 0009), so a fixed revision goes through the same loop.

## Consequences

- A bad revision is flagged *after* publishing; the script refused it *at* publish. Peers still
  see the failure (as an evaluation and a rejected decision) and must revise. A future
  agent-side `swarm` tool can run the same checks before publishing.
- A daemon running `swarm_debate` must register `eval:document_rules`. Without it, evaluation
  never completes and the run waits.
