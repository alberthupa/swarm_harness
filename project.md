# Swarm Harness — implementation project plan & agent handoff

This file is the operating manual for building Swarm Harness. It is written so
that a fresh, independent agent can be pointed at it after every milestone and
know exactly what to do, in what order, and how to prove it is done. It also
carries the instructions for the **checker** agent that reviews each milestone.

Read first, in this order:

1. [swarm-harness-project.md](swarm-harness-project.md) — the *what* and *why*
   (product brief, owner decisions, aims).
2. [arch_summary.md](arch_summary.md) — the *how* (final architecture,
   invariants, contracts, test strategy, roadmap). This is authoritative for
   design; when in doubt, the architecture wins over this file, and this file
   wins over older proposals in `old_docs/`.
3. This file — the *execution plan*: milestones, tasks, definition of done,
   logging protocol, git flow, and checker instructions.

All documents are in English. Everything below is binding unless it explicitly
says "optional" or "later".

---

## 0. Locked decisions (do not relitigate)

These were decided by the owner. Do not open them again unless the owner asks.

| Decision | Value |
| --- | --- |
| Core language (v1) | **Python 3.11+** |
| Package/lint/test runner | a single `task check` gate (see §3). Recommended backing: `uv` + `ruff` + `mypy` + `pytest` + `import-linter`. |
| Architecture | Hexagonal, event-sourced, microkernel, command bus (§3 of arch_summary) |
| Runtime ownership | `swarmd` (our core) owns the outer loop; `hc` only runs individual agent sessions |
| Only write path | Primitives through the command bus |
| Persistence (v1) | SQLite + append-only `events.jsonl` + `repo.bundle` + artifact files |
| Wire protocol (v1) | framed JSON-RPC 2.0 over a local socket; MCP maps over the same registry |
| License | Apache-2.0 |
| Docs language | English |
| Milestone granularity | fine-grained (M1–M7 below; each split into tasks) |
| Default approval mode | `supervised` |

Anything the architecture marks as "open" that affects a task must be recorded
as an ADR (see §5) before implementing that task.

---

## 1. How to work (fresh agent, read this every time)

You are one agent picking up this repository at a milestone boundary. Follow this
loop exactly.

1. **Orient.** Read §0, §2 (status board), and the milestone you are assigned in
   §6. Read the linked architecture sections for that milestone. Do not start
   coding before you can state the milestone's *Definition of Done* back to
   yourself.
2. **Check the baseline.** Run `task check` on a clean checkout. It must be green
   before you change anything. If it is not green, stop and log the failure
   (§4) — do not build on a broken base.
3. **Work one task at a time.** Tasks are ordered. Keep the tree green after
   every task where practical; at minimum run the fast subset (`task check:fast`)
   frequently.
4. **Log as you go** using the progress log protocol in §4. Append, never rewrite
   history.
5. **Close the milestone** only when every task's DoD is met and `task check` is
   fully green. Then do the git flow in §5 and fill in the milestone's checklist
   in §6 and the status board in §2.
6. **Stop and hand off.** A separate checker agent (not you) reviews the
   milestone using §7 before the owner approves the next one.

Rules of engagement:

- **Never bypass the command bus.** If a task tempts you to mutate state
  directly, the task design is wrong — log it and fix the design.
- **Never weaken an architecture guard to make a test pass.** If a guard is
  genuinely wrong, propose an ADR (§5); otherwise make the code conform.
- **Keep adapters thin and swappable.** Concrete tech (`hc`, SQLite, git, shell,
  LLM APIs) lives only in `adapters/`.
- **Ports are the test seams.** Every external dependency is a port with a fake
  implementation for tests.
- **No live models in the default test suite.** Use fakes; real-harness tests are
  tagged and run explicitly or in CI/nightly.
- **Do not add dependencies casually.** Pin versions; justify each new runtime
  dependency in the task log.
- **Small commits, descriptive messages.** Conventional commits (see §5).

---

## 2. Status board (update at every milestone close)

Legend: `[ ]` not started · `[~]` in progress · `[x]` done & reviewed · `[!]`
blocked. Update the *Status* and *Reviewed by* columns when a milestone closes.

