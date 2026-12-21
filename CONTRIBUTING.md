# Contributing to Swarm Harness

Thank you for your interest in contributing to Swarm Harness (`swarmh`)!

## Prerequisites

- **Python 3.11+**
- **[uv](https://docs.astral.sh/uv/)** (package and virtual environment manager)
- **`task` ([go-task](https://taskfile.dev/))** — either installed globally (`uv tool install go-task-bin`) or invoked via `uv run task <name>`

## Quick Dev Setup

```bash
git clone https://github.com/alberthupa/swarm_harness.git
cd swarm_harness
uv sync --frozen
uv run pre-commit install
uv run task check
```

See [docs/runbooks/dev.md](docs/runbooks/dev.md) for the full developer runbook, CLI invocation examples, and debugging tips.

## Quality Gate

Every pull request must pass the full local and CI gate:

```bash
task check
```

This runs:
- `ruff format --check` and `ruff check`
- `mypy` (strict mode across `src`, `tests`, and `scripts`)
- `lint-imports` (`.importlinter` hexagonal architecture contracts) and `pytest tests/arch`
- Unit, module, contract, integration, and event-contract schema tests

For fast iteration while developing:

```bash
task check:fast
```

## Architecture Boundaries

Swarm Harness enforces strict hexagonal boundaries via `.importlinter` and `tests/arch/`:

- `core/domain/` has zero internal or third-party tech dependencies.
- All state mutations flow through `CommandBus` (`src/swarmh/core/kernel/bus.py`) and are recorded as immutable events.
- Dimension plugins (`src/swarmh/plugins/`) are pure and side-effect-free.
- Clients (`src/swarmh/clients/`) communicate exclusively over the control wire protocol (`SwarmClient` / loopback WebSocket) and never open storage or spawn harnesses directly.
- The standalone deterministic verifier (`src/swarmh/verifier/`) is pure and I/O-free.

See [docs/architecture/module-map.md](docs/architecture/module-map.md) and [docs/architecture/overview.md](docs/architecture/overview.md) for details.

## Modifying Primitives

If you change `primitives.yaml`, regenerate the typed domain module, SDK surface, and primitive reference before committing:

```bash
task primitives:gen
```

The registry parity guard (`tests/arch/test_registry_parity.py`) verifies that generated files stay in sync.

## Local Wheel Rebuild (for External Runs)

When testing local changes against another repository, install a rebuilt wheel (or editable install for non-sandboxed runs) and restart `swarmhd`:

```bash
rm -rf dist && uv build --out-dir dist
uv tool install --force dist/swarmh-*.whl

cd /path/to/your-project
swarmh daemon stop
swarmh daemon start --web-port 0
swarmh web
```

> Note: Building and installing a wheel (instead of `--editable`) ensures sandboxed agents such as `agy` or `codex` do not fail trying to import source paths outside the run's working directory.

## Pull Requests

- Use small, focused commits following [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`).
- Include unit/contract/integration tests covering your changes.
- Record significant architectural decisions as a new ADR in `docs/adr/`.
- Ensure `task check` is green before requesting review.
