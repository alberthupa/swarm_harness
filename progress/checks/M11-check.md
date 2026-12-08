# Checker verdict — M11 Web sibling, packaging, release

- Branch checked: `m11-web-release` @ `4ab7583` (not merged; no `m11-done` / `v0.1.0` tag — matches the owner instruction to stay on the feature branch and tag only after the checker).
- Diff vs `main` (`4821a02`): 37 files, ~3.4k insertions.
- `task check` (run myself, twice): **PASS** — format and lint clean, mypy clean (291 files); core `686 passed`, arch `49 passed` (17 import-linter contracts kept), integration `170 passed`, event-contract `6 passed`. The numbers match `progress/M11.md` exactly.
- `task arch` (run myself): **PASS** — 17 contracts kept, 49 arch tests passed (`test_web_client.py` 5, `test_release_metadata.py` 4 included).
- Extra adversarial runs (run myself, not trusting the committed tests):
  - Built the wheel + sdist with `uv build` and inspected contents: the wheel ships `clients/web/static/{index.html,app.js,style.css}`, `primitives.yaml`, and `licenses/{LICENSE,NOTICE}`; the sdist ships the same and drops `.mypy_cache/.pytest_cache/.ruff_cache/.import_linter_cache/old_docs`.
  - Ran `scripts/smoke_install.py` against **my own** freshly built wheel: `[smoke] OK` (installs into a fresh venv, drives the installed `swarmd` + `swarm` over socket and web, installs the SDK over the WebSocket, stops the daemon).
  - Drove a **live** `LocalSwarmd(web_port=0)` with a hand-built RFC 6455 **fragmented + masked** `session.hello`: got the correct actor reply. The codec works beyond the unit fixtures.
  - Exercised `swarm web` **autostart** with no running daemon (`--session fake`): it started swarmd with the endpoint, printed a tokened fragment URL, and `swarm daemon stop` exited cleanly. No leaked `swarmd` processes afterwards.
- Overall: **PASS-WITH-NITS — greenlit.** Every task DoD is genuinely met, and the M11 sharp question in project.md §7 holds (the web client is truly a sibling of the TUI over one API). The two owner-side DoD boxes (first Linux+macOS CI run; install docs on a second OS) are real and correctly **not** claimed done. Four non-blocking hardening nits are logged below; none breaks a stated requirement.

The sibling claim is not convention — it is proven three ways. `test_web_endpoint.py` runs the **TUI's own `Cockpit` controller unchanged over the WebSocket** (`test_cockpit_tui_controller_runs_unchanged_over_websocket`), asserts a 10-method conversation gives **identical** answers over the Unix socket and the WebSocket (`test_same_conversation_gives_same_answers_on_both_transports`), and `WebSocketTransport` reuses the exact `>I` length-prefix framing, so bodies are literally byte-identical. On the hardening side I confirmed the endpoint binds IPv4 loopback only, rejects foreign `Host` and cross-site `Origin`, serves a strict CSP, and refuses every path-traversal variant — all under live probing, not just the suite.

---

## Per-task

- **M11-T1 (loopback WebSocket server) — PASS.** `sdk/websocket.py` is a pure RFC 6455 codec (accept-key, client-masking rule, fragmentation reassembly, control-frame ≤125/final, size cap, reserved-bit rejection) with 34 unit tests including the RFC example key. `adapters/control_websocket/server.py` serves any `ControlEndpoint` at `/rpc` with a reader thread + queued writer per connection (slow browser cannot block the bus); binds `ipaddress` loopback-v4 only (constructor refuses anything else); `Host` must equal an own authority; `Origin`, when present, must be `http://{own authority}` (absent = non-browser SDK, still token-gated). `sdk/ws_transport.py` presents the socket as an ordered `ByteTransport`. Wired as a **second transport on the same `self.gateway`** in `LocalSwarmd` (`serve.py:144-152`). Verified live with a fragmented masked frame.
- **M11-T2 (HTML cockpit sibling) — PASS.** `clients/web/static/{index.html,app.js,style.css}`, no build step, served read-only with CSP/nosniff/no-store. `app.js` calls exactly 11 static `rpc.call("…")` literals (no dynamic-method bypass — the only `call(variable)` is the generic dispatcher definition), renders swarmd data via `textContent` only, moves the fragment token into `sessionStorage` and strips it from the URL/history, and reconnects with `after_seq`. Panels mirror the TUI (run header, agents, approvals, objective/budget, evaluations, feed, replay scrubber, registry-driven palette with `command.validate`). `swarm web` covers both the already-running and autostart paths; a swarmd without the endpoint is reported with a restart hint.
- **M11-T3 (packaging) — PASS (local); CI pending push.** Wheel + sdist verified by hand (above). `pyproject.toml` gains metadata, classifiers, URLs, the `analytics` extra (exists), and the sdist excludes caches. `task package` / `task package:smoke` exist; the `hc` prerequisite is in `docs/runbooks/install.md`. CI matrix is `{ubuntu,macos} × {3.11,3.12}` for `task check` plus a `package:smoke` job on both OSes — real YAML, **not yet run on GitHub** (branch not pushed), which the progress file states honestly.
- **M11-T4 (license, credentials, hub stub) — PASS.** Apache-2.0 `LICENSE` + new `NOTICE`, both in `license-files` and shipped. `docs/runbooks/credentials.md` present. `site/` is script/form/input-free and carries a CSP (guarded by `test_hub_site_is_static_and_collects_nothing`).
- **M11-T5 (release) — PARTIAL, correctly left open.** `CHANGELOG.md`, `docs/releases/v0.1.0.md`, and a valid `.github/workflows/release.yml` (tag↔version↔notes check, `task check` + smoke on both OSes, `attest-build-provenance`, `gh release create`) are prepared. The tag itself is the owner's, and `project.md` / `progress/M11.md` leave T5 **unchecked**. Not a finding — it is the stated split.

