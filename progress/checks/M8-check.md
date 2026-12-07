# Checker verdict — M8 Cockpit TUI, operator agent, client protocol

- Branch checked: `m08-cockpit-operator-client` @ `1395419` (not merged; no `m8-done` tag — matches the owner instruction to stay on the feature branch).
- Diff vs `main`: 68 files, ~10.2k insertions.
- `task check`: **PASS** (run myself: core `473 passed`, arch `37 passed`, integration `109 passed`, event-contract `4 passed`; generation is byte-deterministic, no stray diff after `task primitives:gen`).
- `task arch`: **PASS** (and I verified it actually bites — see probes).
- Overall: **FAIL** — one reproducible defect in a shipped path (not covered by the tests) plus one real-product-path gap; everything else is genuinely well built.

This is a stronger milestone than its origin might suggest. The core claims hold up under adversarial probing: the bus stays the only write path, the actor is truly token-bound (spoofing the envelope `actor` is overwritten), reconnecting streams are gap-free under nested dispatch, and the parity guard genuinely fails the build when a primitive is added without regenerating surfaces. But it is **not** done: `swarm daemon stop` is flaky/broken against a real daemon, and the actual cockpit entrypoint cannot reconnect.

---

## Blocking findings

### B1 — `swarm daemon stop` races its own reply and usually exits 2 (`core/daemon/serve.py:122-130`, `core/api/gateway.py:383-389`)

Reproduced 3/3 (then 2/3) against a real detached daemon:

```text
$ swarm ... daemon status            # running
$ swarm ... daemon stop
swarm: connection closed by swarmd    # EXIT=2  (expected: "swarmd stopping", exit 0)
```

Cause: `ControlGateway._shutdown` calls `self._on_shutdown()` (→ `LocalSwarmd.stop()` sets `_stop`) and only then returns `{"stopping": True}` to be written to the connection's outbox. The daemon's `run_until_stopped()` wakes on `_stop`, returns, and `main()`'s `finally: swarmd.close()` closes the socket (and the per-connection writer) in the window before the reply frame is flushed, so `command.submit`... `daemon.shutdown` raises `ConnectionClosedError` client-side. The reply is delivered only if the writer thread happens to win the race.

Why the tests miss it: `test_daemon_stop_is_user_only` (`tests/integration/test_cli.py:135`) runs against a `LocalSwarmd` whose `run_until_stopped()` is never running, so `close()` is only called by the fixture *after* `main()` returned and the reply already arrived. The in-process path returns `{'stopping': True}` correctly; only the real daemon loop triggers the race.

Impact: the daemon *does* stop, but the user sees an error and a non-zero exit — a wrong, flaky UX on the single command that stops the server. Fix direction (do not implement as checker): return the reply *before* triggering shutdown (e.g. defer `on_shutdown` to a post-reply action like the subscription `after()` hook, or have `close()` drain the outbox first), and add an integration test that runs `run_until_stopped()` in a thread and asserts `daemon stop` exits 0 with `{"stopping": true}` observed.

---

## Non-blocking findings (real gaps behind the checklist)

### N1 — The cockpit entrypoint cannot reconnect; the tested reconnect path is dead code in the product (`clients/tui/app.py:146-150`, `run_cockpit`)

`Cockpit` has a full reconnect/recover implementation (`app.py:92-106`) and `test_reconnect_replays_missed_events_and_rebuilds_from_a_snapshot` exercises it — but the test injects `reconnect=lambda: _connect(...)`. The shipped `run_cockpit(client, run_id)` constructs `Cockpit(client, run_id)` with **no** `reconnect`, and the CLI calls exactly that (`clients/cli/main.py:276`). So in the real TUI a dropped link prints "disconnected" and never recovers. This contradicts arch §14 ("recovers from a snapshot on reconnect") as shipped, though the controller logic exists and is correct. The run itself is safe in swarmd regardless. Suggested: `run_cockpit` should build a reconnect closure from `--state-dir`/token and re-create the client.

### N2 — `daemon stop`'s reply-loss also manifests as a slightly misleading CLI contract

