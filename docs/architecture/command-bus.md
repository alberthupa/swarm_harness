# Command Bus, Primitive Registry, and Event Log

This document describes how `swarm_harness.core.domain` and
`swarm_harness.core.kernel` realize the primitive contract, authority model,
command pipeline, and append-only event log from
[arch_summary.md](../../arch_summary.md) (§3.2, §8, §13.1, §16.2).

## Pipeline (`core/kernel/bus.py`)

Every state change enters `CommandBus.dispatch(raw)` and executes in strict order:

1. **Parse & validate (`core/kernel/validation.py`):**
   - Structurally parses raw mappings or `Envelope` instances into typed `Envelope`.
   - Resolves `envelope.primitive` in `PrimitiveRegistry` (loaded from
     [primitives.yaml](../../primitives.yaml)); unknown primitives raise
     `UnknownPrimitiveError`.
   - Validates `envelope.params` strictly against `PrimitiveSpec.params`
     (required fields, types with `bool` separated from `int`/`number`, enums,
     array item types, unknown fields); invalid params raise `InvalidParamsError`.
2. **Idempotency (`M1-T6`):**
   - Replaying a `command_id` or a run-scoped `(run_id, idempotency_key)` returns
     the exact recorded `CommandReply` with `replayed=True`, emitting no
     duplicate events and applying no state changes.
3. **Conditional apply (`expected_revision`, `M1-T6`):**
   - Compares `envelope.expected_revision` against current run revisions.
   - Mismatches are rejected with `error_code="stale_revision"` and audited via a
     `primitive.rejected` event.
4. **Authority guard (`core/kernel/authority.py`, `M1-T3` & `M1-T7`):**
   - Evaluates against an immutable `AuthorityStateView` and optional `BudgetHook`:
     1. Internal-only primitives (`observe_session`, `agent.heartbeat`,
        `agent.health.changed`, `agent.usage`, `health.checked`, `run.recovered`,
        `run.abandon`, `limit.detected`, `tree.recorded`, `evaluation.completed`,
        `subrun.report`, `approval.expire`, `deadline.reached`) require `ActorKind.SERVICE`
        **and** the corresponding bound service principal declared in
        `primitives.yaml` (`allowed_service_principals`); all non-service
        actors are rejected with `internal_principal_required`, and unrelated
        service principals are rejected fail-closed with
        `service_principal_not_allowed`.
     2. Service principals cannot invoke non-internal primitives.
     3. Operator delegation denylist (`operator_denied_primitives`).
     4. User dimension locks (`locks`), enforced for all non-user actors.
     5. Budget hook (enforced for all actors; `user` may always call `budget.set`,
        `budget.show`, `run.status`, `run.terminate`).
     6. Actor-class rights (`default_permissions` / per-run overrides) + run
        `ApprovalMode` (`autonomous`, `supervised`, `manual`).
   - Returns `ALLOW`, `PENDING` (`primitive.pending_approval`), or `DENY`
     (`primitive.rejected`).
5. **Apply & atomic commit:**
   - Executes the registered typed `CommandHandler` (built-in handlers for core
     M1 primitives and internal signals, plus plane handlers registered via
     `register_handler`).
   - State-changing primitives with no registered typed handler are never
     silently accepted: they are rejected with `error_code="handler_not_implemented"`
     and audited via a `primitive.rejected` event. Read-only queries return a
     snapshot result with zero emitted events.
   - Appends emitted events to `InMemoryEventLog` with per-run monotonic `seq`
     and full provenance (`actor`, `cause`, `run_id`, `phase_id`, `timestamp`,
     `schema_version`), then folds each event into `KernelStateStore`.

## Single-write-path enforcement

- `InMemoryEventLog` and `KernelStateStore` require `CommandBus`'s private
  `_BusWriteToken` for all writes; forged or missing tokens raise
  `BusOnlyMutationError`.
- Executable architecture guards under `tests/arch/`:
  - [test_only_bus_mutates.py](../../tests/arch/test_only_bus_mutates.py) — static
    AST scan + runtime bypass checks.
  - [test_plugin_purity.py](../../tests/arch/test_plugin_purity.py) — verifies
    `PluginContext` exposes no write handles and enforces pure `Effect` outputs.
  - [test_registry_parity.py](../../tests/arch/test_registry_parity.py) — ensures
    `primitives.yaml` and `core/domain/generated_primitives.py` stay identical.
- Event schema golden compatibility is enforced by
  [test_event_contract.py](../../tests/contract/test_event_contract.py) against
  [event_schemas_v1.json](../../tests/contract/golden/event_schemas_v1.json).
