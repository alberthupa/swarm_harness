# Persistence, Projections, Replay, and Reconciliation

This document explains how M2 realizes [arch_summary.md](../../arch_summary.md)
§3.2 rule 6, §8.5, and §13.1–§13.4.

## Storage port and adapters

- **Port contract (`core/domain/ports.py` & `core/domain/persistence.py`):**
  `StoragePort` defines append-only event storage (`append_events`, `load_events`
  with `after_seq`/`up_to_seq`, `last_seq`, `list_runs`), projection persistence
  (`save_projection`, `load_projection`, `delete_projections`), artifact blobs
  (`save_blob`, `load_blob`), atomic multi-artifact commits (`commit(CommitBatch)`),
  pending-effect outbox management (`load_pending_effects`, `update_pending_effect`),
  and durable command outcome lookup (`load_command_outcome`).
- **In-memory fake (`adapters/storage_memory/adapter.py`):**
  `InMemoryStorageAdapter` provides a thread-safe, copy-on-write transactional
  in-memory implementation for fast I/O-free unit and module tests.
- **SQLite + `events.jsonl` adapter (`adapters/storage_sqlite/adapter.py`):**
  `SqliteStorageAdapter` realizes the storage layout from `arch_summary.md` §13.2:
  ```text
  <base_dir>/
  ├── ledger.db
  └── runs/
      └── <run_id>/
          ├── events.jsonl
          └── artifacts/
  ```
  See [ADR 0004](../adr/0004-sqlite-atomic-commit-and-jsonl-mirror.md) for the
  atomic transaction and self-healing `events.jsonl` recovery design.
- **Shared conformance kit (`tests/contract/test_storage_contract.py`):**
  Both `InMemoryStorageAdapter` and `SqliteStorageAdapter` run the exact same
  contract test suite, plus SQLite-specific mid-tx rollback, JSONL repair, and
  hard process exit (`os._exit(137)`) tests in `tests/contract/test_storage_sqlite.py`.

## Five rebuildable projections (`core/domain/projections.py`, `core/kernel/projections.py`)

All five projections are pure immutable value models folded deterministically
from committed `Event` records via `apply_event_to_projections()` and
`fold_events()` (bundled as `RunProjectionSet`):

| Projection | Domain model | Contents |
| --- | --- | --- |
| `run_state` | `RunStateProjection` | Lifecycle status, aim, approval mode, active phase, interaction/decision protocols, locks, revisions, pending approvals, outcome, counters. |
| `roster` | `RosterProjection` | Active/killed agents, `(harness, model, effort, options)` pairings, pairing history, lifecycle status, health state, session ids, restart count. |
| `topology` | `TopologyProjection` | Graph kind, revision, normalized edges, agent roles, transition history with provenance. |
| `budget` | `BudgetProjection` | Hard limits (`max_tokens`, `max_cost_usd`, `max_wall_seconds`, `max_turns`), cumulative usage, per-agent usage breakdown. |
| `candidates` | `CandidatesProjection` | Published candidates, revision history with commit/artifact refs, peer approvals, objections, selected winner. |

`KernelStateStore` wraps `RunProjectionSet` behind `CommandBus`'s private
`_BusWriteToken`, guaranteeing projections update only from committed events.

## Deterministic replay and reconnect (`core/kernel/replay.py`)

- `ReplayEngine.replay(run_id, after_seq=0, *, up_to_seq=None, base_snapshot=None)`
  (and top-level helper `replay(storage, run_id, after_seq)`) reconstructs exact
  projections at any sequence number without invoking external adapters.
- `ReplayEngine.reconnect(run_id, *, after_seq=None, client_snapshot=None)`
  implements `snapshot + after_seq` reconnect semantics for stateless clients.
- `ReplayEngine.rebuild_projections(run_id)` folds from offset 0 and refreshes
  all five persisted projections.
- `ReplayScrubber(run_id, events)` (M9-T5) gives random access for the scrubber.
  - `frame(at_seq)` returns the event at that seq, every projection, and the names of the
    projections it changed.
  - `timeline()` lists landmark events.
  - It checkpoints every 64 events, so stepping in either direction refolds at most one
    window.
  - Served read-only as `run.replay` / `run.timeline`; used by `swarm replay` and the cockpit.
  - `tests/module/test_replay_scrubber.py` checks every frame against the live projections at
    that seq.

## Counterfactual forks (M9-T5, ADR 0018)

- A fork's log is the parent's events `1..N` plus `run.fork.seeded`.
  - Events are copied with their type, payload, actor, timestamp and phase; ids are re-keyed to
    the child.
  - Written atomically by `CommandBus.seed_forked_run` at `expected_last_seq = 0`.
- Replaying a child therefore reproduces the parent at `N` with no special case.
- `run.fork.seeded`:
  - detaches every agent;
  - applies the budget slice;
  - rewrites tree paths to the child's forest, which is restored from a `repo.bundle` covering
    `N`.
- `run_state.lineage` links parent and children.

## Atomic commits, ordered post-commit dispatch, and restart reconciliation

- **`CommandBus` (`core/kernel/bus.py`):**
  When configured with `storage: StoragePort` and optional
  `effect_dispatcher: EffectDispatcher`, `CommandBus.dispatch()` serializes
  commits per `run_id`, persists events + all five projections + pending effects
  + `CommandOutcomeRecord` in one `StoragePort.commit()` call, and only *after*
  commit succeeds enqueues pending effects and drains them outside the commit
  lock in strict commit sequence order.
- **`RestartReconciler` (`core/kernel/reconciliation.py`):**
  On startup, repairs `events.jsonl` (when storage implements `LogRepairable`),
  rebuilds missing or lagging projections, probes incomplete `PENDING` /
  `DISPATCHING` effects via `ReconciliationProbe` using stable `target_id`s,
  deduplicates already-active external launches/jobs, retries only safe or
  dedup-capable effects, and records non-deduplicable in-flight crashes as
  `AMBIGUOUS` (`AmbiguousDelivery`) without blind resends.

## Architecture guards added in M2

- `tests/arch/test_only_bus_mutates.py` enforces that no production module
  outside `core/kernel/bus.py` and `adapters/storage_*` invokes `.commit()` or
  `.append_events()` on storage, nor references internal write-token helpers.
- `tests/arch/test_architecture_guards.py` enforces that `sqlite3` is imported
  only inside `adapters/storage_sqlite/`.