Tied to B1, but note the exit-code table in the CLI docstring says 0 = ok / 2 = usage-or-connection error; users will read B1's exit 2 as "stop failed" when it succeeded.

---

## Per-task audit

- **M8-T1 — Local-socket JSON-RPC gateway: PASS.** `ControlGateway` serves `command.submit/validate`, `runs.list`/`run.snapshot`/`events.read`, `events.subscribe/unsubscribe`, MCP trio, `daemon.shutdown`. Actor is bound from a token (`session.hello` binds; `_bound_envelope` strips any client `actor`); I verified a spoofed `actor` is overwritten by swarmd. Reconnect test streams missed events then live with no duplicates, and I independently confirmed gap-free, strict-`seq`, log-matching delivery even through the nested dispatch a grant triggers (pending→granted→reconfigured→executed, seqs 2-5 contiguous). Socket/token-file/shutil handling correctly lives in `adapters/control_socket` behind `ControlEndpoint`; transport is a real adapter. DoD met.
- **M8-T2 — Registry-driven CLI: PASS.** Parser, help, palette, MCP tools and docs are generated from `sdk/registry_surface.json` at runtime; `task primitives:gen` is byte-deterministic. The parity guard is real: appending `custom.unwired` to `primitives.yaml` fails both the sync test and `test_every_registry_primitive_is_on_every_client_surface` (reverted cleanly). `test_clients_hard_code_no_primitive_list` is a coarse AST guard (catches literal lists of ≥3 primitive names) but adequate. DoD met.
- **M8-T3 — Cockpit TUI: PASS (core), with N1.** Pure `render` with a golden frame, exact-size rendering at 10x3..160x50, palette parsed from the registry, view-model folds only *marks* panels stale and refetches one snapshot per frame (burst test asserts `calls == ["run.snapshot"]`). Panels come from daemon snapshots; deleting the client loses nothing (`fresh.vm.projections == cockpit.vm.projections`). "No authoritative state in the client" holds. The curses loop is `# pragma: no cover` and only smoke-run by hand — acceptable per the milestone's stated limit, but N1 means the shipped loop is less capable than the tested controller.
- **M8-T4 — Operator agent: PASS.** No privileged path proven: operator uses the operator token; preview via `command.validate` (no state change), execute via `command.submit` as `operator`. Preview re-execution is an idempotent replay (`replayed=True`), invalid calls are never sent, `run.terminate` denial via `approval.configure` is enforced by the bus, and the operator's attempt to widen its own rights (`approval.configure`) is rejected `actor_not_permitted`. The 17-phrase corpus validates against the registry. MCP stdio server lists live-registry tools, preview-only, `confirm_preview` executes; `tools/list`/`tools/call` require auth (verified unauth call rejected). DoD met.
- **M8-T5 — Approval gates (ADR 0016): PASS.** This is the most substantive part and it is correct. `approval.grant`/`.deny` act only on a pending command; a grant executes it as its original proposer, re-authorized with `approved=True` so rights/operator-delegation/locks-set-after-proposal/budget are rechecked (a lock set before grant vetoes execution, recorded as rejected + `approval.executed{status:rejected}`). At-most-once via deterministic `<command_id>:approved` executed id and `approval.executed` in the same atomic commit; crash-resume executes once (`gate.resume` returns `([], [])` on the second call). Supervised auto-approve via internal `approval.expire` (service principal `approval_gate`, `internal_only`), armed from the pending timestamp, cancels on grant/deny, re-arms on reconfigure and restart with remaining time; manual mode never auto-approves. `approval.configure` is user-only in `primitives.yaml` and rejects user/service/unknown/`maybe` targets. The bus now notifies subscribers for rejected/pending commits (needed by timers and live streams) — I confirmed those events stream live. DoD met.

## Architecture audit

