# Checker verdict — M1 Domain, primitive registry, command bus, event log

- Commit/tag checked: `331b992` `m1-done` (HEAD `41eb513` = empty merge of the same tree; diff `m1-done..main` is empty)
- `task check`: **PASS** (ruff format 83 files, ruff check clean, mypy strict clean 83 files, 105 core + 14 arch + 2 integration + 4 event-contract tests, 11/11 import-linter contracts kept)
- `task arch`: **PASS** (11 contracts kept; 14 arch tests passed)
- Overall: **FAIL** (two blocking findings; everything else is solid)
- Blocking findings:
  1. **Internal-principal protection is too loose vs arch §8.3.**
     `primitives.yaml` sets `internal_only: true` on all 7 internal primitives but
     leaves `allowed_service_principals` empty (`None`), so *any* `ActorKind.SERVICE`
     principal can call *any* internal primitive. arch §8.3 says "only the
     corresponding service principals can call them"; `agent.heartbeat`,
     `agent.health.changed`, `agent.usage`, `limit.detected`, `evaluation.completed`,
     `deadline.reached`, `observe_session` should each be bound to their service
     principal. Concrete defect: an unrelated service principal (`id="totally_unrelated_service"`)
     fires `deadline.reached` and gets ACCEPTED. `core/kernel/authority.py:77-88`
     only checks the principal when the allow-list is non-empty. M1-T7 DoD wording
     ("only by service principals") is narrowly met, but the architecture is
     authoritative and requires the specific principal; the M1-T7 test
     (`tests/unit/test_internal_principals.py:104`) even asserts one service
     (`health_monitor`) may call **all** primitives, encoding the loose behavior.
     Reproduced: `tests/checker/m1/test_m1_checker_findings.py::test_unrelated_service_principal_cannot_call_internal_primitive` (7 cases fail).
  2. **Generic stub fallback lets unimplemented state-changing primitives silently "succeed".**
     `core/kernel/bus.py:154-179` routes *every* primitive without a typed handler to
     `_default_fallback_handler`, which emits `primitive.applied` and the bus replies
     `ACCEPTED`. Example: `run.terminate {outcome: aborted}` produces
     `primitive.applied` and the command is reported accepted, with no run state
     transition — an unimplemented state change masquerades as done, which directly
     undercuts M1-T4's "applying a command produces events via **typed** handlers"
     and the "only write path" honesty. Stub handlers are permitted, but the fallback
     should not be silently advertised as a successful application for primitives
     that change state. Reproduced: `tests/checker/m1/test_m1_checker_findings.py::test_state_changing_primitive_without_typed_handler_does_not_silently_succeed`.
- Non-blocking nits:
  - Progress-log commit `1193e9b` cites `docs/adr/0003-...` but the "close M1"
    commit's file list (`331b992`) does not include it; ADR 0003 does exist on disk
    and is tracked — verify it landed in a later/other commit before relying on git
    archaeology. (Cosmetic; file is present.)
  - M1-T5 "version-bump lint fails on incompatible change" is implemented as a
    test-only compatibility checker (`test_event_contract.py`), not a standing build
    rule that inspects diffs. Acceptable for now; flag as a follow-up so it is wired
    into a guard before event schemas start changing frequently.
- Per-task:
  - T1 PASS — 70/70 arch §8.3 primitives present (verified programmatically), codegen
    in sync with `primitives.yaml` (parity guard), schema round-trip test present.
  - T2 PASS — valid / unknown-primitive / bad-params / stale-revision / idempotent
    cases covered (`test_envelope_validation.py`).
  - T3 PASS — actor × mode × lock × budget table tests; allow/deny/pending
    representable (`test_authority_guard.py`).
  - T4 **FAIL** — pipeline is real and the single-write-path guard is strong
    (token capability + AST scan + runtime forge tests), but the generic fallback
    silently applies unimplemented state-changing primitives (finding 2).
  - T5 PASS — append-only per-run ordered log with `actor`/`cause`/`run_id`/`phase_id`,
    seq numbers, schema versioning; golden schema file; compatibility lint test.
  - T6 PASS — command_id and run-scoped idempotency_key replays return recorded
    outcome with no duplicate events; expected_revision mismatch rejected and logged.
  - T7 **FAIL** — non-service actors are correctly rejected (good), but the
    "corresponding service principal" requirement of arch §8.3 is not enforced
    (finding 1).
- Architecture audit (manual):
  - domain imports nothing internal; no `hc`/DB/HTTP/UI in domain — PASS (import-linter).
  - state mutates only via bus: token gate + AST scan; forged tokens rejected at
    runtime — PASS.
  - plugins return effects only — guard present (`test_plugin_purity.py`) — PASS.
  - registry/surface parity stub exists and is real (detects an unwired primitive) — PASS (M8 extends).
  - no cross-plane / daemon-root imports — PASS (import-linter).
- Test-quality audit: unit tests I/O-free; module pipeline test uses a fake clock;
  no live models; replay/schema tests present as required. PASS.
- Logging & git audit: `progress/M1.md` complete; ADR 0003 present; tag `m1-done`
  exists, pushed (peeled to `331b992`), `main` contains it; commit messages follow
  Conventional Commits. PASS (with the ADR-file-tracking nit above).

**Recommendation to owner:** Send M1 back to an implementer for two fixes before
advancing to M2: (1) bind each internal primitive to its corresponding service
principal in `primitives.yaml` (and tighten `test_internal_principals.py`), and
(2) stop the generic fallback from reporting ACCEPTED / emitting `primitive.applied`
for unimplemented state-changing primitives (e.g. reject with a clear
`not_implemented` outcome, or require an explicit typed handler for state-changing
categories). Everything else in M1 is well-built and the gate is genuinely green.
