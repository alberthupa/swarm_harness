# Checker verdict — M1 Domain, primitive registry, command bus, event log

## Re-check (2026-12-06) — PASS

- Commit/tag checked: `d062a39` `m1-done` (HEAD `f5cd804` = empty merge; both
  remediation commits `e1144eb` + `f10ca14` are ancestors of the tag). Tag
  re-pointed and re-pushed (origin peeled `d062a39`).
- `task check`: **PASS** (86 files formatted/linted/mypy strict clean; 114 core +
  14 arch + 2 integration + 4 event-contract tests; 11/11 import-linter).
- `task arch`: **PASS**.
- Checker reproduction suite `tests/checker/m1/`: **8/8 pass** (were 8/8 failing).
- Overall: **PASS**.

Both prior blocking findings are resolved and independently reproduced:

1. **Internal-principal binding (was T7 FAIL) — FIXED.**
   `primitives.yaml` now binds each internal primitive to its corresponding
   principal (`session_observer`, `health_monitor` ×2, `usage_meter`,
   `limit_watcher`, `evaluator_service`, `scheduler`). `core/kernel/registry.py`
   fails closed at load time if an `internal_only` primitive has no
   `allowed_service_principals`; `core/kernel/authority.py` fails closed at
   dispatch time (`service_principal_not_configured`). Verified by hand:
   `usage_meter` calling `agent.heartbeat` → REJECTED `service_principal_not_allowed`;
   correct principal → ACCEPTED. `test_internal_principals.py` now covers
   unrelated + cross-service principals and the fail-closed guard.
2. **Silent stub fallback (was T4 FAIL) — FIXED.**
   Generic `primitive.applied` fallback removed (`core/kernel/bus.py`). Un-handled
   **state-changing** primitives now reply REJECTED with
   `handler_not_implemented` and a `primitive.rejected` audit event; un-handled
   **read-only** primitives (all 11 correctly marked `read_only` in `primitives.yaml`)
   get a snapshot query handler emitting no events. Verified by hand:
   `run.terminate` → REJECTED; `run.status` → ACCEPTED with no events. Module test
   `test_unregistered_state_changing_primitive_is_rejected_not_silently_accepted`
   proves reject + read-only + register-handler-then-succeed.

Per-task (re-check): T1 PASS, T2 PASS, T3 PASS, T4 PASS, T5 PASS, T6 PASS, T7 PASS.

Non-blocking nits unchanged from the first review (version-bump lint is
test-only; ADR-0003 file-list note in `1193e9b`). Neither blocks the milestone.

**Recommendation to owner:** M1 is genuinely done; advance to M2.

---

## First review (2026-12-06) — FAIL (superseded by re-check above)

- Commit/tag checked: `331b992` `m1-done` (at first review)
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
