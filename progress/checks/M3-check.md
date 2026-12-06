# Checker verdict — M3 Session port, `hc` adapter, fake harness

- Commit/tag checked: `2df409c` (merge) / tag `m3-done` (branch head `83cb42b`)
- `task check`: PASS (ruff format/check clean; mypy strict clean in 118 files; 245 core + 19 arch + 2 integration + 4 event-contract passed; import-linter 12 kept, 0 broken)
- `task arch`: PASS (12 contracts kept; 19 arch tests passed)
- `task test:e2e`: PASS (8/8 against real local `hc 0.1.22` + `codex-cli 0.174.0`)
- Overall: **PASS-WITH-NITS**
- Blocking findings: none

## Per-task audit
- **M3-T1 Session port** — PASS. `SessionPort` (`core/domain/ports.py`) covers `spawn/send/interrupt/stop/read/status/subscribe/list_sessions/capability_descriptor`; `HarnessDriverPort` split out for command/trust resolution. Capability descriptor + `ResolvedLaunchSettings` vocabulary lives in pure `core/domain/session.py`. Shared conformance kit skeleton (`tests/contract/session_conformance.py`) is real and exercised.
- **M3-T2 Fake harness adapter** — PASS. `FakeSessionAdapter` is deterministic, scriptable (`FakeSessionScript`/`FakeTurnStep`), simulates idle/working/blocked/exited/lost/limit, enforces turn-gated send and blocked refusal, implements `ReconciliationProbe`. Passes the *same* 7-test conformance kit as `hc` (14/14 fake+hc_wire in `task check`).
- **M3-T3 `hc` adapter** — PASS. Framed JSON-RPC 2.0 (`hello{framed:true}` + 9-byte `<IBI` framing) implemented in `adapters/session_hc/protocol.py`, adapter in `adapter.py`. Mandatory `swarm_run`/`swarm_agent`/`swarm_harness` labels, `no_parent`/`outlive_parent` verified by conformance and real-hc e2e. Turn-gated send (refuse BLOCKED w/o force, wait/queue WORKING) matches kit. Wire-compatible in-process `MockHcFramedServer` lets the kit run without `hc` in CI; tagged e2e runs it against real `hc`.
- **M3-T4 Resolved settings recording** — PASS. `agent.spawn`/`pairing.replace` handlers resolve through `HarnessDriverPort`, emit versioned `agent.spawned`/`pairing.replaced` carrying resolved model/effort/flags/argv/harness-version + descriptor + pairing fingerprint, fold into `AgentRecord`, persist via SQLite, and replay identically. `compare_agent_settings` distinguishes alias-vs-resolved and proves cross-agent equivalence/difference. Genuine — records *resolved*, not just requested.
- **M3-T5 Codex driver + trust journal** — PASS (driver-level). `CodexHarnessDriver` builds descriptor-validated args, emits full `ResolvedLaunchSettings`; `CodexTrustJournal` uses `fcntl.flock`, ref-counted leases, atomic writes, managed markers preserving preexisting user trust, and reconciles dead-PID/inactive-run/orphan blocks. Unit + e2e (real codex spawn/stop/trust-cleanup) pass. See nit below on wiring.

## Architecture / test-quality audit
- Guards verified to *fire*: injected `import subprocess` into `core/domain` → `test_only_adapters_import_subprocess_pty_or_fcntl` FAILs as expected; removed afterward. `fcntl`/`pty` banned in domain; `session_hc` only imported by `adapters/session_hc` + `core/daemon`; adapters enforced as independent leaves (`.importlinter` #12).
- No live models in default suite: e2e uses local shell scripts / real binaries without LLM calls; default suite uses fake + in-process mock. Correct.
- Fake and `hc` share one kit — no test-double drift.

## Non-blocking nits (follow-ups, not blocking)
- **Trust journal is not wired into the spawn path.** `setup_trust`/`teardown_trust`/`reconcile_trust` exist on `HarnessDriverPort` and are exercised *directly* by the e2e test, but `SessionSpawnEffectDispatcher.dispatch` (`core/kernel/launch.py:222`) only calls `session_port.spawn`; `reconcile_trust` has **no startup caller** (composition root `core/daemon/__init__.py` is empty). ADR 0005 claims the journal is "reconciled on startup." This is out of M3's task scope (driver + journal are the deliverable; the daemon/AgentManager composition root arrives in M4), but it should be an explicit M4 task: wire trust acquire/teardown around `session.spawn` and call `reconcile_trust(active_run_ids=...)` on startup, plus a test proving a bus-spawned Codex agent gets trust set up.
- `test_launch_settings_recording` uses a stub driver for the alias-resolution path; the real `CodexHarnessDriver` persistence path is covered in a separate test but does not exercise `setup_trust`. Acceptable; the M4 wiring task above would close this.

## Recommendation
Accept M3 — every task DoD is met, `task check` and real-hc/codex e2e are green, and fake/hc share one conformance kit. Advance to M4; carry the trust-wiring nit forward as an explicit M4 task.
