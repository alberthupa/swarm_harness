# Developer Runbook

This runbook covers local setup, running the quality gate, managing progress
logs, and following the milestone git workflow defined in
[project.md](../../project.md).

## Prerequisites

- **Python 3.11+**
- **[uv](https://docs.astral.sh/uv/)** (Python package and environment manager)
- **`task` ([go-task](https://taskfile.dev/))** — either installed globally via
  `uv tool install go-task-bin` or invoked inside the project venv via
  `uv run task <name>`.

## Initial setup

```bash
# Optional: make `task` available directly on PATH
uv tool install go-task-bin

# Create .venv from uv.lock and install the pre-commit hook
task setup
```

If you prefer not to install `task` globally:

```bash
uv sync --frozen
uv run pre-commit install
uv run task check
```

## Quality gate commands

| Command | What it runs |
| --- | --- |
| `task check` | Full gate (identical to CI): `format:check` -> `lint` -> `typecheck` -> unit/module/contract tests -> `arch` -> integration tests -> event-contract schema checks. |
| `task check:fast` | Fast local gate (also run by pre-commit): `format:check` -> `lint` -> `typecheck` -> unit tests -> `arch`. |
| `task arch` | Architecture guards only: `lint-imports` (`.importlinter`) + `pytest tests/arch`. |
| `task test` | Default test suites (`unit`, `module`, `contract`, `integration`). |
| `task format` | Auto-format Python sources with `ruff format`. |
| `task package:smoke` | Build wheel into `dist/` and verify installed `swarmh`/`swarmhd` in a fresh venv. |
| `task test:e2e` | Optional tagged end-to-end tests against real harnesses (`-m e2e`). |
| `task test:bench` | Optional tagged benchmark suite (`-m bench`). |
| `task test:cross` | Optional tagged cross-platform suite (`-m cross`). |

## Running `swarmhd` and the clients

```bash
# swarmhd: SQLite store + socket + tokens under the state dir (default .swarmh, env SWARMH_STATE_DIR)
uv run python -m swarmh.core.daemon --state-dir .swarmh --session fake   # or --session hc

# CLI (auto-starts swarmhd when it is not running; --no-autostart to refuse)
uv run python -m swarmh.clients.cli --session fake new "speed up the parser"
uv run python -m swarmh.clients.cli --session fake start RUN --count 2   # objective + config + agents
uv run python -m swarmh.clients.cli web --no-open       # web cockpit URL (New run form, run tabs)
uv run python -m swarmh.clients.cli help topology.reconfigure
uv run python -m swarmh.clients.cli topology.reconfigure --run RUN --graph mesh
uv run python -m swarmh.clients.cli approvals RUN
uv run python -m swarmh.clients.cli approval.grant --run RUN --command-id CMD
uv run python -m swarmh.clients.cli approval.configure --run RUN --auto-approve-after-seconds 120
uv run python -m swarmh.clients.cli events RUN --follow
uv run python -m swarmh.clients.cli tui RUN            # cockpit (needs a terminal)
uv run python -m swarmh.clients.cli operator RUN "approve all"
uv run python -m swarmh.clients.cli pack list          # bundled + state-dir tool packs
uv run python -m swarmh.clients.cli doctor --surface codex --no-live
uv run python -m swarmh.clients.cli daemon stop

# Replay and counterfactual forks (M9, ADR 0018): read-only folds of the log, no LLM calls
uv run python -m swarmh.clients.cli replay RUN --timeline           # landmark events
uv run python -m swarmh.clients.cli replay RUN --at-seq 42          # the run as of seq 42
uv run python -m swarmh.clients.cli replay RUN --at-seq 42 --projection candidates
uv run python -m swarmh.clients.cli workspace.bundle --run RUN      # needed if the run has a git forest
uv run python -m swarmh.clients.cli fork RUN --at-seq 42 \
    --apply "decision.switch protocol=majority" --apply "interaction.switch protocol=competition"
```

In the cockpit, `[` / `]` step one event back/forward, `{` / `}` jump between landmarks
(structure, verdicts, decisions, forks, diagnostics) and `l` returns to live. While you scrub,
the panels hold the frame and the feed keeps following the run.

Installed, the same commands are `swarmh ...`, `swarmhd ...`, and `swarmh-mcp`.
- For an **LLM operator**, register `python -m swarmh.clients.operator --state-dir .swarmh` as an
  MCP stdio server: each primitive is a preview-only tool and `confirm_preview` executes.
- For **spawned participants**, `swarmhd` automatically binds `swarmh-mcp` (`python -m
  swarmh.clients.agent_tool`) via the shared `SurfaceRenderer`. See
  [docs/architecture/agent-surface.md](../architecture/agent-surface.md) and
  [docs/guides/mcp-and-tool-packs.md](../guides/mcp-and-tool-packs.md).

### Run history, RSI and benches (M10, ADR 0020)

`swarmhd` keeps a run-history ledger at `<state-dir>/ledger.db`. Each finished run is ingested and
distilled automatically. Details: [learning-and-rsi.md](../architecture/learning-and-rsi.md).

```bash
uv run python -m swarmh.clients.cli ledger status
uv run python -m swarmh.clients.cli ledger runs --category bugfix
uv run python -m swarmh.clients.cli ledger priors
uv run python -m swarmh.clients.cli ledger advise --aim "Fix the parser crash"
uv run python -m swarmh.clients.cli ledger export --out ./export --format parquet
uv run python -m swarmh.clients.cli ledger rebuild    # re-derive from the event store

# Benches need no swarmhd: every trial runs on fakes in a separate process
uv run python -m swarmh.clients.cli bench bench_policy_ab
uv run python -m swarmh.clients.cli bench bench_rsi_vs_cold --out ./bench-rsi --promote
```

Parquet export needs `pyarrow`. The dev environment includes it. A plain install needs the
`analytics` extra (`pip install swarmh[analytics]`).

After editing `primitives.yaml`, run `task primitives:gen`: it regenerates the typed domain
module, `src/swarmh/sdk/registry_surface.json`, and `docs/reference/primitives.md`. The
registry/surface parity guard fails until you do.

The web cockpit (`clients/web/static/`) has no build step. Edit the three files and reload; a
running `swarmhd` serves them from the source tree in an editable install. `tests/arch/test_web_client.py`
pins which gateway methods and primitive names `app.js` may use, and the page's CSP forbids inline
script, style and handlers. A new read-only gateway method for a client goes in
`core/daemon/serve.py` as an `ExtensionMethod` plus a `SwarmClient` method.

## Progress logging

Create a new milestone log file from [progress/TEMPLATE.md](../../progress/TEMPLATE.md):

```bash
task progress:new -- M1
```

Progress files are **append-only**; `task progress:new` refuses to overwrite an
existing file. Append entries as you complete tasks.

## Git & milestone workflow

1. Create a milestone branch from a green `main`: `git checkout -b m<NN>-<slug>`.
2. Make small [Conventional Commits](https://www.conventionalcommits.org/)
   referencing the task ID (e.g. `(M1-T2)`). The pre-commit hook runs
   `task check:fast` automatically.
3. Before closing a milestone, verify `task check` is green, update
   `progress/M<NN>.md` and `project.md` (§2 & §6), commit
   `docs(progress): close M<NN>`, tag `m<NN>-done` (annotated), merge into `main`
   with `--no-ff`, and push `main --tags`.
4. Stop for the independent checker review (`project.md` §7).
