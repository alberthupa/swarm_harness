# Checker verdict — M2 Persistence, projections, replay

- Commit/tag checked: `c90fb1e` / `e30d7e5` tag `m2-done`
- `task check`: PASS (ruff format/check clean; mypy strict clean in 100 files; 213 core + 17 arch + 2 integration + 4 event-contract passed; import-linter 11 kept, 0 broken)
- `task arch`: PASS (11 contracts kept; 17 arch tests passed)
- Overall: **PASS**
- Blocking findings: none

## Per-task audit
- **M2-T1 Storage port + in-memory fake** — PASS. `StoragePort` (`core/domain/ports.py:81`) covers events, ranges, projections, blobs, pending effects, command outcomes, atomic `commit`. In-memory adapter is thread-safe and stages copies before publishing (rollback-safe). Shared conformance kit parametrized over both adapters passes 9/9.
- **M2-T2 SQLite adapter** — PASS. `ledger.db` (WAL, `synchronous=FULL`, `BEGIN IMMEDIATE`) + `runs/<id>/events.jsonl` mirror + atomic artifact blobs. Mid-tx failures at `after_events`/`after_projections`/`before_commit` persist zero partial writes (verified by reopen). Genuine `os._exit(137)` subprocess kill test leaves consistent DB. Conformance kit passes against SQLite.
- **M2-T3 Projections** — PASS. Five projections (`run_state`, `roster`, `topology`, `budget`, `candidates`) as pure reducers; rebuild-from-log matches incremental snapshot byte-for-byte; JSON round-trip; sequence-gap/wrong-run rejected.
- **M2-T4 Replay** — PASS. `replay(run_id, after_seq)` handles from-0, from-N with/without snapshot, point-in-time `up_to_seq`; `reconnect()` implements `snapshot + after_seq`. Property test across 60 random streams proves determinism and split-associativity; SQLite↔JSONL replay identical.
- **M2-T5 Restart reconciliation** — PASS. `CommandBus` commits events+projections+pending effects+outcome atomically, drains effects strictly after commit in commit-seq order; concurrent commits verified monotonic (reproduced independently: dispatch `at_seq` order == commit order). `RestartReconciler` repairs JSONL, rebuilds stale projections, dedups already-active targets, retries only dedup-safe, records `AMBIGUOUS` with no blind resend; crash-mid-dispatch recovers with zero duplicate side effects and idempotent client retry.

## M2-specific probes run by checker
- Duplicate `idempotency_key`, duplicate `event_id`, duplicate `effect_id` all rejected identically by fake and SQLite.
- Live concurrency: 10 threads through `CommandBus` → post-commit dispatch order matched committed `at_seq` order exactly (no interleaving).
- Commit-failure path: zero post-commit effects, zero disk/memory mutation.
- Hard-kill mid-commit test genuinely returns exit 137 and recovers.

## Non-blocking nits (follow-ups, not blocking)
- `Sync_events_jsonl` repair runs on open and via reconciler; a test asserting that a dropped/duplicated JSONL line in the *middle* (not just torn tail) is repaired would strengthen the self-healing guarantee. Current behavior truncates at first divergence and re-appends from SQLite — correct, but only the tail case is exercised.
- `_grep`-based no-bus-mutation guard is AST-based on method names; consider asserting the guarded calls resolve to a `StoragePort` receiver to reduce false-negative risk (currently acceptable).

## Recommendation
Accept M2 — meets every DoD and the architecture; advance to M3.
