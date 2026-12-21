# ADR 0003: Primitive Registry (`primitives.yaml`), Codegen, and Bus Write Guard

- **Status:** Accepted
- **Date:** 2026-12-06

## Context

Milestone M1 establishes the runtime spine required by
[architecture overview](../architecture/overview.md) §8, §13.1, §15, and §16.2:

1. `primitives.yaml` must be the single source of truth for all swarm primitives,
   driving schema validation, typed Python definitions, and future CLI/MCP/TUI
   surfaces.
2. `core/domain` must remain strictly on the Python 3.11+ standard library with
   zero third-party runtime dependencies.
3. State and the append-only event log must be mutable **only** through
   `CommandBus` (enforced by structure and executable architecture guards, not
   convention).

## Decision

1. **Pinned `pyyaml==6.0.4` in `core/kernel` only:**
   - Add `pyyaml==6.0.4` (already present in `uv.lock`) to `[project.dependencies]`
     in `pyproject.toml` so `core/kernel/registry.py` parses `primitives.yaml`
     safely via `yaml.safe_load`.
   - Keep `core/domain` 100% stdlib-only: `core/domain/registry.py` defines pure
     immutable dataclasses (`PrimitiveSpec`, `ParamSchema`, `PermissionRule`,
     `PrimitiveCategory`) without importing `yaml`.
   - Include `primitives.yaml` in wheel distributions via Hatch `force-include`.
2. **Deterministic Python type generation (`task primitives:gen`):**
   - `scripts/generate_primitive_types.py` generates
     `src/swarm_harness/core/domain/generated_primitives.py` (`PrimitiveName`,
     per-primitive `TypedDict` parameter schemas, `ALL_PRIMITIVE_NAMES`,
     `INTERNAL_PRIMITIVE_NAMES`, `PRIMITIVE_PARAM_TYPES`).
   - `tests/arch/test_registry_parity.py` enforces exact sync between
     `primitives.yaml` and the generated module (and provides the parity guard
     seam that M8 extends to CLI/MCP/TUI surfaces).
3. **Capability-token single-write-path enforcement:**
   - `CommandBus` mints a private `_BusWriteToken` instance and passes it to its
     owned `InMemoryEventLog` and `KernelStateStore`.
   - All public methods on `InMemoryEventLog` and `KernelStateStore` are
     read-only and return immutable views or deep copies.
   - Token-gated write methods raise `BusOnlyMutationError` on any mismatched or
     forged token, and `tests/arch/test_only_bus_mutates.py` statically scans
     `src/swarm_harness/` to verify no other module references the write token
     or private write methods.
4. **Offline-friendly `Taskfile.yml`:**
   - Non-setup tasks run `uv run --no-sync ...` after `task setup` (`uv sync --frozen`)
     so `task check` runs reliably in offline or cache-isolated environments.

## Consequences

- `pyyaml==6.0.4` is the sole pinned runtime dependency of `swarm-harness`.
- Editing `primitives.yaml` without running `task primitives:gen` immediately
  fails `task arch` and CI.
- Any attempt to bypass `CommandBus` fails both at runtime (`BusOnlyMutationError`)
  and at build/CI time (`tests/arch/test_only_bus_mutates.py`).
