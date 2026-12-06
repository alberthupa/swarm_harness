# ADR 0002: Python Packaging, Pinned Tooling, and Quality Gate

- **Status:** Accepted
- **Date:** 2026-12-06

## Context

Milestone M0 establishes the repository layout and the single `task check`
quality gate required by [project.md](../../project.md) §0 and §3. We need
reproducible Python 3.11+ packaging, cross-platform task execution (Linux,
macOS, Windows), strict static analysis, and zero-dependency domain types.

## Decision

1. **`src/` layout:** Place the installable Python package at
   `src/swarm_harness/` with `hatchling` (pinned) as the build backend, while
   preserving the exact subpackage hierarchy from
   [arch_summary.md](../../arch_summary.md) §15.1 (`core/`, `plugins/`,
   `adapters/`, `clients/`).
2. **Dependency & version pinning:** Use `uv` with exact `==` version pins in
   `pyproject.toml` and a committed `uv.lock`. Keep `core/domain` strictly on
   the Python 3.11+ standard library (zero runtime third-party dependencies).
3. **Task runner (`task`):** Use `go-task` via `Taskfile.yml` (v3). Pin
   `go-task-bin` in `pyproject.toml` dev dependencies so both bare `task check`
   (after `uv tool install go-task-bin` or native install) and
   `uv run task check` work identically locally and in CI on all OSes.
4. **Quality gate tools:** Back `task check` and `task check:fast` with `ruff`
   (format + lint), `mypy --strict`, `pytest`, `import-linter` (`.importlinter`),
   and `pre-commit` (hook runs `uv run task check:fast`).

## Consequences

- `src/` layout prevents accidental imports from the repository root during
  test execution and ensures tests exercise the installed package.
- Contributors and CI run the exact same pinned tool versions and the exact
  same `task check` command without diverging.
- Adding a runtime dependency in future milestones requires an explicit,
  justified change to `pyproject.toml` and `uv.lock`.
