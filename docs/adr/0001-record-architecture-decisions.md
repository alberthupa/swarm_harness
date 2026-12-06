# ADR 0001: Record Architecture Decisions

- **Status:** Accepted
- **Date:** 2026-12-06

## Context

Swarm Harness is built iteratively across milestones (M0–M11) by independent
contributors and agents. Non-trivial choices — selecting libraries, narrowing
open questions from [arch_summary.md](../../arch_summary.md) §20, or adjusting
architectural guards — need durable written rationale so future contributors do
not relitigate settled decisions or accidentally drift from invariants.

## Decision

We will record non-trivial architectural and engineering decisions as numbered
Architecture Decision Records (ADRs) under `docs/adr/NNNN-short-title.md` using
the lightweight Nygard format:

- **Status** (`Proposed` | `Accepted` | `Superseded by NNNN`)
- **Context**
- **Decision**
- **Consequences**

Every ADR is linked from the milestone progress log (`progress/M<NN>.md`) in
which it was made, per [project.md](../../project.md) §5.

## Consequences

- Architectural intent stays version-controlled next to the code.
- Any change to an executable architecture guard (`.importlinter` or
  `tests/arch/`) must be accompanied by an ADR in the same PR.
- ADRs are immutable once accepted; later changes supersede earlier ADRs rather
  than rewriting history.
