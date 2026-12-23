"""Table-driven unit tests for AuthorityGuard across actors x modes x locks x budgets (M1-T3)."""

from __future__ import annotations

import pytest

from swarmh.core.domain import (
    Actor,
    ActorKind,
    ApprovalMode,
    AuthorityStateView,
    AuthOutcome,
    BudgetCheckResult,
    CommandId,
    Envelope,
    EnvelopeId,
    PermissionRule,
    PrimitiveMode,
    PrimitiveSpec,
    RunId,
)
from swarmh.core.kernel.authority import AuthorityGuard, InMemoryAuthorityStateView
from swarmh.core.kernel.registry import load_primitive_registry


def _make_envelope(
    *,
    actor_kind: ActorKind,
    actor_id: str = "actor_1",
    primitive: str = "topology.reconfigure",
    mode: PrimitiveMode = PrimitiveMode.COMMAND,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId("env_auth_1"),
        command_id=CommandId("cmd_auth_1"),
        run_id=RunId("run_auth_1"),
        actor=Actor(kind=actor_kind, id=actor_id),
        mode=mode,
        primitive=primitive,
        params={},
    )


class _RejectingBudgetHook:
    def __init__(self, reason: str = "Token budget exhausted") -> None:
        self._reason = reason

    def check_budget(
        self,
        envelope: Envelope,
        spec: PrimitiveSpec,
        state: AuthorityStateView,
    ) -> BudgetCheckResult:
        return BudgetCheckResult(allowed=False, reason=self._reason)