- Import direction intact: SDK imports nothing internal (new contract); clients/SDK import no `sqlite3`/`yaml`; `adapters.control_socket` added to the adapter-leaves contract; state only mutates via the bus (event log gated on the bus write token; gateway has no write path of its own — `command.submit` is the only mutator).
- The one guard change is honest and documented: the subprocess/pty/fcntl guard now allows exactly `clients/launcher.py` (ADR 0017 §9), consistent with arch §14 (CLI auto-starts swarmd; cockpit `hc attach`). No other non-adapter module spawns.
- Event contract: `primitive.pending_approval` gains optional `mode`; new `approval.granted/denied/executed/configured` are additive with `schema_version: 1`; golden extended, v1 stays compatible. `RunStateProjection` new fields read with defaults from older projections. Verified fold/replay equivalence (`test_approval_state_replays_from_the_log`).
- Registry/surface parity across SDK, CLI, help, reference doc, MCP, palette — enforced and bite-tested.
- **Minor:** `clients/operator/translator.py` imports `parse_palette` from `clients/tui/palette` (cross-client import). No guard forbids intra-client imports and the milestone doesn't require isolation, so this is a nit: the palette parser is a shared utility living under `tui/`.

## Test-quality audit

- Unit tests are I/O-free; integration tests run against real `LocalSwarmd` + real Unix-socket `SwarmClient` (not mocks). Spoofing, restart durability, checkpoint/paging, unsubscribe, nested-dispatch streaming and crash-resume are all directly asserted.
- Live-model-free; `session="fake"` throughout. Daemon-level approval test drives the real `run_until_stopped` timer loop. No live `hc` needed for the default gate.
- Gaps: the shipped `daemon stop` path (B1) and the shipped `run_cockpit` reconnect wiring (N1) are exactly the code paths with no automated coverage — the pattern the milestone's own handoff note admits ("tested parts + manual smoke").

## Git / logging audit

- `progress/M8.md` is complete and honest (it openly lists the same limitations; I only confirmed them). ADRs 0016/0017 are thorough and match the code. `docs/architecture/control-api.md`, module-map and runbook updated and accurate; README links the doc. Real-process CLI smoke (auto-start, tokens 0600 in 0700 dir, `new`, `runs`, `operator`, `daemon stop`) works except the B1 shutdown race.
- Not merged, no `m8-done` tag — correct, per the owner's instruction to stay on the branch. This review is pre-merge; B1 should be fixed before tagging.

## Take on the known gaps (are they acceptable to ship?)

- **No Windows named-pipe transport.** Acceptable to defer, and honestly scoped in ADR 0017: the transport is an adapter behind `ControlEndpoint`, so a named-pipe adapter is additive, and arch §14 lists it as the sibling to be built later. Not a v1-loop blocker. Keep it documented as a gap; do not tag a "cross-platform" claim until it exists.
- **No per-agent token issuance → `agent_tool` is a stub.** Acceptable for M8: swarm agents reach the bus through service primitives / the execution plane, not the human control API, and `ControlGateway` already accepts an `extra_principals` map (I saw swarm-agent principals injected in tests). But note this is the *only* thing between "cockpit/operator" and "agents are clients of the same API too"; it belongs in M9/M10, explicitly tracked.
- **Rule-based in-process translator.** Fine and correct: `RuleTranslator` is deterministic for tests/demos, and the LLM path is the MCP server (model = translator, same preview/confirm gate). The design keeps the translation untrusted — preview validates against the registry and execution is the operator actor — so a weaker in-process translator is not a security compromise.
- **Curses loop not covered by automated terminal tests.** Acceptable *in principle* (terminal rendering is hard to automate), but B1/N1 show the risk of "tested controller, untested entrypoint": the untested `run_cockpit` is precisely where reconnect wasn't wired. At minimum the entrypoint should be made thin enough that its wiring (client → reconnect closure) is unit-testable.

## Recommendation to the owner

Fix **B1** (shutdown reply race) and wire **N1** (cockpit reconnect in `run_cockpit`), add regression tests that exercise `run_until_stopped()` + `daemon stop`, then re-run `task check` and re-check. Everything else — the approval semantics, the bus-only write path, token-bound actors, gap-free reconnect streaming, and the parity guard — is genuinely solid and I could not break it. Do **not** tag `m8-done` until B1 is closed.
---

