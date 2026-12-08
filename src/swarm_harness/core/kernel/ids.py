"""Recovery-epoch-aware internal command ids (M6-T5, ADR 0013).

Services number their internal commands per run from in-memory counters. After a daemon restart
those counters start again at zero, so a plain `{run}_{prefix}_{seq}` id would collide with a
stored command outcome and the bus would replay the old reply instead of executing. Folding the
run's recovery count (`run_state.recoveries`, bumped by `run.recovered`) into the id keeps ids
unique across restarts while leaving fresh-run ids unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from swarm_harness.core.domain import CommandId, EnvelopeId, RunId

if TYPE_CHECKING:
    from swarm_harness.core.kernel.bus import CommandBus


def internal_command_ids(
    bus: CommandBus, run_id: RunId, prefix: str, seq: int
) -> tuple[EnvelopeId, CommandId]:
    epoch = bus.state_store.projections(run_id).run_state.recoveries
    token = (
        f"{run_id}_{prefix}_{seq:06d}" if epoch == 0 else f"{run_id}_r{epoch}_{prefix}_{seq:06d}"
    )
    return EnvelopeId(f"env_{token}"), CommandId(f"cmd_{token}")


def approved_command_ids(envelope_id: str, command_id: str) -> tuple[EnvelopeId, CommandId]:
    """Ids of the execution of an approved pending command (M8-T5, ADR 0016).

    Derived from the original ids, not from a counter: one pending command is executed at most
    once, so a resumed execution after a crash maps to the same id and storage refuses a double.
    """
    return EnvelopeId(f"{envelope_id}:approved"), CommandId(f"{command_id}:approved")


def fork_command_ids(run_id: RunId, purpose: str, key: str) -> tuple[EnvelopeId, CommandId]:
    """Ids of a fork-service command keyed on the fork itself (M9-T5, ADR 0018).

    Like `approved_command_ids`, these are derived from a unique fact (the child run and the
    position of the applied primitive, or the sub-run being reported), not from a counter, so
    a fork finished again after a crash maps to the same ids and nothing is applied twice.
    """
    token = f"{run_id}_{purpose}_{key}"
    return EnvelopeId(f"env_{token}"), CommandId(f"cmd_{token}")


__all__ = ["approved_command_ids", "fork_command_ids", "internal_command_ids"]