@pytest.mark.parametrize(
    ("actor_kind", "primitive", "approval_mode", "env_mode", "locks", "expected_outcome"),
    [
        # User can always perform structural changes, even when dimension is locked.
        (
            ActorKind.USER,
            "topology.reconfigure",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset({"topology"}),
            AuthOutcome.ALLOW,
        ),
        # Operator matches user by default when unlocked.
        (
            ActorKind.OPERATOR,
            "topology.reconfigure",
            ApprovalMode.SUPERVISED,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        # Operator respects user dimension locks (non-user actor).
        (
            ActorKind.OPERATOR,
            "topology.reconfigure",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset({"topology"}),
            AuthOutcome.DENY,
        ),
        # Swarm agent: shared-state & evaluation/decision/escalate allowed in all modes.
        (
            ActorKind.SWARM_AGENT,
            "blackboard.post",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        (
            ActorKind.SWARM_AGENT,
            "evaluation.request",
            ApprovalMode.SUPERVISED,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        (
            ActorKind.SWARM_AGENT,
            "decision.request",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        (
            ActorKind.SWARM_AGENT,
            "escalate",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        # Swarm agent: structural primitive across autonomous / supervised / manual.
        (
            ActorKind.SWARM_AGENT,
            "interaction.switch",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        (
            ActorKind.SWARM_AGENT,
            "interaction.switch",
            ApprovalMode.SUPERVISED,
            PrimitiveMode.PROPOSAL,
            frozenset(),
            AuthOutcome.PENDING,
        ),
        (
            ActorKind.SWARM_AGENT,
            "interaction.switch",
            ApprovalMode.MANUAL,
            PrimitiveMode.PROPOSAL,
            frozenset(),
            AuthOutcome.PENDING,
        ),
        (
            ActorKind.SWARM_AGENT,
            "interaction.switch",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.DENY,
        ),
        # Swarm agent blocked by lock even in autonomous mode.
        (
            ActorKind.SWARM_AGENT,
            "topology.reconfigure",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset({"topology"}),
            AuthOutcome.DENY,
        ),
        # Swarm agent cannot approve governance primitives.
        (
            ActorKind.SWARM_AGENT,
            "approval.grant",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.DENY,
        ),
        (
            ActorKind.SWARM_AGENT,
            "lock.set",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.DENY,
        ),
        # Policy: structural primitives follow approval mode & locks.
        (
            ActorKind.POLICY,
            "agents.expand",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.PROPOSAL,
            frozenset(),
            AuthOutcome.ALLOW,
        ),
        (
            ActorKind.POLICY,
            "agents.expand",
            ApprovalMode.SUPERVISED,
            PrimitiveMode.PROPOSAL,
            frozenset(),
            AuthOutcome.PENDING,
        ),
        (
            ActorKind.POLICY,
            "agents.expand",
            ApprovalMode.MANUAL,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.DENY,
        ),
        (
            ActorKind.POLICY,
            "objective.amend",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.PROPOSAL,
            frozenset({"objective"}),
            AuthOutcome.DENY,
        ),
        # Service principal cannot invoke non-internal primitives.
        (
            ActorKind.SERVICE,
            "topology.reconfigure",
            ApprovalMode.AUTONOMOUS,
            PrimitiveMode.COMMAND,
            frozenset(),
            AuthOutcome.DENY,
        ),
    ],
)
def test_authority_matrix(
    actor_kind: ActorKind,
    primitive: str,
    approval_mode: ApprovalMode,
    env_mode: PrimitiveMode,
    locks: frozenset[str],
    expected_outcome: AuthOutcome,
) -> None:
    registry = load_primitive_registry()
    guard = AuthorityGuard()
    spec = registry.require(primitive)
    env = _make_envelope(actor_kind=actor_kind, primitive=primitive, mode=env_mode)
    state = InMemoryAuthorityStateView(approval_mode=approval_mode, locks=locks)

    decision = guard.authorize(env, spec, state)
    assert decision.outcome is expected_outcome
    assert decision.reason != ""
    assert decision.code != ""


def test_authority_budget_hook_enforced_and_user_can_raise_budget() -> None:
    registry = load_primitive_registry()
    guard = AuthorityGuard()
    state = InMemoryAuthorityStateView(approval_mode=ApprovalMode.AUTONOMOUS)
    hook = _RejectingBudgetHook("Max USD reached")

    # Even user cannot spawn agents when budget is exhausted.
    spawn_env = _make_envelope(actor_kind=ActorKind.USER, primitive="agent.spawn")
    spawn_decision = guard.authorize(
        spawn_env, registry.require("agent.spawn"), state, budget_hook=hook
    )
    assert spawn_decision.is_denied
    assert spawn_decision.code == "budget_exceeded"

    # User CAN explicitly call budget.set to raise budget.
    budget_env = _make_envelope(actor_kind=ActorKind.USER, primitive="budget.set")
    budget_decision = guard.authorize(
        budget_env,
        registry.require("budget.set"),
        state,
        budget_hook=hook,
    )
    assert budget_decision.is_allowed


def test_operator_delegation_denylist_and_actor_overrides() -> None:
    registry = load_primitive_registry()
    guard = AuthorityGuard()

    state = InMemoryAuthorityStateView(
        approval_mode=ApprovalMode.SUPERVISED,
        operator_denied_primitives=frozenset({"run.terminate"}),
        actor_permission_overrides={
            (ActorKind.SWARM_AGENT, "topology.reconfigure"): PermissionRule.ALLOW
        },
    )

    op_env = _make_envelope(actor_kind=ActorKind.OPERATOR, primitive="run.terminate")
    op_decision = guard.authorize(op_env, registry.require("run.terminate"), state)
    assert op_decision.is_denied
    assert op_decision.code == "operator_not_delegated"

    agent_env = _make_envelope(actor_kind=ActorKind.SWARM_AGENT, primitive="topology.reconfigure")
    agent_decision = guard.authorize(agent_env, registry.require("topology.reconfigure"), state)
    assert agent_decision.is_allowed


def test_non_user_cannot_clear_a_locked_dimension() -> None:
    registry = load_primitive_registry()
    guard = AuthorityGuard()
    spec = registry.require("lock.clear")
    state = InMemoryAuthorityStateView(
        approval_mode=ApprovalMode.AUTONOMOUS,
        locks=frozenset({"evaluation"}),
    )

    op_env = Envelope(
        envelope_id=EnvelopeId("env_op_clear"),
        command_id=CommandId("cmd_op_clear"),
        run_id=RunId("run_auth"),
        actor=Actor(kind=ActorKind.OPERATOR, id="operator"),
        primitive="lock.clear",
        mode=PrimitiveMode.COMMAND,
        params={"dimension": "evaluation"},
    )
    op_decision = guard.authorize(op_env, spec, state)
    assert op_decision.is_denied
    assert op_decision.code == "dimension_locked"

    user_env = Envelope(
        envelope_id=EnvelopeId("env_user_clear"),
        command_id=CommandId("cmd_user_clear"),
        run_id=RunId("run_auth"),
        actor=Actor(kind=ActorKind.USER, id="user"),
        primitive="lock.clear",
        mode=PrimitiveMode.COMMAND,
        params={"dimension": "evaluation"},
    )
    assert guard.authorize(user_env, spec, state).is_allowed
