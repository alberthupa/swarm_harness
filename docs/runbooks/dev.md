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
| `task test:e2e` | Optional tagged end-to-end tests against real harnesses (`-m e2e`). |
| `task test:bench` | Optional tagged benchmark suite (`-m bench`). |
| `task test:cross` | Optional tagged cross-platform suite (`-m cross`). |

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
