"""Approval gates end to end on the kernel (M8-T5, ADR 0016).

Covers grant / deny / supervised auto-approve timeout / veto, per-run actor permission
overrides, operator delegation, and crash resume of a granted-but-unexecuted approval.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import (
    ApprovalGate,
    CommandBus,
    KernelScheduler,
    ManualClock,
    approval_timer_id,
    fold_events,
)

RUN = RunId("run_m8_approvals")
USER = Actor(kind=ActorKind.USER, id="albert")
OPERATOR = Actor(kind=ActorKind.OPERATOR, id="operator")
AGENT = Actor(kind=ActorKind.SWARM_AGENT, id="bo")
POLICY = Actor(kind=ActorKind.POLICY, id="rules")


class _Harness:
    def __init__(self, *, storage: InMemoryStorageAdapter | None = None) -> None:
        self.clock = ManualClock()
        self.bus = CommandBus(clock=self.clock, storage=storage)
        self.scheduler = KernelScheduler(self.bus, auto_phase_transitions=False)
        self.gate = ApprovalGate(self.bus, self.scheduler)
        self._n = 0

    def send(
        self,
        actor: Actor,
        primitive: str,
        params: dict[str, Any] | None = None,
        *,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self._n += 1
        return self.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_t{self._n:03d}"),
                command_id=CommandId(f"cmd_t{self._n:03d}"),
                run_id=RUN,
                actor=actor,
                mode=mode,
                primitive=primitive,
                params=params or {},
            )
        )

    def events(self) -> tuple[Event, ...]:
        return self.bus.event_log.events(RUN)

    def types(self) -> list[str]:
        return [e.type for e in self.events()]

    def run_state(self) -> Any:
        return self.bus.state_store.projections(RUN).run_state

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.scheduler.tick()

    def close(self) -> None:
        self.gate.close()
        self.scheduler.close()


@pytest.fixture
def h() -> Iterator[_Harness]:
    harness = _Harness()
    harness.send(USER, "run.create", {"aim": "approval gates", "approval_mode": "supervised"})
    yield harness
    harness.close()


def _propose_topology(h: _Harness, actor: Actor = AGENT) -> CommandReply:
    reply = h.send(actor, "topology.reconfigure", {"graph": "mesh"})
    assert reply.status is CommandStatus.PENDING_APPROVAL
    assert str(reply.command_id) in h.run_state().pending_approvals
    return reply


@pytest.mark.module
def test_grant_executes_the_pending_command_as_its_proposer(h: _Harness) -> None:
    pending = _propose_topology(h)

    grant = h.send(USER, "approval.grant", {"command_id": str(pending.command_id)})

    assert grant.status is CommandStatus.ACCEPTED
    assert h.types()[-3:] == ["approval.granted", "topology.reconfigured", "approval.executed"]
    applied = h.events()[-2]
    assert applied.actor == AGENT  # executed as the proposer, not the approver
    assert applied.cause == grant.event_ids[0]  # caused by the grant
    executed = h.events()[-1].payload
    assert executed["command_id"] == str(pending.command_id)
    assert executed["executed_command_id"] == f"{pending.command_id}:approved"
    assert executed["status"] == "accepted"
    assert h.bus.state_store.projections(RUN).topology.graph == "mesh"
    assert h.run_state().pending_approvals == {}
    assert h.run_state().approved_approvals == {}


@pytest.mark.module
def test_operator_may_grant_but_a_swarm_agent_may_not(h: _Harness) -> None:
    pending = _propose_topology(h)

    self_grant = h.send(AGENT, "approval.grant", {"command_id": str(pending.command_id)})
    assert self_grant.status is CommandStatus.REJECTED
    assert self_grant.error_code == "actor_not_permitted"
    assert str(pending.command_id) in h.run_state().pending_approvals

    grant = h.send(OPERATOR, "approval.grant", {"command_id": str(pending.command_id)})
    assert grant.status is CommandStatus.ACCEPTED
    assert h.types()[-1] == "approval.executed"


@pytest.mark.module
def test_deny_cancels_and_a_later_grant_is_rejected(h: _Harness) -> None:
    pending = _propose_topology(h)

    deny = h.send(USER, "approval.deny", {"command_id": str(pending.command_id), "reason": "no"})
    assert deny.status is CommandStatus.ACCEPTED
    assert h.types()[-1] == "approval.denied"

    late = h.send(USER, "approval.grant", {"command_id": str(pending.command_id)})
    assert late.status is CommandStatus.REJECTED
    assert late.error_code == "approval_not_pending"
    assert "topology.reconfigured" not in h.types()


@pytest.mark.module
def test_grant_of_an_unknown_command_is_rejected_and_logged(h: _Harness) -> None:
    reply = h.send(USER, "approval.grant", {"command_id": "cmd_nope"})
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "approval_not_pending"
    assert h.types()[-1] == "primitive.rejected"


@pytest.mark.module
def test_supervised_timeout_auto_approves(h: _Harness) -> None:
    configured = h.send(USER, "approval.configure", {"auto_approve_after_seconds": 30})
    assert configured.status is CommandStatus.ACCEPTED
    pending = _propose_topology(h)
    timer = approval_timer_id(str(pending.command_id))
    assert [t.timer_id for t in h.scheduler.active_timers(RUN)] == [timer]

    h.advance(29)
    assert str(pending.command_id) in h.run_state().pending_approvals

    h.advance(1)
    granted = next(e for e in h.events() if e.type == "approval.granted")
    assert granted.actor == Actor(kind=ActorKind.SERVICE, id="approval_gate")
    assert granted.payload["auto"] is True
    assert h.types()[-2:] == ["topology.reconfigured", "approval.executed"]
    assert h.events()[-1].payload["auto"] is True
    assert h.run_state().pending_approvals == {}


@pytest.mark.module
def test_user_veto_before_the_timeout_wins(h: _Harness) -> None:
    h.send(USER, "approval.configure", {"auto_approve_after_seconds": 30})
    pending = _propose_topology(h)

    h.advance(10)
    h.send(USER, "approval.deny", {"command_id": str(pending.command_id), "reason": "veto"})
    assert h.scheduler.active_timers(RUN) == ()

    h.advance(60)
    assert "approval.granted" not in h.types()
    assert "topology.reconfigured" not in h.types()


@pytest.mark.module
def test_a_lock_set_after_the_proposal_vetoes_the_approved_execution(h: _Harness) -> None:
    pending = _propose_topology(h)
    h.send(USER, "lock.set", {"dimension": "topology"})

    h.send(USER, "approval.grant", {"command_id": str(pending.command_id)})

    assert h.types()[-3:] == ["approval.granted", "primitive.rejected", "approval.executed"]
    assert h.events()[-2].payload["error_code"] == "dimension_locked"
    assert h.events()[-1].payload["status"] == "rejected"
    assert h.bus.state_store.projections(RUN).topology.graph != "mesh"
    assert h.run_state().approved_approvals == {}


@pytest.mark.module
def test_timeout_does_not_apply_outside_supervised_mode(h: _Harness) -> None:
    h.send(
        USER,
        "approval.configure",
        {"approval_mode": "manual", "auto_approve_after_seconds": 5},
    )
    reply = h.send(POLICY, "topology.reconfigure", {"graph": "mesh"}, mode=PrimitiveMode.PROPOSAL)
    assert reply.status is CommandStatus.PENDING_APPROVAL
    assert h.scheduler.active_timers(RUN) == ()

    h.advance(60)
    assert "approval.granted" not in h.types()
    # The user still has the last word in manual mode.
    h.send(USER, "approval.grant", {"command_id": str(reply.command_id)})
    assert h.types()[-1] == "approval.executed"


@pytest.mark.module
def test_switching_to_supervised_arms_timers_for_already_pending_commands(h: _Harness) -> None:
    pending = _propose_topology(h)
    assert h.scheduler.active_timers(RUN) == ()

    h.advance(100)
    h.send(USER, "approval.configure", {"auto_approve_after_seconds": 30})
    # Pending for 100s already: the timer fires on the next tick.
    h.advance(0)
    assert h.types()[-1] == "approval.executed"
    assert h.events()[-1].payload["command_id"] == str(pending.command_id)


@pytest.mark.module
def test_per_run_override_tightens_evaluation_request(h: _Harness) -> None:
    params = {"category": "artifact"}
    assert h.send(AGENT, "evaluation.request", params).status is not CommandStatus.PENDING_APPROVAL

    h.send(
        USER,
        "approval.configure",
        {
            "permission_overrides": [
                {"actor_kind": "swarm_agent", "primitive": "evaluation.request", "rule": "by_mode"},
                {"actor_kind": "swarm_agent", "primitive": "decision.request", "rule": "by_mode"},
            ]
        },
    )
    assert h.run_state().permission_overrides == {
        "swarm_agent:decision.request": "by_mode",
        "swarm_agent:evaluation.request": "by_mode",
    }
    assert h.send(AGENT, "evaluation.request", params).status is CommandStatus.PENDING_APPROVAL
    # Users are never subject to per-run overrides.
    assert h.send(USER, "evaluation.request", params).status is not CommandStatus.PENDING_APPROVAL


@pytest.mark.module
@pytest.mark.parametrize(
    "override",
    [
        {"actor_kind": "user", "primitive": "run.terminate", "rule": "deny"},
        {"actor_kind": "service", "primitive": "run.terminate", "rule": "allow"},
        {"actor_kind": "swarm_agent", "primitive": "deadline.reached", "rule": "allow"},
        {"actor_kind": "swarm_agent", "primitive": "no.such", "rule": "allow"},
        {"actor_kind": "swarm_agent", "primitive": "run.terminate", "rule": "maybe"},
    ],
)
def test_invalid_overrides_are_rejected(h: _Harness, override: dict[str, str]) -> None:
    reply = h.send(USER, "approval.configure", {"permission_overrides": [override]})
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "invalid_params"
    assert h.run_state().permission_overrides == {}


@pytest.mark.module
def test_operator_delegation_is_user_controlled(h: _Harness) -> None:
    attempt = h.send(OPERATOR, "approval.configure", {"operator_denied_primitives": []})
    assert attempt.status is CommandStatus.REJECTED
    assert attempt.error_code == "actor_not_permitted"

    h.send(USER, "approval.configure", {"operator_denied_primitives": ["run.terminate"]})
    denied = h.send(OPERATOR, "run.terminate", {"outcome": "aborted"})
    assert denied.status is CommandStatus.REJECTED
    assert denied.error_code == "operator_not_delegated"


@pytest.mark.module
def test_approval_state_replays_from_the_log(h: _Harness) -> None:
    h.send(USER, "approval.configure", {"auto_approve_after_seconds": 30})
    first = _propose_topology(h)
    _propose_topology(h)
    h.send(USER, "approval.grant", {"command_id": str(first.command_id)})

    replayed = fold_events(RUN, h.events()).run_state
    live = h.run_state()
    assert replayed.to_dict() == live.to_dict()
    assert len(live.pending_approvals) == 1
    assert live.auto_approve_after_seconds == 30.0


@pytest.mark.module
def test_a_grant_lost_to_a_crash_is_executed_once_on_resume() -> None:
    storage = InMemoryStorageAdapter()
    before = _Harness(storage=storage)
    before.send(USER, "run.create", {"aim": "crash", "approval_mode": "supervised"})
    pending = _propose_topology(before)
    # Crash right after the grant commits, before the approved command runs.
    before.bus.execute_approved = lambda *a, **k: None  # type: ignore[method-assign]
    before.send(USER, "approval.grant", {"command_id": str(pending.command_id)})
    assert "topology.reconfigured" not in before.types()
    before.close()

    after = _Harness(storage=storage)
    assert str(pending.command_id) in after.run_state().approved_approvals
    _, executed = after.gate.resume(RUN)
    assert executed == [str(pending.command_id)]
    assert after.types()[-2:] == ["topology.reconfigured", "approval.executed"]

    # Resuming again (another restart) never executes it twice.
    assert after.gate.resume(RUN) == ([], [])
    assert after.types().count("topology.reconfigured") == 1
    after.close()


@pytest.mark.module
def test_auto_approve_timer_is_rearmed_after_restart_for_the_remaining_time() -> None:
    storage = InMemoryStorageAdapter()
    before = _Harness(storage=storage)
    before.send(USER, "run.create", {"aim": "crash", "approval_mode": "supervised"})
    before.send(USER, "approval.configure", {"auto_approve_after_seconds": 30})
    _propose_topology(before)
    before.close()

    after = _Harness(storage=storage)
    after.clock.set(now=before.clock.now(), monotonic=0.0)
    after.clock.advance(20)  # 20s passed while the daemon was down
    timers, _ = after.gate.resume(RUN)
    assert len(timers) == 1
    assert after.scheduler.seconds_until_next_timer() == pytest.approx(10.0)
    after.advance(10)
    assert after.types()[-1] == "approval.executed"
    after.close()