---

## Architecture audit

- **One gateway, two transports.** The web server takes the existing `ControlEndpoint`; no method, authority rule or stream semantic can drift. New import-linter contract `composition-root-reads-client-assets-only` prevents `core.daemon` from importing `swarm_harness.clients` — verified the daemon only reads the SPA as a `Path` via `importlib.resources` (`web_static_dir`).
- **Adapter leaf.** `control_websocket` joined the concrete-adapters independence contract.
- **Process spawning.** `webbrowser` was added to the AST guard `test_only_adapters_import_subprocess_pty_or_fcntl`, allowed only in `clients/launcher.py`.
- **No authority in the page.** `tests/arch/test_web_client.py` proves every method `app.js` calls is dispatched by the gateway *and* used by the SDK (with a negative test that a rogue method is caught), that the page names only the same shortcuts the CLI/TUI name, that the static dir holds only static assets, and that there is no inline script/handler/style and no `innerHTML`/`eval`/`Function` sink. The page never sends an `actor`.
- **Browser hardening.** Loopback-v4 bind, `Host`/`Origin` checks, strict CSP with `frame-ancestors 'none'`, referenced only by own authorities.

## Test-quality audit

- Codec tests are pure and I/O-free (34). Integration uses a real `LocalSwarmd` on `--session fake`; no live models.
- The sibling tests are not mirrors of the implementation: one compares two independent transports' replies; another runs the real TUI controller over the WebSocket; the reconnect test drops the browser, commits events while away, and asserts exact `after_seq` resumption.
- Security negatives (cross-site `Origin`, foreign `Host`, malformed upgrade, 8 traversal paths, non-loopback bind) are explicit `@pytest.mark.integration` tests against a live server.

## Logging & git audit

- Two scoped commits (`8d3badb` T1+T2, `4ab7583` T3–T5), conventional messages with task ids.
- ADR 0021 recorded (one gateway/two transports, browser hardening, token delivery, static cockpit, packaging, release). `docs/architecture/control-api.md` and `module-map.md` updated; install/credentials runbooks added; README Windows claim corrected to WSL-only.
- `progress/M11.md` is complete and honest: T5 marked prepared-not-done; cross-platform CI and second-OS install marked pending, not green.
- **`m11-done` / `v0.1.0` tags do not exist and nothing is merged to `main`** — consistent with the owner policy (tagging after the checker, on the owner's push/merge). Open DoD boxes in `project.md:804-807` are accurate.

---

## Blocking findings

None. The §7 sharp points hold under adversarial probing:

- "Is the web client truly a sibling (same messages)?" — Yes: identical bodies across transports, the TUI's own controller running over the WebSocket, and a page-method guard against any private back door.
- "Do the install docs work on the stated OSes?" — Linux verified locally (build + smoke + autostart). macOS is **not** verified from here; it is correctly deferred to the first CI `package` job, not claimed.

## Non-blocking nits

### N1 — `_write_loop` leaves a half-dead connection on send error
`_WebSocketWorker._write_loop` (`adapters/control_websocket/server.py:133-137`) on `OSError` calls `self._conn.close()` and returns, but never sets `self._stopped` nor closes the socket. The reader will eventually see EOF and run `stop()`, so it self-heals, but until then the socket lingers. Suggested: set `_stopped` and `shutdown`/`close` the socket here too (or route through `stop()`).

### N2 — `web_static_dir()` assumes a directory install
`web_static_dir()` (`core/daemon/serve.py`) uses `Path(str(resources.files(...))).resolve()` and the server then does `is_relative_to`/`is_file`. This is correct for a wheel installed as a directory (the normal case) but would break under a zipped import path. Fine for v0.x; worth a one-line note in the install runbook or a fallback via `as_file`.

### N3 — `gateway_methods()` parses the gateway by source slicing
`tests/arch/test_web_client.py` derives the gateway's method set by splitting the source on `def _call_locked` / `def _extension`. A refactor that renames/moves those markers would silently shrink the set. It fails **safe** (a false failure, never a bypass), but a more robust extraction (AST walk for the dispatch dispatch) would age better.

### N4 — absent `Origin` is trusted
`_origin_allowed` treats a missing `Origin` as a non-browser SDK client. Browsers always send `Origin`, the token still gates, and a local native process already has full access, so this is the intended design — noted only so the trust boundary is explicit in ADR 0021.

---

## Recommendation to owner

Greenlight: **PASS-WITH-NITS**, accept the four nits as small follow-ups (they are hardening, not DoD misses), push `m11-web-release`, confirm the `ubuntu` and `macos` `task check` + `package:smoke` jobs are green, then merge (`--no-ff`), tag `m11-done` and `v0.1.0`, and push `--tags` so the release workflow publishes the attested artifacts. The web client genuinely cannot do anything the TUI cannot, and the cross-platform packaging is real — the only things outstanding require the owner's push.