# ADR 0016 — Approval gates: executing granted commands, supervised auto-approve, per-run overrides

- **Status:** Accepted
- **Date:** 2026-12-07
- **Milestone:** M8-T5 (arch_summary.md §8.2, §8.4, §8.5; ADR 0008 follow-up from M5-check #2)

## Context

Up to M7, `supervised` / `manual` mode produced `primitive.pending_approval`, and
`approval.grant` / `approval.deny` only emitted `approval.granted` / `approval.denied` and dropped
the entry from `pending_approvals`. Nothing ever ran the approved command; `approval.grant` was
accepted even for a command id that was never pending. Arch §8.4 also promises an optional
auto-approve after a timeout in `supervised` mode, a user-changeable approval mode, and per-run
actor-class overrides; ADR 0008 deferred the overrides (e.g. tightening `evaluation.request` to
`by_mode`) to M8-T5. `AuthorityGuard` already consulted `actor_permission_overrides` and
`operator_denied_primitives`, but nothing could set them.

## Decision

1. **Grant and deny act on a pending command only.** The bus's `approval.grant` / `approval.deny`
   handlers reject (`approval_not_pending`, logged as `primitive.rejected`) unless the command id
   is in `run_state.pending_approvals`. Rights are unchanged: user and operator may grant/deny;
   swarm agents and policies may not (no self-approval).
2. **A grant executes the command, as its proposer.** `approval.granted` moves the pending record
   to `run_state.approved_approvals`. Right after the grant commits (still inside the grant's
   `dispatch` call, after subscribers ran), `CommandBus.execute_approved` rebuilds the envelope
   from the pending record (the proposer actor is taken from the pending event's `actor`; the mode
   from a new optional `mode` field), re-authorizes it with `approved=True`, runs its handler, and
   commits the outcome **together with** `approval.executed {command_id, executed_command_id,
   primitive, status, auto}`. Its `cause` is the grant event.
3. **Approval satisfies the approval-mode step only.** `AuthorityGuard.authorize(...,
   approved=True)` turns `by_mode` into allow; actor rights (`deny`), operator delegation, locks
   set *after* the proposal, and the budget are checked again. A user who locks the dimension
   before granting therefore vetoes the execution (it records `primitive.rejected` +
   `approval.executed {status: rejected}`), matching §8.5 "reauthorize pending work before
   delivery or cancel it".
4. **At most once, crash-safe.** The executed command id is derived from the original
   (`<command_id>:approved`, `kernel/ids.approved_command_ids`), not from a counter, and
   `approval.executed` leaves `approved_approvals` in the same atomic commit. A crash between the
   grant and the execution leaves the entry in `approved_approvals`; `RunRecovery` executes it on
   restart (reported as `approval:<command_id>` in `resumed`). A second attempt finds nothing to
   run. The original command id's recorded outcome stays `pending_approval` — the historical
   reply; the final outcome is the `approval.executed` event.
5. **`approval.configure` (user only).** New primitive that sets, as event-sourced run state
   (`approval.configured` -> `run_state`): `approval_mode`, `auto_approve_after_seconds` (number,
   nullable to disable), `permission_overrides` (items `{actor_kind, primitive, rule}`; replaces
   the set) and `operator_denied_primitives` (replaces the set). Overrides may target `operator`,
   `swarm_agent` and `policy` only, and only non-internal registry primitives; anything else is
   rejected `invalid_params`. `KernelStateStore.authority_view` now reads overrides and operator
   delegation from the projection, so they replay. The operator cannot call it, so it cannot widen
   its own rights.
6. **Supervised auto-approve.** New internal primitive `approval.expire {command_id}` (service
   principal `approval_gate`). The kernel `ApprovalGate` arms a scheduler timer
   (`approval:<command_id>`, kind `approval_timeout`) per pending primitive when the run is
   `supervised` with a timeout, measured from the pending event's timestamp; it cancels on grant or
   deny, re-arms all pending commands when `approval.configure` changes the settings, and on
   restart re-arms for the time left. On expiry it dispatches `approval.expire`, whose handler
   re-checks that the command is still pending and the run still supervised with a timeout, then
   emits `approval.granted {auto: true, after_seconds}`; execution follows as in 2. Manual mode
   never auto-approves.
7. **Subscribers see rejected and pending commits.** The bus used to return early on stale,
   denied and pending outcomes without notifying subscribers. It now notifies them for every
   committed event, which the approval timers and live client streams (ADR 0017) rely on.
   Existing subscribers already ignore these event types.

## Consequences

- The supervised flow is complete: propose -> pending -> grant/deny/timeout -> executed or
  rejected, all in the log with causes. Veto = `approval.deny` before execution, or a lock set
  before granting; reverting an applied autonomous change remains a new user primitive (§8.4).
- `primitive.pending_approval` gains optional `mode`; new event schemas `approval.granted`,
  `approval.denied`, `approval.executed`, `approval.configured` (golden file extended; all
  additions optional / new types, so v1 stays compatible).
- `RunStateProjection` gains `approved_approvals`, `auto_approve_after_seconds`,
  `permission_overrides`, `operator_denied_primitives` (read with defaults from older stored
  projections).
- Run-level approval settings are set after `run.create`, through `approval.configure`; intake
  does not take them as `run.create` params.