| Milestone | Status | Code landed | Checker verdict | Notes |
| --- | --- | --- | --- | --- |
| M0 — Repo bootstrap & `task check` gate | [x] | [x] | PASS | Reviewed & PASS ([M0-check.md](progress/checks/M0-check.md)); tag `m0-done` |
| M1 — Domain, registry, command bus, event log | [x] | [x] | PASS | Re-checked ([M1-check.md](progress/checks/M1-check.md)); both prior findings fixed, repro 8/8 green; tag `m1-done` @ `d062a39` |
| M2 — Persistence, projections, replay | [x] | [x] | PASS | Reviewed & PASS ([M2-check.md](progress/checks/M2-check.md)); tag `m2-done` @ `e30d7e5` |
| M3 — Session port + `hc` adapter + fake harness | [x] | [x] | PASS | Reviewed & accepted ([M3-check.md](progress/checks/M3-check.md), PASS-WITH-NITS); fake/hc share kit, real-hc e2e 8/8; tag `m3-done` @ `2df409c`. Follow-up nit tracked as M4-T6 |
| M4 — Execution plane: agents, topology, router, shared state | [x] | [x] | PASS | Reviewed & PASS ([M4-check.md](progress/checks/M4-check.md)); topology/router/shared-state/trust all proven; tag `m4-done` @ `393bb12` |
| M5 — Control + evaluation planes; first end-to-end loop | [x] | [x] | PASS-WITH-NITS (nits resolved) | Reviewed ([M5-check.md](progress/checks/M5-check.md)); nits #1/#3/#4/#5 fixed, #2 resolved by ADR 0008 & tracked in M8-T5; tag `m5-done` |
| M6 — Prototype parity, health, limits, durability | [x] | [x] | PASS-WITH-NITS (nits resolved) | Reviewed ([M6-check.md](progress/checks/M6-check.md)); finding 1 (departed-peer abort) + nit 2 fixed, nit 3 not reproducible (guarded by test), nit 4 accepted; tag `m6-done` |
| M7 — Git multi-tree model + workspace manager | [x] | [x] | PASS | Reviewed & re-checked ([M7-check.md](progress/checks/M7-check.md)): B1/N1/N2 fixed, regression in the wired suite, `task check` green; T1–T4 PASS; tag `m7-done` |
| M8 — Cockpit TUI, operator agent, client protocol | [x] | [x] | PASS | Reviewed & re-checked ([M8-check.md](progress/checks/M8-check.md)): initial FAIL (B1 `daemon stop` reply race, N1 cockpit reconnect, N2, palette nit) all fixed; fix is load-bearing (real-process regression fails pre-fix); `task check` green (core 473, arch 37, integration 111, event-contract 4); tag `m8-done` |
| M9 — Full dimension matrix, diagnostics, replay/fork | [x] | [x] | PASS-WITH-NITS (nits resolved) | Reviewed ([M9-check.md](progress/checks/M9-check.md)); T1–T5 PASS; N2 (sub-run truth-gate wording) fixed in docs, N3/N4 accepted; `task check` green (core 581, arch 37, integration 135, event-contract 4); ADRs 0018/0019; tag `m9-done` |
| M10 — RSI, benchmark suite, run history analytics | [x] | [x] | PASS — reviewed & accepted | Reviewed then rechecked ([M10-check.md](progress/checks/M10-check.md)); initial PASS-WITH-NITS, N1 (distiller re-derives the phase score from cited evals), N2 (pinned), N3 (bench `explored` on fallback), N4 (deny-by-default guard) all fixed with regression tests; recheck @ `54aba7c` green (core 652, arch 40, integration 150, event-contract 6), bench byte-identical pre/post-fix; ADR 0020; tag `m10-done` |
| M11 — Web sibling, packaging, release | [~] | [x] | PASS-WITH-NITS — greenlit | Checked on `m11-web-release` @ `4ab7583` ([M11-check.md](progress/checks/M11-check.md)): T1–T4 PASS, T5 PARTIAL (tag is the owner's); `task check` re-run green (core 686, arch 49/17 contracts, integration 170, event-contract 6), wheel/sdist contents + `package:smoke` verified, WebSocket sibling + browser hardening probed live. 4 non-blocking nits (N1 writer-error socket cleanup, N2 zipped-path static dir, N3 gateway-method source parse, N4 absent-Origin trust). Pending owner: push → Linux+macOS CI green → merge + tags `m11-done`/`v0.1.0` |

> Milestones M0–M7 together satisfy the architecture's original "M1 — Core spine
> and v1 loop"; M8 = original M2; M9 = M3; M10 = M4; M11 = M5. This split exists
> only to give each fresh agent a tractable, independently checkable chunk.

---

## 3. The build & quality gate

Everything runs through **one command** so a contributor and CI never diverge:

```text
task check
```

`task check` runs, failing fast:

1. `format` + `lint` + `typecheck`;
2. `unit`, `module/plane`, `plugin-contract`, `adapter-contract`, `schema`,
   `replay` tests;
3. **architecture guards** (import direction, no reverse deps, plane isolation,
   registry/surface parity, no-bus-mutation, port completeness, plugin purity);
4. `integration` tests on fakes;
5. `event-contract` compatibility check.

Fast local subset: `task check:fast` (format + lint + typecheck + unit +
architecture guards). A **pre-commit hook** runs `task check:fast`. CI runs the
full `task check`.

Optional, gated by tags and not required for a milestone to be green:
`task test:e2e` (real harnesses), `task test:cross` (Linux/macOS/Windows CI),
`task test:bench` (research/benchmark).

**Minimum tasks to create in M0** (names are guidance, structure is required):

- `task setup` — create venv / install deps (uv recommended).
- `task check` — full gate above.
- `task check:fast` — quick local gate.
- `task arch` — only the architecture guards.
- `task test` — only tests (unit+integration).
- `task test:e2e`, `task test:bench`, `task test:cross` — tagged suites.
- `task progress:new -- MILESTONE` — append a progress report (§4).

The architecture guard rule set must live in a committed config file (for
example `.importlinter` or `pyproject.toml`) and be readable by a human.

---

## 4. Progress logging protocol

Progress is recorded so that any later agent (or the owner, or the checker) can
reconstruct exactly what happened without git archaeology.

**Where:** `progress/` directory at repo root. One file per milestone:

```text
progress/
  M0.md
  M1.md
  ...
  TEMPLATE.md
```

**When:** create/update the milestone file *as you work*, not only at the end.
Append a new entry per notable step; never delete earlier entries.

**Format (copy `progress/TEMPLATE.md`):**

```markdown
# <Milestone id> — <title>

## Status
- State: in_progress | done | blocked
- Started: <ISO date> by <agent/model id>
- Last updated: <ISO date>

## Task checklist
- [x] <task id>: <one-line result>
- [ ] <task id>: ...

## Log (append-only, newest last)
### <ISO timestamp> — <agent/model id>
- Did: <what changed, files touched, key decisions>
- Why: <reasoning tied to DoD / architecture section>
- Tests: <commands run + result>
- Blockers: <none | description>
- Next: <what the next agent should do first>

## Definition of Done (filled at close)
- [ ] All tasks' DoD met
- [ ] `task check` green (paste command + summary line)
- [ ] Architecture guards include this milestone's new boundaries
- [ ] Progress log complete
- [ ] Git committed & pushed with the milestone tag
- [ ] Checker verdict recorded in §7

## Handoff note
<2–5 lines: what the next milestone agent must know>
```

**Meaning of "done" is enforced by `task check` plus the per-task DoD in §6.**
A task is not done because code exists; it is done when its DoD checklist passes
and the fast gate is green.

---

## 5. Git workflow & milestone release

**Branching:** trunk-based. `main` is always green. Do milestone work on a short
branch `m<NN>-<slug>` (e.g. `m01-command-bus`), merge back with a merge commit.

**Commits:** Conventional Commits, e.g.
`feat(kernel): add command bus pipeline`, `test(arch): enforce plane isolation`,
`docs(progress): close M1`. Reference the milestone: append `(M3)` or a task id in
the body.

**Per-task:** small commits, each passing `task check:fast`.

**Milestone close — required git steps (do not skip):**

1. Ensure `task check` is fully green and `progress/M<NN>.md` DoD is filled.
2. Update the status board (§2) and the milestone checklist (§6).
3. Commit: `docs(progress): close M<NN>`.
4. Tag: annotated tag `m<NN>-done`, e.g.
   `git tag -a m07-done -m "M7: git multi-tree model complete, task check green"`.
5. Merge the branch into `main` (merge commit, no squash — keep task history).
6. Push `main` and the tag: `git push origin main --tags`.
7. Record the tag and the `task check` summary line in the progress file.
8. **Stop.** Do not start the next milestone. The checker runs first (§7).

**ADRs:** any non-trivial decision (choosing a library, changing a contract,
resolving an "open" architecture question) goes in `docs/adr/NNNN-title.md` with
Status / Context / Decision / Consequences. Link it from the progress log.

**Implementation docs:** as code lands, keep `docs/` current:
`docs/architecture/` (how the code realizes arch_summary, module map, ports),
`docs/adr/` (decisions), `docs/runbooks/` (how to run/debug locally). A milestone
that adds a new subsystem must add or update the matching doc.

---

## 6. Milestones, tasks, and Definition of Done

Each milestone lists: **Goal**, **Tasks** (ordered, checkbox IDs), and a
**Milestone DoD**. Every task has its own DoD. A fresh agent starts at the first
unchecked task. All work must respect the invariants in
[arch_summary.md](arch_summary.md) §1.2 and the test strategy in §16.

> Conventions used below: `domain` = `core/domain`, `kernel` = `core/kernel`,
> `planes` = `core/planes`, `adapters` = `adapters/`, `plugins` = `plugins/`,
> `clients` = `clients/`. A "fake X" means an in-memory/test double implementing
> the X port.

---

### M0 — Repo bootstrap & `task check` gate

**Goal:** a green, enforceable baseline. Nothing else can proceed safely until
the gate and the hexagonal skeleton exist.

Status: [x]

**Tasks**

- [x] **M0-T1 — Project skeleton.** Create the layout from
  [arch_summary.md](arch_summary.md) §15.1 (`core/{domain,kernel,planes,learning,api,daemon}`,
  `plugins/`, `adapters/`, `clients/`, `docs/{architecture,adr,runbooks}`,
  `progress/`, `tests/{unit,module,contract,integration,arch,e2e}`). Add package
  `__init__.py` files and a `README.md` that points to the three top-level docs.
  - DoD: `python -c "import swarm_harness"`-style import works; layout matches
    §15.1; `README.md` links `swarm-harness-project.md`, `arch_summary.md`,
    `project.md`.

- [x] **M0-T2 — Tooling: `task setup` + `task check` + `task check:fast`.**
  Back with `uv`, `ruff` (format+lint), `mypy`, `pytest`, `import-linter`. Pin
  versions. Add `.pre-commit-config.yaml`.
  - DoD: `task check` runs and is green on an empty-but-structured repo;
    `task check:fast` green; versions pinned; pre-commit installed by `task
    setup`.

- [x] **M0-T3 — Base `domain` vocabulary (stubs allowed).** Define in
  `core/domain`: `Primitive`/`Envelope`, `Event`, `Effect`, `Actor`, `RunId`,
  `Port` interfaces (`SessionPort`, `EvaluatorPort`, `StoragePort`,
  `WorkspacePort`, `Clock`, `PluginInterface`). No behavior beyond types.
  - DoD: types import cleanly; unit tests assert field presence/serialization
    round-trip for `Envelope` and `Event`; mypy clean.

- [x] **M0-T4 — Architecture guards (import direction).** Configure
  `import-linter`/`tach` to enforce: `domain` imports nothing internal;
  `kernel → domain`; `planes → kernel, domain`; `plugins/adapters/learning →
  domain`; `clients` only via wire protocol; nothing imports `core/daemon`
  composition root; no cross-plane imports; `domain` never imports `hc`, a DB
  driver, HTTP client, or UI toolkit.
  - DoD: `task arch` passes; a deliberately bad import makes it fail (add one
    negative test under `tests/arch/` that programmatically checks the rule
    fires).

- [x] **M0-T5 — Progress logging scaffolding.** Add `progress/TEMPLATE.md`
  (§4 format) and `task progress:new`.
  - DoD: `task progress:new -- M0` creates `progress/M0.md` from the template.

- [x] **M0-T6 — Docs skeleton.** `docs/architecture/module-map.md` (how the
  code realizes arch_summary §5/§15), `docs/adr/0001-record-architecture-decisions.md`,
  `docs/runbooks/dev.md` (setup/run/test).
  - DoD: docs exist and are linked from `README.md`.

- [x] **M0-T7 — CI.** GitHub Actions: `task check` on push/PR (Linux first);
  cache uv/pip; upload test summary.
  - DoD: CI config committed; a trivial failing test proves CI blocks; remove it.

**Milestone M0 DoD**
- [x] All tasks above checked with their DoD met.
- [x] `task check` green locally and in CI.
- [x] `task arch` enforces every rule listed in M0-T4.
- [x] `progress/M0.md` complete; status board updated.
- [x] Tag `m0-done` pushed.

---

### M1 — Domain, primitive registry, command bus, event log

**Goal:** the spine. Primitives are the only write path; the bus validates,
authorizes, applies, and appends events atomically.

Status: [x]

Reference: arch_summary §8 (primitive contract), §3.2 (design rules), §8.5
(durability), §9 (plugin shape).

**Tasks**

- [x] **M1-T1 — Primitive registry.** `primitives.yaml` as the single source of
  truth; a loader that builds typed definitions (name, params schema, category,
  default permissions per actor class). Generate Python types from it.
  - DoD: registry loads; a unit test asserts every catalogued primitive from
    arch_summary §8.3 exists with a schema; a schema round-trip test passes.

- [x] **M1-T2 — Envelope validation.** Parse/validate an `Envelope` against the
  registry; reject unknown primitives/params with typed errors; support
  `command_id`, `expected_revision`, `cause`, `idempotency_key`.
  - DoD: unit tests for valid, unknown-primitive, bad-params, stale-revision,
    idempotent-replay cases.

- [x] **M1-T3 — Authority guard.** Implement actor-class rights + approval modes
  (`autonomous`/`supervised`/`manual`) + locks + budget hook. Decision:
  allow/deny/pending. No persistence yet — operate on an injected state view.
  - DoD: table-driven unit tests across actors × modes × locks matching
    arch_summary §8.4; denied and pending outcomes are representable.

- [x] **M1-T4 — Command bus pipeline.** `parse → validate → authorize → apply →
  emit events → reply`, with the single-write-path rule. Applying a command
  produces events via typed handlers (stub handlers allowed for now).
  - DoD: `tests/arch/test_only_bus_mutates.py` proves state cannot change except
    through the bus; a module test drives one primitive through the pipeline and
    asserts the event sequence and reply.

- [x] **M1-T5 — Event model + in-memory event log.** Append-only, per-run,
  ordered, with `actor`/`cause`/`run_id`/`phase_id`; per-run sequence numbers;
  event schema versioning.
  - DoD: events carry all provenance fields; an event-schema golden test passes;
    a version-bump lint fails on incompatible change without a bump.

- [x] **M1-T6 — Idempotency & conditional apply.** Replaying a `command_id`
  returns the recorded outcome; `expected_revision` mismatch is rejected.
  - DoD: unit tests prove both behaviors.

- [x] **M1-T7 — Internal-principal primitive protection.**
  `observe_session`, `agent.heartbeat`, `agent.health.changed`, `agent.usage`,
  `limit.detected`, `evaluation.completed`, `deadline.reached` callable only by
  service principals.
  - DoD: tests prove non-service actors are rejected.

**Milestone M1 DoD**
- [x] All tasks checked.
- [x] Architecture guards extended: nothing mutates state outside the bus; plugin
  purity test in place.
- [x] Registry/surface parity guard stub exists (full surfaces arrive in M8).
- [x] `task check` green; `progress/M1.md` complete; status board updated; tag
  `m1-done` pushed.
- [x] Checker verdict recorded: PASS — re-check after M1 fixes ([M1-check.md](progress/checks/M1-check.md); repro 8/8 passing)

---

### M2 — Persistence, projections, replay

**Goal:** durable state as projections of the append-only log; deterministic
replay; the storage port with a SQLite adapter and an in-memory fake.

Status: [~]

Reference: arch_summary §13.1–13.4, §8.5, §15.

**Tasks**

- [x] **M2-T1 — Storage port + in-memory fake.** Define `StoragePort` (append
  events, load event range, save/load projections, blobs) and an in-memory
  implementation.
  - DoD: adapters (fake) pass a shared `StoragePort` conformance kit.

- [x] **M2-T2 — SQLite storage adapter.** `events.jsonl` + SQLite projections;
  atomic commit of change+events+pending effects in one transaction.
  - DoD: same conformance kit passes against SQLite; a transaction test proves
    partial writes never persist.

- [x] **M2-T3 — Projections.** Run state, roster, topology, budget, candidates as
  rebuildable projections updated from events.
  - DoD: projection rebuild test folds the log and matches a snapshot.

- [x] **M2-T4 — Replay.** `replay(run_id, after_seq)` reconstructs state at any
  sequence; reconnect semantics (`snapshot + after_seq`) supported.
  - DoD: replay from offset 0 and from N both match expected snapshots; property
    test on random event streams.

- [x] **M2-T5 — Restart reconciliation.** On startup reconcile pending
  launches/jobs with stable ids; record ambiguous deliveries; no blind resends.
  - DoD: a simulated crash-mid-commit recovers to a consistent state; test
    asserts no duplicate side effects.

**Milestone M2 DoD**
- [x] Storage conformance kit green for fake and SQLite.
- [x] Replay determinism proven.
- [x] `task check` green; progress logged; tag `m2-done` pushed.

---

### M3 — Session port, `hc` adapter, fake harness

**Goal:** the only way agents are launched is through a session port; `hc` is one
adapter; a fake harness makes everything testable without live models.

Status: [x]  (checker: PASS-WITH-NITS accepted as PASS, [M3-check.md](progress/checks/M3-check.md); nit tracked as M4-T6)

Reference: arch_summary §10.6 (`hc` contract), §10.7 (capability descriptor),
§5.1 driven adapters, §10.8 (harness matrix as adapter-owned data).

**Tasks**

- [x] **M3-T1 — Session port.** `spawn/send/interrupt/stop/read/status/subscribe`
  + capability descriptor types.
  - DoD: port defined; conformance kit skeleton created.

- [x] **M3-T2 — Fake harness adapter.** Scriptable fake: emits status events,
  accepts sends, can simulate idle/blocked/exited/limit.
  - DoD: fake passes the session conformance kit; deterministic in tests.

- [x] **M3-T3 — `hc` adapter.** Framed JSON-RPC client for
  `terminal.run/send/interrupt/kill/rm/read/list` and `events.subscribe`; launch
  labels (`swarm_run`, `swarm_agent`, `swarm_harness`), `no_parent`,
  `outlive_parent`; turn-gated send.
  - DoD: adapter passes the conformance kit against a local `hc` (integration,
  tagged); capability descriptor populated for one harness.

- [x] **M3-T4 — Capability descriptor & resolved settings recording.** Store
  resolved launch settings + descriptor per agent in the run record.
  - DoD: test asserts resolved settings (model, effort, flags) are persisted and
  comparable.

- [x] **M3-T5 — One harness driver (Claude Code or Codex).** Build launch
  command from descriptor; trust/permission setup with an advisory-locked
  reference-counted journal reconciled on startup.
  - DoD: driver unit tests for arg construction and journal cleanup; tagged
  integration test spawns and stops a real session (optional in CI).

**Milestone M3 DoD**
- [x] Session conformance kit green for fake and `hc`.
- [x] Capability descriptors + resolved settings recorded.
- [x] Tag `m3-done` pushed; progress logged.

---

### M4 — Execution plane: agents, topology, router, shared state

**Goal:** the runtime enforces topology and shared-state access; agents can only
talk through the router.

Status: [x]  (checker: PASS, [M4-check.md](progress/checks/M4-check.md))

Reference: arch_summary §10.1, §10.3 (topology matrix), §10.4 (interactions),
§5.1 execution plane.

**Tasks**

- [x] **M4-T1 — Agent manager.** Lifecycle state machine
  (`created→starting→working→idle→done`, `blocked/exited/lost/failed`); spawn via
  session port; emit lifecycle events.
  - DoD: state-machine tests for all transitions; spawn/kill go through the port.

- [x] **M4-T2 — Topology service.** Graph model; `config → graph`; all nine
  topologies representable (v1 subset per arch §17.1 active first).
  - DoD: pure unit tests per topology; `topology.reconfigure` updates the graph
  via the bus.

- [x] **M4-T3 — Message router.** Enforce the topology matrix on
  `message.send`/blackboard ops; deny with reason; log denials.
  - DoD: table tests covering arch §10.3 rows for the v1 topologies; denied
  messages never delivered.

- [x] **M4-T4 — Shared state.** Blackboard posts, hypotheses (open/dismiss/
  reopen), candidates (revisions, approvals) with provenance, all via primitives.
  - DoD: primitives produce correct events; provenance asserted.

- [x] **M4-T5 — Interaction protocol engine + 2–3 plugins.** e.g. independent
  exploration, deliberation, peer review; directives + exit conditions.
  - DoD: plugin conformance suite passed by each; engine emits
  `phase.exit_condition_met` correctly.

- [x] **M4-T6 — Trust journal lifecycle & startup wiring (M3 follow-up).** Wire
  `HarnessDriverPort.setup_trust` / `teardown_trust` around `session.spawn` and
  session stop/kill in the execution plane / `SessionSpawnEffectDispatcher`, and
  invoke `reconcile_trust(active_run_ids=...)` during startup reconciliation
  (`core/daemon` / `AgentManager`).
  - DoD: bus-driven test spawns and stops a `CodexHarnessDriver` agent and
  asserts trust lease acquisition and teardown; startup reconciliation test
  proves stale trust leases are cleaned on daemon boot.

**Milestone M4 DoD**
- [x] Topology + router enforcement proven by the matrix tests.
- [x] Shared-state primitives go only through the bus.
- [x] Harness trust journal wired into spawn/stop lifecycle and startup reconciliation (M4-T6).
- [x] Tag `m4-done` pushed; progress logged.

---

### M5 — Control + evaluation planes; first end-to-end loop

**Goal:** the outer loop runs: intake → phases → control transitions → evaluation
→ decision → terminate, on fakes.

Status: [x]  (checker: PASS-WITH-NITS, [M5-check.md](progress/checks/M5-check.md); nits #1/#3/#4/#5 fixed in M5 cleanup, #2 decided via ADR 0008 with optional per-run gating tracked in M8-T5)

Reference: arch_summary §7 (lifecycle), §11 (control), §12 (evaluation), §6
(two loops), §9 (plugins), §7.1 (intake).

**Tasks**

- [x] **M5-T1 — Objective manager + intake (D6).** `run.create(aim)` → intake
  config → `objective.propose` + `config.propose` → approval → running.
  - DoD: lifecycle state tests; intake uses the bus; versioned objective/config.

- [x] **M5-T2 — Scheduler / outer loop.** Event-driven dispatch, timers/ticks,
  phase transitions.
  - DoD: deterministic tick tests; no busy-wait; events drive transitions.

- [x] **M5-T3 — Control policy engine (static + rule table).** Emits proposed
  primitives; hybrid rules + agent proposals.
  - DoD: rule-table tests map `(state, evidence)` → expected primitives; policy
  never mutates directly.

- [x] **M5-T4 — Decision engine (subset).** none, unanimity, majority, best-of-N,
  truth-wins; truth-based gated on independent evaluation.
  - DoD: reducer unit tests; truth-wins cannot accept without
  `constraints_satisfied == true`.

- [x] **M5-T5 — Evaluation gateway + shell evaluator + fake evaluator.**
  `EvaluationRequest`/`EvaluationResult`; clean-room checkout; independent
  identity.
  - DoD: contract tests; producer≠evaluator proven (author cannot self-verify).

- [x] **M5-T6 — Lifecycle/termination.** `run.terminate(accepted|aborted|
  budget_exhausted)`, final report, clean shutdown.
  - DoD: termination tests; final run record written.

- [x] **M5-T7 — First end-to-end on fakes.** A minimal aim completes a full run
  with ≥2 phases and a decision.
  - DoD: integration test runs aim→result deterministically on fakes; event log
  replayable.

**Milestone M5 DoD**
- [x] End-to-end aim→result green on fakes.
- [x] Evaluation firewall + truth-wins invariant proven.
- [x] Tag `m5-done` pushed; progress logged.

---

### M6 — Prototype parity, health, limits, durability

**Goal:** reproduce the `swarm-debate.sh` workflow as a config; add preflight +
runtime health, provider-limit fallback, and crash recovery. **This is the
architecture's acceptance test for the spine.**

Status: [~]

Reference: arch_summary §17.3 (prototype mapping), §10.2 (health), §11.1.1
(limits), §8.5 (durability), §11.4 (failure handling).

**Tasks**

- [x] **M6-T1 — Prototype-as-config.** Blackboard topology + peer-review
  interaction + unanimity decision + static policy reproducing `swarm-debate.sh`.
  - DoD: integration test asserts the same approve-all-current-revision outcome;
    linked from `progress/M6.md`.

- [x] **M6-T2 — Preflight `health.check`.** Static checks + bounded response
  probe + verdict caching + fallback/escalate.
  - DoD: healthy/degraded/unhealthy fixtures; no real phase starts on unhealthy.

- [x] **M6-T3 — Runtime staleness monitor.** liveness vs progress; detectors;
  `agent.heartbeat`/`agent.health.changed`; recovery ladder (nudge/interrupt/
  restart/replace/reduce/escalate) chosen by policy.
  - DoD: fake clock drives idle/stall fixtures; recovery actions asserted.
  - DoD (from M6-T1, prototype parity): an agent whose session exits before it
    approved the current revision is detected and handled by the ladder (ends in
    escalate/abort, like `swarm-debate.sh`); asserted on the `swarm_debate` preset.

- [x] **M6-T4 — Provider-limit handling.** `limit.*` classification; retry/
  reroute/compact/reduce/escalate; continuity via `pairing.replaced`; budget
  accounting.
  - DoD: limit fixtures through the fallback ladder; continuity preserved; no
  budget leak.

- [x] **M6-T5 — Crash recovery.** Replay log tail; rebind sessions by label;
  reconcile pending jobs.
  - DoD: kill-and-restart-daemon test recovers a run.
  - DoD (from M6-T1): in-memory kernel timers, including the interaction
    `interaction_clock` (ADR 0009), are re-armed from the event log on restart.

- [x] **M6-T6 — Prototype content checks as evaluator constraints.** The
  `swarm-debate.sh` `bb publish` rules the core does not model (document must
  contain a `## Open questions` heading; an unchanged revision is rejected) become
  a fake-backed artifact evaluator/constraint wired into the `swarm_debate` preset.
  - DoD: a revision missing the heading or identical to the previous revision is
    flagged by the evaluator and cannot be the accepted result; the parity test
    still passes.

- [x] **M6-T7 — Close leaked SQLite connections in tests.**
  Some tests never close `SqliteStorageAdapter`, surfacing a non-failing
  `PytestUnraisableExceptionWarning` at GC. (Correction: the files first named
  here, `test_restart_reconciliation.py` and `test_storage_sqlite.py`, close via
  `with`; a tracking probe found the real leaks in `test_end_to_end_loop_fakes.py`,
  `test_prototype_parity.py`, `test_lifecycle_termination.py`,
  `test_objective_intake.py`.)
  - DoD: every test closes its adapters (fixture or context manager);
    `pytest -W error::pytest.PytestUnraisableExceptionWarning tests/unit
    tests/module tests/contract` passes.

**Milestone M6 DoD**
- [x] Prototype reproduced as a config (the architecture acceptance test).
- [x] Health, limits, recovery proven on fakes.
- [x] Tag `m6-done` pushed; progress logged.

---

### M7 — Git multi-tree model + workspace manager

**Goal:** a run owns a forest of git trees; cross-agent coordination is expressed
by refs; merges are explicit recorded primitives.

Status: [x] (checker: PASS after re-check, [M7-check.md](progress/checks/M7-check.md))

Reference: arch_summary §10.5 + §10.5.1, §13.2 (storage layout `trees/`,
`repo.bundle`), §13.4 (replay/fork).

**Tasks**

- [x] **M7-T1 — Workspace port + fake.** Create/checkout/branch/merge/diff/
  promote/list; stable per-agent view path (symlink/junction).
  - DoD: conformance kit for the port (fake passes first).

- [x] **M7-T2 — Git tree adapter.** Run root at `base_sha`, per-candidate/
  per-agent trees, integration tree, sub-run trees; `repo.bundle` capture;
  non-git shadow-repo fallback.
  - DoD: fixture repo drives branch/merge/promote; `repo.bundle` replays.

- [x] **M7-T3 — `tree.*` primitives via the bus.** All tree operations recorded
  with resulting commit ids; conflicts recorded.
  - DoD: primitives emit tree events; replay reconstructs the forest.

- [x] **M7-T4 — cwd rebind strategies.** `symlink_live` / `respawn_with_handoff`;
  continuation handoff.
  - DoD: fake harness with cached realpath survives a workspace switch.

**Milestone M7 DoD**
- [x] Multi-tree coordination proven; every hand-off has a commit id in the log.
- [x] Tag `m7-done` pushed; progress logged. **This closes the original v1
  "core spine" milestone.**

---

### M8 — Cockpit TUI, operator agent, client protocol

**Goal:** the human-facing v1: a stateless TUI over the control API + event
stream, a primitive-translating operator agent, approval gates.

Status: [x]  (checker: PASS after re-check, [M8-check.md](progress/checks/M8-check.md); tag `m8-done`)

Reference: arch_summary §14 (clients/interfaces), §5.1 clients, §7.1 approval.

**Tasks**

- [x] **M8-T1 — Local-socket JSON-RPC gateway.** Commands + queries +
  subscriptions; reconnect via `after_seq`.
  - DoD: client reconnect test streams missed events then resumes live.

- [x] **M8-T2 — Registry-driven CLI.** All primitives exposed; generated from
  registry; **registry/surface parity guard** now fully enforced.
  - DoD: parity test: every registry primitive appears in CLI/MCP/help; adding
  one without regenerating surfaces fails.

- [x] **M8-T3 — Cockpit TUI (minimal).** Objective, roster, phase, eval, budget,
  event feed, approvals; command palette; `hc attach` jump-in.
  - DoD: TUI snapshot/render tests; no authoritative state in the client.

- [x] **M8-T4 — Operator agent.** NL→primitives via MCP/socket; preview before
  execute; no privileged path.
  - DoD: operator output validated against registry; cannot bypass the bus.

- [x] **M8-T5 — Approval gates.** supervised/manual flows end to end; expose optional
  per-run `actor_permission_overrides` (e.g. tightening `evaluation.request` /
  `decision.request` to `by_mode`) and supervised auto-approve timeout per
  [ADR 0008](docs/adr/0008-supervised-mode-gating-and-lock-semantics.md) (M5-check #2).
  - DoD: approval tests for grant/deny/timeout/veto and optional per-run gate overrides.

**Milestone M8 DoD**
- [x] TUI + CLI + operator agent all clients of one runtime.
- [x] Registry/surface parity enforced across all surfaces.
- [x] Tag `m8-done` pushed; progress logged.

---

### M9 — Full dimension matrix, diagnostics, replay/fork

**Goal:** all topologies/interactions/decisions; process diagnostics; replay
scrubber and counterfactual fork.

Status: [x]

Reference: arch_summary §9, §10.3, §10.4, §12.3 (diagnostics), §13.4
(replay/fork).

**Tasks**

- [x] **M9-T1 — Remaining topologies** (hierarchy, sparse, linear, hybrid) +
  matrix tests.
- [x] **M9-T2 — Remaining interactions** (delegation, negotiation, synthesis,
  emergent, adversarial, blackboard collaboration).
- [x] **M9-T3 — Remaining decisions** (weighted, Pareto, argument-based,
  satisficing, agentic sub-run / fork).
- [x] **M9-T4 — Process diagnostics** (premature convergence, minority neglect,
  stagnation, chatter) + `diagnostic.*` events.
- [x] **M9-T5 — Replay scrubber + `swarm fork --at-seq`.**
  - DoD per task: plugin conformance suite passes for each new plugin; diagnostics
  have fixture traces; fork reproduces and diverges correctly from `repo.bundle`.

**Milestone M9 DoD**
- [x] Every dimension in arch §17.1 "Later" moved to implemented (or explicitly
  deferred with an ADR): ADR 0019 §5.
- [x] Tag `m9-done` pushed; progress logged.

---

### M10 — RSI, benchmark suite, run-history analytics

**Goal:** cross-run learning that is evidence-gated; A/B benchmarking.

Status: [x] — implemented, checker PASS (recheck) greenlighted, merged, tagged `m10-done`

Reference: arch_summary §13.3 (ledger schema), §13.5 (RSI).

**Tasks**

- [x] **M10-T1 — Ledger schema + run registry + exports (CSV/Parquet).**
- [x] **M10-T2 — Trajectory distiller** (marginal score/cost, competence tables,
  evidence-gated lessons only).
- [x] **M10-T3 — Prior/lesson retrieval at intake** with exploration floor.
- [x] **M10-T4 — `swarm bench`** (policy A vs B; RSI vs cold-start; fixed seeds).
  - DoD per task: schema tests; distiller never stores unverified opinion; bench
  runs reproducible and emits comparable records.

**Milestone M10 DoD**
- [x] RSI is evidence-gated and measurable; bench reproducible (ADR 0020;
  `tests/integration/test_bench.py`, `tests/integration/test_rsi_ledger_daemon.py`).
- [x] Tag `m10-done` pushed; progress logged.

---

### M11 — Web sibling, packaging, release

**Goal:** v1 public release: web client over the same API, cross-platform
packaging, Apache-2.0, docs.

Status: [~] — implementation and checker review done on `m11-web-release`; merged/tagged by owner after the first Linux+macOS CI run (checker PASS-WITH-NITS, greenlit — [M11-check.md](progress/checks/M11-check.md))

Reference: arch_summary §18.

**Tasks**

- [x] **M11-T1 — Loopback WebSocket server** (same JSON-RPC messages).
- [x] **M11-T2 — HTML cockpit sibling** (static SPA; no server-side user code).
- [x] **M11-T3 — Packaging** (Python launcher + `hc` prerequisite documented;
  cross-platform CI; optional single-binary later). CI configured for Linux + macOS;
  first GitHub run pending push.
- [x] **M11-T4 — License, credentials docs, `swarmharness.dev` static hub stub.**
- [ ] **M11-T5 — Release** (signed/tagged v0.x; release notes; installers). Prepared:
  `CHANGELOG.md`, `docs/releases/v0.1.0.md`, `.github/workflows/release.yml` (attested
  wheel + sdist on a `v*` tag); the tag itself is the owner's.

**Milestone M11 DoD**
- [ ] Web client is a sibling of TUI over one API.
- [ ] Cross-platform CI green; install docs verified on at least Linux + one
  other OS.
- [ ] Tag `m11-done` (release) pushed; progress logged.

---

## 7. Checker agent instructions (runs after every milestone)

You are the **checker**. You did not write this milestone; another agent did. Your
job is to decide whether it is genuinely done and to leave the owner a crisp
verdict. You do not implement features. You may write only: the checker section of
the milestone's progress file, a verdict file, and (if needed) a failing test that
demonstrates a defect.

**Ground rules for the checker**
- Be adversarial but fair. The question is "does this meet its DoD and the
  architecture", not "would I have written it differently".
- Judge against [arch_summary.md](arch_summary.md) and this file's milestone DoD,
  not personal taste.
- **Never fix production code yourself.** File a precise finding and fail the
  milestone; the implementer fixes it.
- You may add `tests/checker/<milestone>/` with reproduction tests for defects.
- Record everything in `progress/M<NN>.md` under a `## Checker verdict` section
  and in `progress/checks/M<NN>-check.md`.

**Checker procedure (general, every milestone)**

1. **Read** the milestone section (§6), its DoD, `progress/M<NN>.md`, and the
   relevant arch_summary sections.
2. **Baseline:** clean checkout at the milestone tag; run `task check` yourself.
   Record the exact command and result. A red gate = automatic FAIL.
3. **Task audit:** for each task in §6, verify its DoD is actually met (not just
   claimed). Check code, tests, and docs. Mark each: PASS / FAIL / PARTIAL.
4. **Architecture audit:** run `task arch`; then inspect for drift by hand:
   - domain imports nothing internal / no `hc`/DB/HTTP/UI;
   - no cross-plane direct calls; no imports of the daemon composition root;
   - state only mutates via the bus (grep for direct writes/appends);
   - plugins return effects only; no kernel writes from plugins;
   - new primitives appear on every surface (registry parity);
   - event/primitive schema changes are versioned.
5. **Test-quality audit:** unit tests are I/O-free; integration uses fakes;
   contract kits cover fake + real adapters; no live models in default suite;
   replay/schema tests present where the milestone requires them.
6. **Logging & git audit:** progress file complete; ADRs recorded for decisions;
   commit messages sensible; tag `m<NN>-done` exists and is pushed; `main` green.
7. **Write a verdict** with per-task PASS/FAIL/PARTIAL, findings (file:line),
   and a one-line recommendation to the owner.

**Verdict format** (`progress/checks/M<NN>-check.md`):

```markdown
# Checker verdict — M<NN> <title>
- Commit/tag checked: <sha> <tag>
- `task check`: PASS|FAIL (<summary>)
- `task arch`: PASS|FAIL
- Overall: PASS | FAIL | PASS-WITH-NITS
- Blocking findings: <list with file:line>
- Non-blocking nits: <list>
- Per-task: T1 PASS, T2 FAIL (...), ...
```

A milestone may only advance to the next when the checker verdict is **PASS** or
the owner explicitly accepts **PASS-WITH-NITS** with the nits logged as
follow-up tasks.

**Per-milestone sharpening (what to look at hardest)**

- **M0:** Does `task check` actually fail on a bad import/test? Are versions
  pinned? Does the layout match §15.1? Is the gate wired into CI?
- **M1:** Is the bus truly the only write path (try to mutate state another way)?
  Does idempotency return recorded outcomes? Are internal primitives locked?
- **M2:** Is commit atomic (kill mid-write test)? Does replay match snapshots
  exactly? Concurrent commit/post-commit ordering correct?
- **M3:** Does the fake pass the same conformance kit as `hc`? Are labels/
  `outlive_parent` set? Are resolved settings recorded, not just requested?
- **M4:** Try to bypass the router (direct session send) — it must be impossible.
  Do denied messages get logged with reasons? Matrix rows all covered?
- **M5:** Can a candidate author self-verify? (Must be no.) Is truth-wins gated on
  independent evaluation? Is the loop deterministic on fakes?
- **M6:** Does preflight block unhealthy pairings? Does a limit reroute preserve
  candidate/context? Does crash recovery avoid duplicate side effects? Does the
  prototype config reproduce the original outcome?
- **M7:** Does every hand-off carry a commit id in the log? Does `repo.bundle`
  fully replay the forest? Are merge conflicts recorded, not silently lost?
  Does a cached-realpath harness survive a tree switch?
- **M8:** Can the TUI/operator act without the bus? (Must not.) Is parity guard
  real (adding a primitive without surfaces fails)? Do approval modes all work?
- **M9:** Does each new plugin pass the conformance suite? Do diagnostics fire on
  fixture traces? Does fork diverge correctly from the recorded state?
- **M10:** Is every stored lesson backed by a verified eval delta? Is bench
  reproducible (same seed/base → same records)?
- **M11:** Is the web client truly a sibling (same messages)? Do install docs
  work on the stated OSes?

**What to do on FAIL:** update `progress/M<NN>.md` `## Checker verdict` with
blocking findings and set overall FAIL. The owner will route a fresh implementer
agent to it. Do not advance the status board; do not approve the next milestone.

---

## 8. Quick reference: where things live

| Thing | Location |
| --- | --- |
| Product brief | [swarm-harness-project.md](swarm-harness-project.md) |
| Architecture (authoritative) | [arch_summary.md](arch_summary.md) |
| Superseded proposals (context only) | `old_docs/` |
| This plan | `project.md` |
| Progress per milestone | `progress/M<NN>.md` |
| Checker verdicts | `progress/checks/M<NN>-check.md` |
| Decisions | `docs/adr/` |
| How code realizes the arch | `docs/architecture/` |
| Dev/setup/run | `docs/runbooks/` |
| Primitive registry (source of truth) | `primitives.yaml` |
| Core (hexagon) | `core/{domain,kernel,planes,learning,api,daemon}` |
| Plugins | `plugins/{topology,interaction,decision,evaluator,diagnostic,health,policy}` |
| Adapters | `adapters/{session_hc,harness_*,storage_sqlite,workspace_git,evaluator_*}` |
| Clients | `clients/{cli,tui,agent_tool,operator,web}` |
| Tests | `tests/{unit,module,contract,integration,arch,e2e,checker}` |

---

## 9. Handoff cheat-sheet (print this)

**Fresh implementer agent, first 6 steps:**
1. Read §0, §2, and your assigned milestone in §6.
2. `task check` must be green before you touch anything.
3. Work tasks in order; run `task check:fast` often.
4. Append to `progress/M<NN>.md` as you go (never rewrite).
5. At close: `task check` green → update §2 + §6 → commit → tag `m<NN>-done` →
   merge → push `main --tags`.
6. Stop. The checker runs before the next milestone.

**Checker agent, first 6 steps:**
1. Read §7 + the milestone DoD + its progress file.
2. Clean checkout at `m<NN>-done`; run `task check` and `task arch`.
3. Audit each task's DoD, then the architecture, then test quality, then git/log.
4. Put reproduction tests for defects under `tests/checker/<milestone>/`.
5. Write `progress/checks/M<NN>-check.md` and `## Checker verdict` in the
   progress file.
6. Verdict PASS / PASS-WITH-NITS / FAIL; never fix prod code yourself.

**Golden rule:** the architecture is executable. If `task check` is green and the
guards are honest, drift cannot merge. When a guard blocks a legitimate change,
change the guard in the same reviewed PR with an ADR — never silently.
