# ADR 0004: SQLite Atomic Commit Point, `events.jsonl` Mirror, and Outbox Reconciliation

- **Status:** Accepted
- **Date:** 2026-12-06

## Context

Milestone M2 implements durable persistence, five rebuildable projections,
deterministic replay, and startup crash reconciliation
([architecture overview](../architecture/overview.md) §3.2 rule 6, §8.5, §13.1–§13.4):

1. Every accepted change, its events, updated projections, durable idempotency
   record, and pending external effects must commit atomically in **one
   transaction**; external work must execute only **after** commit succeeds.
2. Each run also needs an append-only, portable `runs/<run_id>/events.jsonl`
   file matching `arch_summary.md` §13.2 that can be replayed deterministically
   even without SQLite projections.
3. Crashes can happen mid-transaction, between database commit and JSONL flush,
   or mid-dispatch of an external side effect. On restart, the system must
   reconcile pending launches/jobs using stable ids, record ambiguous deliveries
   where adapters lack deduplication, and never blindly resend.
4. Dependencies should stay minimal and cross-platform.

## Decision

1. **Zero new third-party dependencies (`sqlite3` stdlib only in `adapters/storage_sqlite`):**
   - `SqliteStorageAdapter` uses Python's standard-library `sqlite3` in WAL mode
     with `PRAGMA synchronous = FULL`, `PRAGMA foreign_keys = ON`,
     `PRAGMA busy_timeout = 5000`, and explicit `BEGIN IMMEDIATE ... COMMIT`
     transactions.
   - An architecture guard (`tests/arch/test_architecture_guards.py`) enforces
     that `sqlite3` is imported **only** under `adapters/storage_sqlite/`.

2. **SQLite `BEGIN IMMEDIATE` as the single atomic commit point + self-healing `events.jsonl` mirror:**
   - `StoragePort.commit(CommitBatch)` writes `events`, `projections`,
     `pending_effects`, and `command_outcomes` inside one SQLite transaction with
     an optimistic `expected_last_seq` check. Any failure rolls back the entire
     transaction and leaves `events.jsonl` untouched.
   - Immediately after SQLite `COMMIT`, the committed events are appended as
     canonical sorted JSON lines to `runs/<run_id>/events.jsonl` and `fsync`ed.
   - On adapter open (and via `LogRepairable.sync_events_jsonl()`), any torn
     trailing JSONL line or events committed in SQLite that have not yet reached
     `events.jsonl` are deterministically truncated/appended so SQLite and
     `events.jsonl` stay strictly identical across crashes.

3. **Ordered post-commit outbox dispatch + startup `RestartReconciler`:**
   - `CommandBus` serializes commits per `run_id` under a commit lock, enqueues
     committed `PendingEffect` items in commit sequence order only *after*
     `StoragePort.commit()` succeeds, releases the commit lock, and drains the
     run's post-commit queue serially under a separate dispatch lock.
   - Before invoking `EffectDispatcher.dispatch(effect)`, the effect transitions
     `PENDING -> DISPATCHING` (`attempts += 1`), and `DISPATCHING -> COMPLETED`
     on return.
   - On restart, `RestartReconciler` repairs `events.jsonl`, rebuilds stale or
     missing projections from the event log, and probes external targets via
     `ReconciliationProbe`:
     - `ACTIVE` / `COMPLETED` -> marked `COMPLETED` with zero duplicate dispatch;
     - `PENDING` (`attempts == 0`) + `NOT_FOUND` -> dispatched once;
     - `DISPATCHING` (or `UNKNOWN`) + `supports_dedup == True` -> retried safely;
     - `DISPATCHING` (or `UNKNOWN`) + `supports_dedup == False` -> marked
       `AMBIGUOUS` with an `AmbiguousDelivery` record and **never** blindly resent.

## Consequences

- `pyyaml==6.0.4` remains the sole runtime third-party dependency.
- Partial writes cannot persist under mid-transaction failures or hard process
  termination (`os._exit(137)`).
- Both `InMemoryStorageAdapter` and `SqliteStorageAdapter` satisfy the identical
  `StoragePort` conformance kit (`tests/contract/test_storage_contract.py`).
- External adapters (sessions in M3, evaluators in M5) plug cleanly into
  `EffectDispatcher` and `ReconciliationProbe` without leaking concrete tech into
  `core/kernel`.