# Recheck verdict — M8 (2026-12-07)

- Branch: `m08-cockpit-operator-client` @ `9924e61` (fix) + `366f587` (docs). Not merged; no `m8-done` tag (per owner).
- `task check`: **PASS** (re-run by me: format/lint/mypy green, core `473 passed`, arch `37 passed`, integration `111 passed` — up from 109, event-contract `4 passed`).
- `task arch`: **PASS**.
- Overall: **PASS** — the blocking finding B1 and the non-blocking gaps N1/N2 and the palette nit are all closed, and the fix is load-bearing.

## What the fix commit (`9924e61`) changed

- **B1 (shutdown reply race) — FIXED.** `ControlGateway` now returns `on_shutdown` as the post-reply action (`gateway.py:270`), so the `{"stopping": true}` reply is queued before the daemon is told to stop (same mechanism `events.subscribe` uses). Additionally `_ClientWorker.stop()` flushes queued frames to the writer (bounded 2 s) before closing the socket (`adapters/control_socket/server.py:64-70`), so `close()` can no longer drop a reply already in the outbox. Two guards at the two ends of the race — correct.
- **N2 — FIXED.** `swarm daemon stop` suppresses a mid-reply `ConnectionClosedError`, waits for the socket to stop accepting (10 s cap, then an explicit exit-2 error), and prints `swarmd stopped` (exit 0).
- **N1 — FIXED.** `run_cockpit(client, run_id, *, reconnect=)` builds the `Cockpit` with the reconnect factory, then calls a separate `_curses_loop(cockpit)`; `swarm tui` passes `reconnect_factory(args)` (state dir + token, never auto-starts). The shipped entrypoint now actually reconnects.
- **Nit — FIXED.** Palette parser moved to shared `clients/command_line.py`; cockpit and operator both import it there. No stale `tui.palette` references remain.

## Independent verification I ran

- **Reproduced B1 before, clean after.** The original loop that failed 2–3/5 times now returns `exit=0 / "swarmd stopped"` 5/5 against a real detached daemon, and the in-process `run_until_stopped()` + `close()` path is also clean.
- **The regression test bites.** I reverted the full fix (gateway + server + CLI `main.py`) and ran `test_daemon_start_and_stop_as_real_processes`: it fails with `assert 2 == 0` / "connection closed by swarmd". Restored the fix: passes. So the test genuinely guards the defect (a partial revert that keeps the CLI wait is *not* enough — I checked — but the faithful full revert fails).
- **New wiring test is real.** `test_swarm_tui_entrypoint_wires_reconnect` drives the shipped `swarm tui` argv through `swarm_main` with only `_curses_loop` monkeypatched; it drops the link and asserts the cockpit reconnects and replays the missed event. `ConnectionError` (raised by `reconnect_factory` on `CliError`) is an `OSError`, so `Cockpit._recover`'s `except (OSError, RpcError)` handles a failed reconnect without crashing and retries on the next poll.
- **No new defects found.** `_ClientWorker.stop()` is idempotent and does not self-join from the writer thread; `server.close()` releases `self._lock` before stopping workers (no deadlock); the flush join is bounded. All tested paths pass.

## Not re-litigated

The per-task audit above (T1–T5), the architecture/bus-only/actor-from-token/approval findings all still stand unchanged — the fix touched only the shutdown ordering, the CLI stop behavior, the cockpit entrypoint wiring, and a file move. The known gaps (no Windows transport, no agent tokens / `agent_tool` stub, rule-based in-process translator, curses loop only smoke-tested) remain accurately documented in ADR 0017 and the handoff note, and none blocks this milestone.

## Recommendation to the owner

**PASS.** B1 is fixed at both ends and guarded by a regression that fails on the pre-fix code; N1/N2 and the nit are closed. M8 can be tagged `m8-done` and merged when you're ready. Keep the four known gaps tracked for later milestones; do not make a cross-platform claim until the named-pipe transport exists.
